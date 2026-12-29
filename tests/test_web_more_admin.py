"""Сценарии страниц администратора, входа и профиля в одноразовой БД."""
import asyncio
import contextlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import unquote

import pytest
import test_storage_regressions as fixtures
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from test_storage_regressions import job

from app import (
    admin,
    backup,
    certlogin,
    compare,
    control,
    core,
    main,
    notify,
    oidc,
    report_pdf,
    totp,
    users,
)
from app.pipeline import products

storage = fixtures.storage


def configure(**options):
    core.update_settings(lambda settings: settings.update(options))


@pytest.fixture
def client(storage, monkeypatch):
    configure(auth_required=False)
    monkeypatch.setattr(totp, "ADMIN_FILE", str(Path(core.DATA, ".admin_totp.json")))
    monkeypatch.setattr(main, "_fails", {})
    monkeypatch.setattr(admin, "_size_cache", [0, 0])
    monkeypatch.setenv("KORREKTOR_DATA", core.DATA)
    with contextlib.closing(TestClient(main.app, headers={"Origin": "http://testserver"}, follow_redirects=False)) as c:
        yield c


def redirect(response):
    assert response.status_code == 303, response.text
    return unquote(response.headers["location"])


def session(client, login="reader", role="author", **kw):
    user = users.save(login, "Пользователь", role, **kw)
    configure(auth_required=True)
    client.cookies.set("korrektor", core.make_token(login, stamp=users.session_stamp(user)), domain="testserver.local")
    return user


def test_access_during_maintenance_and_network_limit(client, monkeypatch):
    configure(allowed_networks="192.0.2.0/24")
    assert client.get("/api/jobs").status_code == 403
    assert client.get("/api/health").status_code == 200
    configure(allowed_networks="")
    flag = threading.Event()
    flag.set()
    with monkeypatch.context() as patch:
        patch.setattr(core, "RESTORING", flag)
        assert client.get("/", headers={"Accept": "text/html"}).status_code == 503
    with monkeypatch.context() as patch:
        patch.setattr(core, "PAUSED", flag)
        assert client.get("/").status_code == 503
        # Восстановление не увеличивает счетчик запросов, но второе восстановление недопустимо.
        assert client.post("/settings/backups/missing/restore").status_code == 503


def test_resource_error_fallback(client, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "APP_DIR", str(tmp_path))
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "absent").symlink_to(tmp_path / "missing")
    assert len(main._asset_version()) == 10
    monkeypatch.setattr(main, "_prompt_label", {"key": None})
    prompt = tmp_path / "text.md"
    monkeypatch.setattr(main, "run_prompt_info", lambda: {"path": str(prompt), "title": "Проверка v5.8", "custom": True})
    assert main.prompt_label() == "мастер-промпт"
    prompt.write_text("Проверка v5.8")
    assert main.prompt_label() == "мастер-промпт v5.8 (свой)"
    assert main._phrase(599) == ""
    assert client.get("/admin/audit?page=zzz", headers={"Accept": "text/html"}).status_code == 422
    monkeypatch.setattr(main.tpl, "TemplateResponse", Mock(side_effect=OSError("нет шаблона")))
    response = main._error_page(Request({"type": "http", "headers": []}), 500, "<ошибка>", "а&б")
    assert "&lt;ошибка&gt;" in response.body.decode() and "а&amp;б" in response.body.decode()


def test_manage_external_and_own_accounts(client):
    users.save("domain", source="ldap")
    assert client.post("/admin/users/reset-2fa", data={"login": "nobody"}).status_code == 404
    for data, error in [
        ({"login": "domain", "password": "Password123"}, "LDAP"),
        ({"login": "new"}, "задайте пароль"),
        ({"login": "admin", "role": "author"}, "с себя"),
    ]:
        assert error in redirect(client.post("/admin/users/save", data=data))
    assert "самого себя" in redirect(client.post("/admin/users/delete", data={"login": "ADMIN"}))
    assert "меняется не здесь" in redirect(client.post("/account/password"))
    assert client.post("/account/profile").status_code == 400


