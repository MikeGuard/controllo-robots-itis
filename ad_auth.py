"""
Active Directory authentication: the only way users sign in to the platform.

A user binds to the domain controller with their own credentials (user@AD_DOMAIN), then is looked up in the
two organisational units from .env: teachers (AD_OU_DOCENTI) and students (AD_OU_STUDENTI), sub-OUs included.
Accounts in neither OU are refused. No passwords are stored and no service account is needed.
"""

import logging
import os
import ssl
from dataclasses import dataclass
from typing import Optional

import ldap3
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

log = logging.getLogger("uvicorn.error")

# Characters Active Directory never allows in a sAMAccountName
_FORBIDDEN_IN_USERNAME = set('"/\\[]:;|=,+*?<>@')

_INVALID_CREDENTIALS = 49     # LDAP result codes
_SUCCESS = 0

# AD reports why a bind failed as "data <hex>" in the error message. These are shown only when the password
# was right but the account cannot be used yet, so they reveal nothing to someone guessing.
_BIND_HINTS = {
    "532": "Your password has expired. Change it on a school computer, then sign in again.",
    "773": "You must change your password on a school computer before signing in here.",
}


class ADError(Exception):
    """Base class. The message is safe to show to the user."""


class InvalidCredentials(ADError):
    pass


class NotAuthorized(ADError):
    """Valid domain account that is in neither the teachers' nor the students' OU."""


class ADUnavailable(ADError):
    """Server unreachable, TLS failure or wrong/missing configuration. Details go to the server log only."""


@dataclass(frozen=True)
class ADUser:
    username: str          # sAMAccountName, as Active Directory spells it
    is_teacher: bool
    is_superadmin: bool


@dataclass(frozen=True)
class ADSettings:
    server: str
    domain: str
    ou_teachers: str
    ou_students: str
    superadmins: frozenset
    starttls: bool
    tls_verify: bool
    ca_cert: Optional[str]
    allow_insecure: bool
    timeout: int               # whole seconds: ldap3 rejects fractions


def _flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return default if not value else value in ("1", "true", "yes", "on")


def load_settings() -> ADSettings:
    """Reads the AD_* variables (from .env, see config.py). Raises ADUnavailable if they are incomplete."""
    required = ("AD_SERVER", "AD_DOMAIN", "AD_OU_DOCENTI", "AD_OU_STUDENTI")
    missing = [n for n in required if not os.environ.get(n, "").strip()]
    if missing:
        log.error("Active Directory is not configured: set %s in .env (see .env.example).", ", ".join(missing))
        raise ADUnavailable("Sign-in is not configured on this server. Please tell your instructor.")
    try:
        timeout = max(1, int(os.environ.get("AD_TIMEOUT", "").strip() or 5))
    except ValueError:
        timeout = 5
    return ADSettings(
        server=os.environ["AD_SERVER"].strip(),
        domain=os.environ["AD_DOMAIN"].strip(),
        ou_teachers=os.environ["AD_OU_DOCENTI"].strip(),
        ou_students=os.environ["AD_OU_STUDENTI"].strip(),
        superadmins=frozenset(
            n.strip().lower() for n in os.environ.get("AD_SUPERADMINS", "").split(",") if n.strip()),
        starttls=_flag("AD_STARTTLS", False),
        tls_verify=_flag("AD_TLS_VERIFY", True),
        ca_cert=os.environ.get("AD_CA_CERT", "").strip() or None,
        allow_insecure=_flag("AD_ALLOW_INSECURE", False),
        timeout=timeout,
    )


def account_name(username: str, domain: str) -> str:
    """The sAMAccountName from 'name', 'DOMAIN\\name' or 'name@AD_DOMAIN'."""
    name = (username or "").strip()
    if "\\" in name:
        name = name.split("\\", 1)[1]
    elif "@" in name:
        name, suffix = name.rsplit("@", 1)
        if suffix.lower() != domain.lower():
            raise InvalidCredentials("Invalid username or password.")
    if not name or len(name) > 64 or any(c in _FORBIDDEN_IN_USERNAME or ord(c) < 32 for c in name):
        raise InvalidCredentials("Invalid username or password.")
    return name


