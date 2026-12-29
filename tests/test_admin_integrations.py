"""Импорт настроек, проверка подключений и привязка пользователей. Только локальные заглушки."""
import asyncio
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import test_restore_and_actions as fixtures
from fastapi import UploadFile

from app import certlogin, core, main, notify, oidc, users
from app.pipeline import llm
from app.settings_schema import DEFAULTS, SCHEMA

storage = fixtures.storage
client = fixtures.client


@pytest.mark.parametrize("content", [b"", b"{", b"null", b"[]", b"27", b"false", b"\xff\xfe", b'{"label":'])
def test_invalid_settings_leave_previous_state(client, content):
    path = Path(core.SETTINGS_FILE)
    before = path.read_bytes()
    response = client.post("/settings/import", files={"file": ("settings.json", content)})
    assert response.status_code == 400 and path.read_bytes() == before


def test_settings_round_trip_and_reset(client, monkeypatch):
    monkeypatch.setattr(core, "apply_log_level", lambda *args: None)
    core.update_settings(lambda s: s.update(smtp_password="private-test-value", max_pages=83))
    result = client.get("/settings/export")
    assert result.status_code == 200 and "attachment" in result.headers["content-disposition"]
    public = result.json()
    assert public["max_pages"] == 83 and all(public[k] == "" for k, v in SCHEMA.items() if v["type"] == "secret")
    assert client.get("/settings/export?secrets_too=1").json()["smtp_password"] == "private-test-value"
    public.update(max_pages="65", passes=["text", "unknown", {}], unexpected="value")
    # Временная БД защищена от фоновой очереди блокировкой текущего потока.
    file = UploadFile(io.BytesIO(json.dumps(public).encode("utf-8-sig")), filename="профиль.json")
    r = asyncio.run(main.settings_import(None, file))
    assert r.status_code == 303
    st = core.load_settings()
    assert st["max_pages"] == 65 and st["passes"] == ["text"] and "unexpected" not in st
    assert st["smtp_password"] == "private-test-value"
    assert main.settings_reset(None).status_code == 303
    after = core.load_settings()
    assert after["smtp_password"] == "private-test-value" and after["max_pages"] == DEFAULTS["max_pages"]


def test_prompt_import_and_download(client):
    original = client.get("/settings/prompt/download").content
    custom = "# МАСТЕР-ПРОМПТ\n\nПроверка терминов".encode()
    for data, expected in [(custom, 303), (b"invalid", 400), (b"\xff", 400)]:
        r = client.post("/settings/prompt", files={"file": ("настройки.md", data)}, follow_redirects=False)
        assert r.status_code == expected
        assert client.get("/settings/prompt/download").content == custom
    assert client.post("/settings/prompt", data={"reset": "1"}, follow_redirects=False).status_code == 303
    assert client.get("/settings/prompt/download").content == original


@pytest.mark.parametrize("full", [False, True])
def test_model_diagnostics_lock(client, monkeypatch, full):
    calls = []
    def diagnose(st, enabled):
        calls.append(enabled)
        return True, [str(enabled), "ok"]

    monkeypatch.setattr(llm, "diagnose", diagnose)
    with main._test_ai_lock:
        assert not client.post("/settings/test-ai").json()["ok"] and not calls
    data = client.post(f"/settings/test-ai?full={int(full)}").json()
    assert data == {"ok": True, "answer": f"{full}\nok"} and calls == [full]


@pytest.mark.parametrize("status", [200, 429, 503])
def test_grammar_service_diagnostics(client, monkeypatch, status):
    def check(url, **kw):
        assert url.endswith("/v2/check") and kw["data"]["language"] == "ru-RU"
        return httpx.Response(status, request=httpx.Request("POST", url), json={"matches": [{}]})
    monkeypatch.setattr(httpx, "post", check)
    assert client.post("/settings/test-lt").json()["ok"] == (status == 200)