def test_local_password_and_department_validation(client):
    user = session(client, password="Parol12345")
    route = "/account/password"
    assert "Текущий пароль" in redirect(client.post(route, data={"old": "wrong"}))
    for new, new2, error in [("123", "124", "не совпадают"), ("123", "123", "error=")]:
        assert error in redirect(client.post(route, data={"new": new, "new2": new2, "old": "Parol12345"}))
    main._fails["pw-change|reader"] = [5, time.time() + 60]
    assert "Слишком много" in redirect(client.post(route))
    configure(department_scope=False)
    assert "Почта" in redirect(client.post("/account/profile", data={"email": "почта"}))
    assert "saved" in redirect(client.post("/account/profile", data={"department": "Сервис"}))
    assert users.get(user["login"])["department"] == "Сервис"
    assert users.audit_rows(action="profile")[0] == 1


def test_profile_second_factor_lifecycle(client):
    session(client)
    route = "/account/2fa"
    assert redirect(client.post(route)) == route
    assert client.get(route).status_code == 200
    secret = client.cookies["korrektor_2fa_new"]
    assert client.get(route).status_code == 200 and client.cookies["korrektor_2fa_new"] == secret
    assert "error=1" in redirect(client.post(route, data={"code": "?"}))
    recovery = totp.enable("reader", totp.new_secret(), 0)
    session(client)
    assert redirect(client.get(route)) == redirect(client.post(route)) == "/account"
    disable = route + "/disable"
    assert "Неверный код" in redirect(client.post(disable, data={"code": "?"}))
    main._fails["2fa-off|reader"] = [5, time.time() + 60]
    assert "Слишком много" in redirect(client.post(disable))
    main._fails.clear()
    assert "saved" in redirect(client.post(disable, data={"code": recovery[0]}))
    assert not totp.enabled("reader") and client.get("/account").status_code == 200


def test_session_new_second_factor_requirement(client):
    session(client)
    configure(totp_required="all")
    assert client.get("/api/jobs").status_code == 403
    assert redirect(client.get("/")) == "/account/2fa?required=1"


def test_expired_and_cross_origin_login(client):
    configure(auth_required=True)
    headers = {"Origin": "https://other.invalid"}
    assert "error=1" in redirect(client.post("/login", headers=headers))
    main._fails["testclient|admin"] = [5, time.time() + 60]
    assert "locked" in redirect(client.post("/login"))
    for route in ["/login/2fa", "/login/2fa-setup"]:
        assert "expired" in redirect(client.get(route))
        assert "expired" in redirect(client.post(route))
    assert "expired" in redirect(client.post("/login/2fa", headers=headers))
    client.cookies.set("korrektor_2fa", core.make_token("removed", stamp="stale"))
    assert "expired" in redirect(client.get("/login/2fa"))


def test_pending_login_second_factor_and_limits(client):
    configure(auth_required=True, totp_required="all")
    user = users.save("editor", "Редактор", "corrector")
    grant = core.make_token("editor", ttl=90, stamp="2fa:" + users.session_stamp(user))
    client.cookies.set("korrektor_2fa", grant, domain="testserver.local")
    route = "/login/2fa-setup"
    assert redirect(client.post(route)).startswith(route + "?next=")
    first = client.get(route)
    assert first.status_code == 200
    secret = client.cookies["korrektor_2fa_new"]
    assert client.get(route).status_code == 200 and client.cookies["korrektor_2fa_new"] == secret
    assert "error=1" in redirect(client.post(route, data={"code": "?"}))
    totp.enable("editor", totp.new_secret(), 0)
    grant = core.make_token("editor", ttl=90, stamp="2fa:" + users.session_stamp(users.get("editor")))
    client.cookies.set("korrektor_2fa", grant, domain="testserver.local")
    assert client.get("/login/2fa").status_code == 200
    main._fails["2fa|editor"] = [4, 0]
    for _ in range(2):
        client.cookies.set("korrektor_2fa", grant, domain="testserver.local")
        assert "locked" in redirect(client.post("/login/2fa", data={"code": "?"}))
        assert "korrektor_2fa" not in client.cookies


