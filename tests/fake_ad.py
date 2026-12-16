"""
A tiny stand-in for an Active Directory domain controller: real LDAP over TCP (optionally TLS), just enough
of it for ad_auth (simple bind with name@domain, sub-tree search by sAMAccountName). Used by the tests only.
"""
import socketserver
import ssl
import threading

DOMAIN = "scuola.local"
OU_TEACHERS = "OU=Docenti,DC=scuola,DC=local"
OU_STUDENTS = "OU=Studenti,DC=scuola,DC=local"
OU_OTHER = "OU=Segreteria,DC=scuola,DC=local"
PASSWORD = "Domain-Pw1"

# sAMAccountName -> (OU the account is in, AD "data" code if the bind must fail although the password is right)
USERS = {
    "mike": (OU_TEACHERS, None),
    "prof": (OU_TEACHERS, None),
    "dora": (OU_STUDENTS, None),
    "newbie": (OU_STUDENTS, None),
    "Mario.Rossi": ("OU=3A," + OU_STUDENTS, None),     # a class sub-OU
    "segretaria": (OU_OTHER, None),
    "scaduto": (OU_STUDENTS, "532"),
}


def _account(name):
    return next((n for n in USERS if n.lower() == name.lower()), None)


# LDAP messages are BER: every element is (tag, length, value). These tags are the only ones needed.
_SEQUENCE, _INTEGER, _STRING, _ENUM, _SET = 0x30, 0x02, 0x04, 0x0A, 0x31
_BIND, _BIND_RESPONSE, _UNBIND, _SEARCH, _SEARCH_ENTRY, _SEARCH_DONE = 0x60, 0x61, 0x42, 0x63, 0x64, 0x65
_AND, _EQUALS = 0xA0, 0xA3


def _element(tag, *values):
    value = b"".join(values)
    if len(value) < 128:
        return bytes([tag, len(value)]) + value
    size = len(value).to_bytes((len(value).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + value


def _split(data):
    """The first element of `data` as (tag, value, rest), or None while it is still incomplete."""
    if len(data) < 2:
        return None
    start, length = 2, data[1]
    if length & 0x80:
        start += length & 0x7F
        length = int.from_bytes(data[2:start], "big")
    if len(data) < start + length:
        return None
    return data[0], data[start:start + length], data[start + length:]


def _children(value):
    items = []
    while value:
        tag, item, value = _split(value)
        items.append((tag, item))
    return items


def _result(tag, code, message=""):
    return _element(tag, _element(_ENUM, bytes([code])), _element(_STRING), _element(_STRING, message.encode()))


class _Handler(socketserver.BaseRequestHandler):
    def setup(self):
        if self.server.tls:
            self.request = self.server.tls.wrap_socket(self.request, server_side=True)

    def handle(self):
        buffer = b""
        while True:
            try:
                chunk = self.request.recv(4096)
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while element := _split(buffer):
                buffer = element[2]
                (_, message_id), (op, body) = _children(element[1])[:2]
                if op == _UNBIND:
                    return
                handler = {_BIND: self._bind, _SEARCH: self._search}.get(op)
                if handler:
                    for response in handler(_children(body)):
                        self.request.sendall(_element(_SEQUENCE, _element(_INTEGER, message_id), response))

    def _bind(self, fields):
        _version, (_, name), (_, password) = fields
        name, password = name.decode(), password.decode()
        self.server.binds.append(name)
        code, text = 49, "80090308: LdapErr: DSID-0C090400, comment: AcceptSecurityContext error, data 52e, v1db1"
        user, _, domain = name.partition("@")
        account = _account(user)
        if not password:
            code, text = 0, ""          # like real LDAP: an empty password is an anonymous bind that "succeeds"
        elif account and domain.lower() == DOMAIN and password == PASSWORD:
            data = USERS[account][1]
            if data:
                text = text.replace("52e", data)
            else:
                code, text = 0, ""
        yield _result(_BIND_RESPONSE, code, text)

    def _search(self, fields):
        base = fields[0][1].decode().lower()
        search_filter_tag, search_filter = fields[6]
        if base not in (OU_TEACHERS.lower(), OU_STUDENTS.lower(), OU_OTHER.lower()):
            yield _result(_SEARCH_DONE, 32)     # noSuchObject
            return
        wanted = ""
        assert search_filter_tag == _AND
        for tag, match in _children(search_filter):
            (_, attribute), (_, value) = _children(match)
            if tag == _EQUALS and attribute.lower() == b"samaccountname":
                wanted = value.decode()
        account = _account(wanted)
        if account and ("," + USERS[account][0].lower()).endswith("," + base):
            yield _element(
                _SEARCH_ENTRY,
                _element(_STRING, f"CN={account},{USERS[account][0]}".encode()),
                _element(_SEQUENCE, _element(_SEQUENCE, _element(_STRING, b"sAMAccountName"),
                                             _element(_SET, _element(_STRING, account.encode())))))
        yield _result(_SEARCH_DONE, 0)


class FakeAD(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, certfile=None, keyfile=None):
        self.binds = []
        self.tls = None
        if certfile:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.load_cert_chain(certfile, keyfile)
        super().__init__(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass    # a client that rejects our certificate just drops the connection

    @property
    def url(self):
        return f"{'ldaps' if self.tls else 'ldap'}://localhost:{self.server_address[1]}"

    def env(self):
        """The AD_* variables that point the platform at this server."""
        return {"AD_SERVER": self.url, "AD_DOMAIN": DOMAIN, "AD_OU_DOCENTI": OU_TEACHERS,
                "AD_OU_STUDENTI": OU_STUDENTS, "AD_SUPERADMINS": "mike", "AD_STARTTLS": "false",
                "AD_TLS_VERIFY": "true", "AD_CA_CERT": "", "AD_TIMEOUT": "2",
                "AD_ALLOW_INSECURE": "false" if self.tls else "true"}
