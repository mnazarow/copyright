"""Внешний вход, конкурентное создание записей, журнал, второй фактор и чтение копий."""
import io
import json
import runpy
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import test_storage_regressions as fixtures

from app import certlogin, core, crypt, oidc, totp, users

storage = fixtures.storage


@pytest.mark.parametrize("stored", [None, b"bad", "bad", "other$1$s$x", "pbkdf2_sha256$?$s$x", "pbkdf2_sha256$0$s$x"])
def test_bad_password_record(stored):
    assert not users.verify_pw("неверный", stored)


def test_user_boundaries_and_audit(storage, monkeypatch, caplog):
    assert users.get("") is None and users.authenticate("reader", "", {}) == (None, "bad")
    with pytest.raises(ValueError, match="Логин"):
        users.save("Admin")
    with pytest.raises(ValueError, match="роль"):
        users.save("manager", role="owner")
    assert repr(users.Scope("anna", "  IT ")) == "Scope('anna', 'it')"
    monkeypatch.setattr(users, "TRUSTED", {"::1"})
    req = SimpleNamespace(client=SimpleNamespace(host="::1"), state=SimpleNamespace(user={"login": "anna"}),
                          headers={"x-forwarded-for": "192.0.2.2, 192.0.2.3"})
    assert users.client_ip(req) == "192.0.2.3"
    assert users.ip_allowed("::ffff:192.0.2.3", "bad, 192.0.2.0/24")
    assert not users.ip_allowed("::ffff:192.0.3.3", "bad, 192.0.2.0/24")
    users.audit(req, "login", "Данные")
    users.audit(req, "login", "Счёт")
    users.audit(req, "logout", "Данные")
    n, rows = users.audit_rows("Данные", "anna", "login")
    assert n == 1 and rows[0]["ip"] == "192.0.2.3"
    with core.db() as c:
        c.executemany("INSERT INTO audit(ts) VALUES(?)", [("2020-01-01",)] * 2001)
    pause = Mock()
    monkeypatch.setattr(users, "time", SimpleNamespace(sleep=pause))
    users.cleanup_audit()
    pause.assert_called_once_with(0.05)
    assert users.audit_rows()[0] == 3
    monkeypatch.setattr(core, "db", Mock(side_effect=sqlite3.OperationalError("readonly")))
    users.audit(req, "login")
    assert "журнал действий" in caplog.text


def test_ldap_missing_library(monkeypatch):
    monkeypatch.setitem(sys.modules, "ldap3", None)
    assert users.ldap_bind("person", "", {}) == (False, "empty")
    assert users.ldap_bind("person", "example", {}) == (False, "unavailable")


@pytest.mark.parametrize("base", ["", "dc=example"])
def test_ldap_optional_search_and_disconnect(storage, monkeypatch, base):
    conn = Mock(entries=[])
    conn.unbind.side_effect = OSError("offline")
    ldap = Mock(Connection=Mock(return_value=conn))
    ldap.utils.conv.escape_filter_chars = str
    monkeypatch.setitem(sys.modules, "ldap3", ldap)
    assert users.ldap_bind("?", "example", {}) == (False, "bad")
    st = {"ldap_enabled": True, "ldap_search_base": base}
    login = users.save("person", source="ldap", role="manager")
    assert users.authenticate("person", "sample", st) == (login, None)
    assert bool(conn.search.call_count) == bool(base)
    conn.unbind.assert_called_once()


@pytest.mark.parametrize("source", ["local", "oidc", "ldap"])
def test_ldap_parallel_first_login(storage, monkeypatch, source):
    def bind(*args):
        users.save("racer", source=source, role="manager")
        return True, {"name": "second"}

    monkeypatch.setattr(users, "ldap_bind", bind)
    result = users.authenticate("racer", "sample", {"ldap_enabled": True})
    existing = users.get("racer")
    assert existing["role"] == "manager" and not existing["name"]
    assert result == ((existing, None) if source == "ldap" else (None, "bad"))