def _bind(cfg: ADSettings, user: str, password: str) -> ldap3.Connection:
    """A connection bound as `user`, encrypted unless AD_ALLOW_INSECURE says otherwise."""
    use_ssl = cfg.server.lower().startswith("ldaps://")
    if not use_ssl and not cfg.starttls and not cfg.allow_insecure:
        log.error("AD_SERVER is not ldaps:// and AD_STARTTLS is off: refusing to send passwords unencrypted.")
        raise ADUnavailable("Sign-in is not configured on this server. Please tell your instructor.")

    tls = ldap3.Tls(validate=ssl.CERT_REQUIRED if cfg.tls_verify else ssl.CERT_NONE, ca_certs_file=cfg.ca_cert)
    server = ldap3.Server(cfg.server, use_ssl=use_ssl, tls=tls, get_info=ldap3.NONE, connect_timeout=cfg.timeout)
    conn = ldap3.Connection(server, user=user, password=password, authentication=ldap3.SIMPLE,
                            auto_referrals=False, receive_timeout=cfg.timeout)
    conn.open()
    if cfg.starttls and not use_ssl and not conn.start_tls():
        log.error("StartTLS refused by the server: %s", conn.result)
        raise ADUnavailable("The school server could not be reached securely. Please tell your instructor.")

    if conn.bind():
        return conn
    result = conn.result or {}
    conn.unbind()
    if result.get("result") != _INVALID_CREDENTIALS:
        log.error("Active Directory refused the bind: %s", result)
        raise ADUnavailable("The school server refused the sign-in request. Please tell your instructor.")
    message = str(result.get("message") or "")
    for code, hint in _BIND_HINTS.items():
        if f"data {code}," in message:
            raise InvalidCredentials(hint)
    raise InvalidCredentials("Invalid username or password.")


def _find_in_ou(conn: ldap3.Connection, ou: str, name: str) -> Optional[str]:
    """The sAMAccountName of `name` if the account is inside `ou` (or one of its sub-OUs), else None."""
    conn.search(ou, f"(&(objectClass=user)(sAMAccountName={escape_filter_chars(name)}))",
                search_scope=ldap3.SUBTREE, attributes=["sAMAccountName"])
    if (conn.result or {}).get("result") != _SUCCESS:
        log.error("Active Directory search in '%s' failed (check the OU in .env): %s", ou, conn.result)
        raise ADUnavailable("Sign-in is not configured correctly on this server. Please tell your instructor.")
    for entry in conn.response or []:
        if entry.get("type") == "searchResEntry":
            value = entry["attributes"].get("sAMAccountName")
            if isinstance(value, (list, tuple)):
                value = value[0] if value else None
            return str(value) if value else name
    return None


def authenticate(username: str, password: str) -> ADUser:
    """Checks the credentials against Active Directory. Blocking: call it from a worker thread."""
    cfg = load_settings()
    name = account_name(username, cfg.domain)
    if not password:
        # An LDAP simple bind with an empty password succeeds as "anonymous": never send one.
        raise InvalidCredentials("Invalid username or password.")

    try:
        conn = _bind(cfg, f"{name}@{cfg.domain}", password)
        try:
            teacher = _find_in_ou(conn, cfg.ou_teachers, name)
            found = teacher or _find_in_ou(conn, cfg.ou_students, name)
        finally:
            conn.unbind()
    except (LDAPException, OSError) as e:
        log.error("Active Directory error (%s): %s", type(e).__name__, e)
        raise ADUnavailable("The school server is unreachable. Please try again or tell your instructor.") from e

    if not found:
        raise NotAuthorized("Your account is not enabled for this platform (not a teacher or student account).")
    return ADUser(username=found, is_teacher=bool(teacher),
                  is_superadmin=bool(teacher) and found.lower() in cfg.superadmins)
