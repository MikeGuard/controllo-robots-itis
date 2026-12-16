"""Sign-in against Active Directory (a fake domain controller, see fake_ad.py)."""
import asyncio
import shutil
import socket
import subprocess

import pytest

import ad_auth
import database
from fake_ad import FakeAD, OU_STUDENTS, PASSWORD

ALL = database.ALL_PERMISSIONS


def _login(client, username, password=PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _headers(client, username):
    r = _login(client, username)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _row(client, admin, username):
    return next(u for u in client.get("/api/admin/users", headers=admin).json()["users"] if u["username"] == username)


@pytest.mark.parametrize("username, role, perms", [
    ("mike", "superadmin", ["*"]),       # teachers' OU + AD_SUPERADMINS
    ("prof", "admin", ALL),              # teachers' OU
    ("dora", "student", []),             # students' OU
])
def test_role_comes_from_the_ou(client, username, role, perms):
    data = _login(client, username).json()
    assert (data["role"], data["permissions"]) == (role, perms)


@pytest.mark.parametrize("typed", ["mario.rossi", "SCUOLA\\mario.rossi", "mario.rossi@scuola.local", "  MARIO.ROSSI "])
def test_username_forms_and_class_sub_ou(client, typed):
    r = _login(client, typed)
    assert r.status_code == 200, r.text
    assert (r.json()["username"], r.json()["role"]) == ("Mario.Rossi", "student")    # spelled as AD does


@pytest.mark.parametrize("username, password, status", [
    ("dora", "wrong", 401),
    ("nobody", PASSWORD, 401),
    ("dora", PASSWORD + " ", 401),                 # the password is sent exactly as typed
    ("dora@gmail.com", PASSWORD, 401),
    ("*", PASSWORD, 401),
    ("dora)(objectClass=*", PASSWORD, 401),
    ("segretaria", PASSWORD, 403),                 # right password, neither OU
    ("dora", "", 400),
])
def test_refused(client, username, password, status):
    assert _login(client, username, password).status_code == status


def test_empty_password_never_reaches_the_server(client, fake_ad):
    fake_ad.binds.clear()
    with pytest.raises(ad_auth.InvalidCredentials):
        ad_auth.authenticate("dora", "")
    assert fake_ad.binds == []


def test_expired_password_says_what_to_do(client):
    r = _login(client, "scaduto")
    assert r.status_code == 401 and "expired" in r.json()["detail"]


@pytest.mark.parametrize("variable, value", [
    ("AD_SERVER", ""),                                          # not configured
    ("AD_ALLOW_INSECURE", "false"),                             # ldap:// would send the password in clear
    ("AD_OU_DOCENTI", "OU=Typo,DC=scuola,DC=local"),
])
def test_misconfiguration_fails_closed(client, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    assert _login(client, "dora").status_code == 503


def test_unreachable_server(client, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]                               # nothing listens here once closed
    monkeypatch.setenv("AD_SERVER", f"ldap://127.0.0.1:{port}")
    r = _login(client, "dora")
    assert r.status_code == 503 and "127.0.0.1" not in r.text


def test_local_accounts_are_gone(client):
    """Accounts of the old local database open nothing, and a name match inherits no rights."""
    async def old_superadmin():
        async with database.aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO users (username, password_hash, role, status, permissions, created_at) "
                             "VALUES ('dora', 'salt$hash', 'superadmin', 'approved', '[\"*\"]', 'x')")
            await db.commit()
    asyncio.run(old_superadmin())
    assert _login(client, "admin", "mike2088").status_code == 401
    assert _login(client, "mike", "mike2088").status_code == 401
    assert _login(client, "dora").json()["role"] == "student"
    for path in ("/api/auth/register", "/api/admin/create-admin"):
        assert client.post(path, json={"username": "x", "password": "password"}).status_code == 404
    assert client.get("/api/auth/students").status_code == 404


def test_superadmin_limits_on_a_teacher_survive_the_next_login(client, admin):
    _headers(client, "prof")
    uid = _row(client, admin, "prof")["id"]
    r = client.put(f"/api/admin/users/{uid}/permissions", headers=admin, json={"permissions": []})
    assert r.status_code == 200, r.text
    assert _login(client, "prof").json()["permissions"] == []


def test_trusted_student_survives_the_next_login(client, admin):
    _headers(client, "dora")
    uid = _row(client, admin, "dora")["id"]
    assert client.post(f"/api/admin/users/{uid}/trusted", headers=admin, json={"trusted": True}).status_code == 200
    data = _login(client, "dora").json()
    assert data["role"] == "admin" and data["permissions"] == database.TRUSTED_DEFAULT_PERMISSIONS
    client.post(f"/api/admin/users/{uid}/trusted", headers=admin, json={"trusted": False})
    assert _login(client, "dora").json()["role"] == "student"


def test_a_teacher_cannot_be_turned_into_a_trusted_student(client, admin):
    _headers(client, "prof")
    uid = _row(client, admin, "prof")["id"]
    assert client.post(f"/api/admin/users/{uid}/trusted", headers=admin, json={"trusted": True}).status_code == 400


# ---------- TLS: the certificate of the domain controller is checked ----------

def _certificate(folder, name):
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")
    cert, key = str(folder / f"{name}.pem"), str(folder / f"{name}.key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                    "-addext", f"subjectAltName=DNS:{name}", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    return cert, key


@pytest.mark.parametrize("cert_name, trust_it, accepted", [
    ("localhost", True, True),
    ("localhost", False, False),          # unknown CA
    ("another-host", True, False),        # certificate for a different server
])
def test_ldaps_certificate_check(tmp_path, monkeypatch, cert_name, trust_it, accepted):
    cert, key = _certificate(tmp_path, cert_name)
    server = FakeAD(cert, key)
    try:
        for name, value in server.env().items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("AD_CA_CERT", cert if trust_it else "")
        if accepted:
            assert ad_auth.authenticate("dora", PASSWORD).username == "dora"
        else:
            with pytest.raises(ad_auth.ADUnavailable):
                ad_auth.authenticate("dora", PASSWORD)
            assert server.binds == []                          # the password was never sent
    finally:
        server.shutdown()
        server.server_close()