def test_certificate_legacy_dn_and_conflicting_names(storage, monkeypatch):
    assert certlogin.parse_dn("/CN=person/broken/E=person@example.org")["EMAILADDRESS"] == "person@example.org"
    assert not certlogin.parse_dn("")
    secret = "proxy-secret-for-tests"
    req = SimpleNamespace(headers={"x-korrektor-proxy-secret": secret, "X-SSL-Client-Verify": "SUCCESS"})
    st = {"cert_proxy_secret": secret, "cert_autocreate": True}
    assert "нет адреса почты" in certlogin.identify(req, st)[1]
    req.headers["X-SSL-Client-S-DN"] = "E=admin@example.org"
    assert "занят" in certlogin.identify(req, st)[1]
    req.headers["X-SSL-Client-S-DN"] = "E=same@example.org"
    users.save("same", role="manager")
    monkeypatch.setattr(users, "get", lambda login: None)  # устаревшее чтение перед записью
    assert "занят" in certlogin.identify(req, st)[1]
    assert users.all_users()[0]["role"] == "manager"


@pytest.mark.parametrize("key", ["issuer", "authorization_endpoint", "token_endpoint", "userinfo_endpoint"])
def test_discovery_requires_secure_endpoints(monkeypatch, key):
    monkeypatch.setattr(oidc, "_discovery", {})
    insecure = "http://accounts.invalid"
    st = {"oidc_issuer": insecure if key == "issuer" else "https://accounts.invalid"}
    reply = httpx.Response(200, request=httpx.Request("GET", st["oidc_issuer"]), json={key: insecure})
    monkeypatch.setattr(httpx, "get", Mock(return_value=reply))
    with pytest.raises(ValueError, match="https"):
        oidc.discover(st)
    assert not oidc._discovery


@pytest.fixture
def finish(storage, monkeypatch):
    issuer = "https://issuer.invalid"
    st = {"oidc_issuer": issuer, "oidc_client_id": "app", "oidc_admin_values": "admins"}
    profile = {"token_endpoint": issuer + "/token", "userinfo_endpoint": issuer + "/profile"}
    monkeypatch.setattr(oidc, "discover", lambda st: profile)
    req = SimpleNamespace(base_url="https://client.invalid")
    cookie = oidc._sign({"exp": time.time() + 300, "state": "state", "verifier": "v", "nonce": "n"})
    assert oidc._unsign(cookie + "x") is None

    def exchange(*, status=200, body=None, ui=None, **values):
        claims = {"iss": issuer, "aud": "app", "sub": "user01", "nonce": "n", "exp": time.time() + 300, **values}
        if body is None:
            body = {"id_token": "header." + oidc._b64(json.dumps(claims).encode()) + ".sig"}
        if ui is not None:
            body["access_token"] = "sample"
            get = Mock(side_effect=ui) if isinstance(ui, Exception) else Mock(return_value=ui)
            monkeypatch.setattr(httpx, "get", get)
        monkeypatch.setattr(httpx, "post", Mock(return_value=httpx.Response(status, json=body)))
        return oidc.finish(st, req, "code", "state", cookie)

    return exchange


@pytest.mark.parametrize("changes,reason", [
    ({"status": 400}, "отклонил код"), ({"body": []}, "неверный id_token"),
    ({"body": {"id_token": "invalid"}}, "неверный id_token"), ({"body": {"id_token": "x.W10.x"}}, "неверный id_token"),
    ({"iss": None}, "iss"), ({"iss": "https://other.invalid"}, "iss"), ({"aud": ["other"]}, "aud"),
    ({"aud": ["app", "guest"]}, "azp"), ({"sub": ""}, "sub"), ({"sub": ["id"]}, "sub"),
    ({"exp": 1}, "просрочен"), ({"exp": "NaN"}, "просрочен"), ({"exp": None}, "срок"),
    ({"preferred_username": "admin"}, "не подходит"),
])
def test_oidc_rejected_exchange(finish, changes, reason):
    with pytest.raises(ValueError, match=reason):
        finish(**changes)
    assert not users.all_users()


@pytest.mark.parametrize("ui", [None, OSError("profile offline"), httpx.Response(503), httpx.Response(200, json={"sub": "user01"}),
                                httpx.Response(200, json={"sub": "another", "groups": ["admins"]})])
def test_oidc_profile_must_belong_to_user(finish, ui):
    u, nxt = finish(ui=ui)
    assert u["role"] == "author" and nxt == "/"
    admin, _ = finish(groups=["admins"])
    assert admin["id"] == u["id"] and admin["role"] == "admin"
    users.save(u["login"], active=0)
    with pytest.raises(ValueError, match="отключена"):
        finish()