def test_login_counter_retains_blocked_keys(monkeypatch):
    monkeypatch.setattr(main, "_fails", {"old": [5, time.time() - 60]})
    assert main._take_attempt([("old", 5)]) and main._attempts("old") == 1
    main._fails.update({"expired": [5, time.time() - 30], "partial": [3, 0]})
    main._fails.update({i: [5, time.time() + 180] for i in range(50001)})
    assert not main._take_attempt([(0, 5)])
    assert 0 in main._fails and "expired" not in main._fails and "partial" not in main._fails


def test_external_login_callbacks(client, monkeypatch):
    configure(auth_required=True, cert_login_enabled=False, oidc_enabled=False)
    for path in ["/login/cert", "/login/oidc", "/login/oidc/callback"]:
        assert client.get(path).status_code == 404
    monkeypatch.setattr(oidc, "enabled", lambda st: True)
    monkeypatch.setattr(oidc, "start", Mock(side_effect=OSError("сервис недоступен")))
    assert "error=oidc" in redirect(client.get("/login/oidc"))
    assert "error=oidc" in redirect(client.get("/login/oidc/callback?error=cancel"))
    configure(cert_login_enabled=True, cert_counts_as_2fa=False)
    user = users.save("smart", source="cert")
    monkeypatch.setattr(certlogin, "identify", lambda *_: (user, None))
    assert redirect(client.get("/login/cert")) == "/"
    assert "korrektor" in client.cookies
    assert redirect(client.get("/logout")) == "/login" and "korrektor" not in client.cookies
    totp.enable("smart", totp.new_secret(), 0)
    assert redirect(client.get("/login/cert")).startswith("/login/2fa?")
    assert "korrektor_2fa" in client.cookies and "korrektor" not in client.cookies


def test_integration_buttons(client, monkeypatch):
    bind = Mock(side_effect=[(False, "bad"), (True, {"name": "Иван", "email": "i@example.org"})])
    monkeypatch.setattr(users, "ldap_bind", bind)
    assert "неверный" in client.post("/settings/test-ldap").json()["error"]
    assert "Иван" in client.post("/settings/test-ldap").json()["answer"]
    send = Mock(side_effect=[OSError("отключено"), "ok"])
    monkeypatch.setattr(report_pdf, "send", send)
    assert client.post("/settings/mgmt-report-now").json()["error"] == "отключено"
    assert client.post("/settings/mgmt-report-now").json()["ok"]
    jid = job()
    delivered = {"docs": 1, "letters": 1, "result": {"mail": "ok"}}
    monkeypatch.setattr(notify, "send_reminders", Mock(side_effect=[{"docs": 0}, delivered, delivered]))
    assert "не о чем" in client.post("/settings/remind-now").json()["answer"]
    assert client.post("/settings/remind-now").json()["ok"]
    assert client.post(f"/control/remind/{jid}").json()["ok"]
    monkeypatch.setattr(control, "bitrix_task", Mock(side_effect=OSError("недоступно")))
    assert client.post(f"/job/{jid}/bitrix").json() == {"ok": False, "error": "недоступно"}
    session(client)
    configure(authors_own_only=False, department_scope=False)
    for path in [f"/control/remind/{jid}", f"/job/{jid}/bitrix", "/api/products"]:
        assert client.post(path).status_code == 403


def test_reference_upload_errors_and_delete(client):
    path = Path(products.PATH())
    path.write_bytes(b"{}")
    for _ in range(2):
        assert redirect(client.post("/settings/products/delete")) == "/settings#standard"
        assert client.get("/settings/products.csv").status_code == 404
    assert not path.exists()
    assert "perror" in redirect(client.post("/settings/products", files={"other": ("bad.csv", b"x")}))
    assert client.post("/api/products", content=b"bad").status_code == 400