@pytest.mark.parametrize("sent,expected", [({}, False), ({"почта": "ok"}, True), ({"почта": "ошибка"}, False)])
def test_test_notification_displays_channel_result(client, monkeypatch, sent, expected):
    monkeypatch.setattr(notify, "send_test", lambda st: sent)
    assert client.post("/settings/test-notify").json()["ok"] == expected


@pytest.mark.parametrize("mode", ["active", "disabled", "tls_failed", "offline", "rejected", "bind_error"])
def test_directory_account(storage, monkeypatch, mode):
    events = []

    class Entry:
        displayName, mail, department = "Иван Петров", "ivan@example.org", "Продажи"

        def __contains__(self, key):
            return hasattr(self, key)

    class Connection:
        entries = (Entry(),)

        def __init__(self, server, **kwargs):
            if mode == "offline":
                raise OSError("offline")
            assert kwargs["user"] == "corp/ivan"

        def start_tls(self):
            events.append("tls")
            return mode != "tls_failed"

        def bind(self):
            events.append("bind")
            if mode == "bind_error":
                raise OSError("server closed")
            return mode != "rejected"

        def search(self, base, query, attributes):
            assert "ivan" in query and base == "people" and "department" in attributes

        def unbind(self):
            events.append("closed")

    fake = SimpleNamespace(Tls=lambda **kw: kw, Server=lambda url, **kw: url, NONE=0, Connection=Connection,
                           utils=SimpleNamespace(conv=SimpleNamespace(escape_filter_chars=str)))
    monkeypatch.setitem(sys.modules, "ldap3", fake)
    if mode == "disabled":
        users.save("ivan", source="ldap", active=0)
    settings = {"ldap_enabled": True, "ldap_url": "ldap://corp.invalid", "ldap_starttls": True,
                "ldap_bind_template": "corp/{login}", "ldap_search_base": "people"}
    u, reason = users.authenticate("ivan", "simulated", settings)
    if mode == "active":
        assert reason is None and (u["name"], u["source"], u["department"]) == ("Иван Петров", "ldap", "Продажи")
    else:
        assert u is None and reason == {"disabled": "disabled", "rejected": "bad"}.get(mode, "ldap")
    if mode != "offline":
        assert events[-1] == "closed"
    if mode == "tls_failed":
        assert "bind" not in events


@pytest.mark.parametrize("mapping,dn", [("uid", "UID=worker+OU=Sales"), ("cn", "/C=RU/O=Sales/CN=worker"),
                                        ("email", "CN=Иванов\\, Иван,E=Person@example.org")])
def test_certificate_mapping(storage, mapping, dn):
    users.save("worker", email="person@example.org")
    st = {"cert_proxy_secret": "proxy-secret-for-fixture", "cert_map": mapping}
    request = SimpleNamespace(headers={"x-korrektor-proxy-secret": st["cert_proxy_secret"],
                                       "X-SSL-Client-Verify": "SUCCESS", "X-SSL-Client-S-DN": dn})
    assert certlogin.identify(request, st)[0]["login"] == "worker"
    users.save("worker", email="person@example.org", active=0)
    assert "отключена" in certlogin.identify(request, st)[1]
    if mapping == "email":
        users.save("another", email="person@example.org")
        assert "нескольких" in certlogin.identify(request, st)[1]


def test_discovery_cache_and_mapping(monkeypatch):
    monkeypatch.setattr(oidc, "_discovery", {})
    seen = []

    def lookup(url, timeout):
        seen.append(url)
        return httpx.Response(200, request=httpx.Request("GET", url),
                              json={"authorization_endpoint": "https://login.invalid/start"})

    monkeypatch.setattr(httpx, "get", lookup)
    st = {"oidc_issuer": "https://login.invalid/", "oidc_role_claim": "realm.roles,groups",
          "oidc_manager_values": "/lead", "oidc_corrector_values": "staff"}
    assert oidc.discover(st) == oidc.discover(st) and len(seen) == 1
    assert oidc.role_from_claims(st, {"realm": {"roles": ["STAFF"]}, "groups": "/Lead"}) == "manager"
    assert oidc.role_from_claims(st, {"groups": []}) is None