def test_oidc_concurrent_creation(storage, monkeypatch):
    key = "https://issuer.invalid|id"
    claims = {"_iss_sub": key, "preferred_username": "dev"}
    user = oidc.provision({"oidc_default_role": "manager"}, claims)
    assert user["oidc_sub"] == key and oidc.provision({}, claims)["role"] == "manager"
    monkeypatch.setattr(users, "get", lambda login: None)
    with pytest.raises(ValueError, match="занят"):
        oidc.provision({}, dict(claims, _iss_sub=key + "2"))
    monkeypatch.setattr(users, "by_oidc_sub", lambda sub: None)
    with pytest.raises(ValueError, match="привязан"):
        oidc.provision({}, dict(claims, preferred_username="dev2"))
    assert users.all_users() == [user]


def test_second_factor_admin(storage, monkeypatch, capsys):
    path = Path(core.DATA) / ".admin_totp.json"
    monkeypatch.setattr(totp, "ADMIN_FILE", str(path))
    assert totp.verify("admin", "") is None
    assert totp.check_code(totp.new_secret(), "１２３４５６") is None
    assert not totp.required({"source": "cert"}, {"totp_required": "all"})
    secret = totp.new_secret()
    assert totp.check_code(secret, totp._code(secret, 1234), now=1234 * totp.STEP) == 1234
    codes = totp.enable("admin", totp.new_secret(), 1)
    assert path.stat().st_mode & 0o077 == 0
    assert totp.verify("Admin", codes[0]) == "recovery"
    assert totp.verify("admin", codes[0]) is None
    monkeypatch.delitem(sys.modules, "app.totp")
    monkeypatch.setattr(sys, "argv", ["totp"])
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("app.totp", run_name="__main__")
    assert stop.value.code == 2 and path.exists()
    monkeypatch.setattr(sys, "argv", ["totp", "off", "admin"])
    runpy.run_module("app.totp", run_name="__main__")
    assert "отключен" in capsys.readouterr().out and not path.exists()
    totp.disable("admin")
    assert not totp.enabled("admin")


def test_encrypted_copy_preconditions(tmp_path, monkeypatch):
    src, dst = tmp_path / "in", tmp_path / "out"
    assert not crypt.is_encrypted(src)
    for fn in (crypt.encrypt_file, crypt.decrypt_file):
        with pytest.raises(crypt.CryptoError, match="пароль"):
            fn(src, dst, "")
    for data, why in [(b"short", "короткий"), (b"ordinary" * 20, "не зашифрованная")]:
        src.write_bytes(data)
        with pytest.raises(crypt.CryptoError, match=why):
            crypt.decrypt_file(src, dst, "sample")
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers", None)
    with pytest.raises(crypt.CryptoError, match="cryptography"):
        crypt.encrypt_file(src, dst, "sample")
    assert not dst.exists()


@pytest.mark.parametrize("failure", ["short_read", "cannot_publish", "wrong_password"])
def test_decryption_preserves_previous_file(tmp_path, monkeypatch, failure):
    src, enc, dst = (tmp_path / x for x in ("plain", "copy", "result"))
    src.write_bytes(b"new body")
    dst.write_bytes(b"previous body")
    crypt.encrypt_file(src, enc, "sample")

    class Interrupted(io.BytesIO):
        def read(self, n=-1):
            return b"" if self.tell() == len(crypt.MAGIC) + 28 else super().read(n)

    if failure == "short_read":
        monkeypatch.setattr(crypt, "open", lambda *a: Interrupted(enc.read_bytes()), raising=False)
    if failure == "cannot_publish":
        monkeypatch.setattr(crypt, "os", SimpleNamespace(path=crypt.os.path, fdopen=crypt.os.fdopen,
                                                       replace=Mock(side_effect=OSError("disk")),
                                                       remove=Mock(side_effect=OSError("locked"))))
    with pytest.raises(OSError if failure == "cannot_publish" else crypt.CryptoError):
        crypt.decrypt_file(enc, dst, "other" if failure == "wrong_password" else "sample")
    assert dst.read_bytes() == b"previous body"