@pytest.mark.parametrize("size,actual", [(100, 1), (None, 100)])
def test_reference_multipart_limits(monkeypatch, size, actual):
    monkeypatch.setattr(admin, "PRODUCTS_LIMIT", 50)
    upload = SimpleNamespace(filename="f.csv", size=size, read=AsyncMock(return_value=b"x" * actual))
    request = SimpleNamespace(headers={"content-type": "multipart/form-data"}, form=AsyncMock(return_value={"file": upload}))
    with pytest.raises(ValueError, match="50 МБ"):
        asyncio.run(admin._products_from_request(request))
    assert upload.read.await_count == int(size is None)


@pytest.mark.parametrize("size", ["100", "unknown"])
def test_reference_stream_limits(monkeypatch, size):
    monkeypatch.setattr(admin, "PRODUCTS_LIMIT", 50)

    async def stream():
        yield b"a" * 40
        yield b"b" * 20
        pytest.fail("чтение после превышения лимита")

    request = SimpleNamespace(headers={"content-length": size}, stream=stream)
    with pytest.raises(ValueError, match="50 МБ"):
        asyncio.run(admin._products_from_request(request))


def test_missing_comparison_and_busy_renderer(client, monkeypatch):
    assert client.get("/compare/lang").status_code == 200
    for path in ["/compare/lang/export", "/api/compare/lang", "/api/compare", "/compare/export"]:
        assert client.get(path + "?a=819&b=820").status_code == 404
    monkeypatch.setattr(compare, "page_diff_png", Mock(side_effect=TimeoutError))
    assert client.get("/compare/page.png?a=819&b=820&p=1").status_code == 503


def test_metrics_tolerate_partial_job_and_removed_file(client):
    core.update_job(job(), started="incomplete")
    Path(core.DATA, "gone").symlink_to(Path(core.DATA, "missing"))
    configure(api_token="token")
    for _ in range(2):
        response = client.get("/metrics", headers={"Authorization": "Bearer token"})
        assert "korrektor_processing_seconds_avg 0" in response.text and admin._size_cache[1] > 0


def test_missing_and_damaged_backups(client, monkeypatch, storage):
    route = "/settings/backups/missing"
    assert client.get(route).status_code == 404
    assert client.post(route + "/verify").status_code == client.post(route + "/restore").status_code == 404
    upload = "/settings/backups-upload"
    for body in (None, b"zip", b"\x1f\x8bcorrupted"):
        files = {"file": ("invalid.tgz", body)} if body else {}
        assert "berror=" in redirect(client.post(upload, files=files))
    assert not list(storage.glob("*.tgz"))
    error = OSError("недоступно")
    monkeypatch.setattr(backup, "save_upload", Mock(side_effect=error))
    assert "недоступно" in redirect(client.post(upload, files={"file": ("bad.tgz", b"\x1f\x8b")}))
    monkeypatch.setattr(backup, "run", Mock(side_effect=error))
    assert not client.post("/settings/backup-now").json()["ok"]
    monkeypatch.setattr(backup, "path_of", lambda _: "test.tgz")
    monkeypatch.setattr(backup, "restore", Mock(side_effect=error))
    response = client.post(route + "/restore", data={"confirm": "ВОССТАНОВИТЬ"})
    assert response.json() == {"ok": False, "error": "недоступно"}


@pytest.mark.parametrize("body", [{"key": ["typo_quotes"]}, {"key": "typo_quotes", "value": "false"},
                                  {"key": "typo_quotes"}])
def test_setting_apply_rejects_ambiguous_input(storage, body):
    with pytest.raises(HTTPException) as err:
        asyncio.run(admin.settings_apply(SimpleNamespace(json=AsyncMock(return_value=body))))
    assert err.value.status_code == 400


def test_setting_apply_explicit_boolean(storage):
    web_request = Request({"type": "http", "headers": []})
    web_request.json = AsyncMock(return_value={"key": "typo_quotes", "value": False})
    assert asyncio.run(admin.settings_apply(web_request))["value"] is False
    assert core.load_settings()["typo_quotes"] is False
