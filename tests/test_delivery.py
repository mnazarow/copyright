"""Фальшивые транспорты и часы. Тесты не отправляют сообщений во внешние службы."""
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import analytics, control, core, notify, users


@pytest.fixture
def pending(monkeypatch, tmp_path):
    path = tmp_path / "sent.json"
    monkeypatch.setattr(notify, "REMIND_FILE", str(path))
    monkeypatch.setattr(notify, "pending_reviews", lambda st, only=None: [
        {"job": i, "name": f"Инструкция {i}", "pending": 5, "department": "ИТ", "owner": f"user{i}",
         "author": "", "url": f"/job/{i}", "days": 4} for i in (1, 2) if not only or only == i])
    monkeypatch.setattr(users, "all_users", list)
    monkeypatch.setattr(notify, "owner_email", lambda login: f"{login}@example.org")
    return path


def test_no_address_is_not_success(pending, monkeypatch):
    monkeypatch.setattr(notify, "owner_email", lambda login: None)
    result = notify.send_reminders({"email_enabled": True})
    assert result["docs"] == 2 and result["letters"] == 0
    assert result["result"]["почта"] != "ok" and not pending.exists()


@pytest.mark.parametrize("content", ["[]", "null", "{", '{"1":"non-date","2":15}', '{"1":"2100-01-01"}'])
def test_bad_delivery_ledger_is_repaired(pending, content, monkeypatch):
    pending.write_text(content)
    monkeypatch.setattr(notify, "send_email", lambda *args: "ok")
    assert notify.send_reminders({"email_enabled": True})["letters"] == 2
    assert set(json.loads(pending.read_text())) == {"1", "2"}


def test_partial_outage_only_retries_undelivered_jobs(pending, monkeypatch):
    sent = []

    def send(settings, subject, body, html, recipients):
        sent.append(recipients[0])
        if len(sent) == 1:
            raise OSError("SMTP unavailable")
        return "ok"

    monkeypatch.setattr(notify, "send_email", send)
    config = {"email_enabled": True}
    assert notify.send_reminders(config)["letters"] == 1
    assert set(json.loads(pending.read_text())) == {"2"}
    assert notify.send_reminders(config)["letters"] == 1
    assert notify.send_reminders(config)["docs"] == 0
    assert sent == ["user1@example.org", "user2@example.org", "user1@example.org"]


def test_author_is_also_department_corrector(pending, monkeypatch):
    sent = []
    monkeypatch.setattr(users, "all_users", lambda: [
        {"email": "user1@example.org", "role": "corrector", "active": 1, "department": " ит "},
        {"email": "inactive@example.org", "role": "corrector", "active": 0, "department": "ИТ"}])
    monkeypatch.setattr(notify, "send_email", lambda st, title, text, body, to: sent.append((to, text)) or "ok")
    config = {"email_enabled": True, "notify_to": "boss@example.org"}
    assert notify.send_reminders(config, only=1)["letters"] == 1
    assert sent[0][0] == ["user1@example.org"] and sent[0][1].count("Инструкция 1") == 1
    assert "Инструкция 2" not in sent[0][1]


def test_review_window_and_manual_reminder(monkeypatch):
    now = dt.datetime(2026, 2, 28, 13)
    jobs = [{"id": i, "name": str(i), "finished": (now - dt.timedelta(days=n)).isoformat(), "status": "done"}
            for i, n in enumerate([2, 3, 30, 31], 1)]
    monkeypatch.setattr(core, "list_jobs", lambda limit: [*jobs, {"status": "running"}, {"status": "done", "finished": "?"}])
    monkeypatch.setattr(core, "get_job", lambda i: jobs[i - 1])
    monkeypatch.setattr(core, "load_state", lambda i: {"findings": [{}, {"status": "accepted"}, {"status": "rejected"}]})
    assert [(r["job"], r["pending"]) for r in notify.pending_reviews({}, now)] == [(2, 1), (3, 1)]
    assert notify.pending_reviews({}, now, only=4)[0]["days"] == 31


class StopLoop(BaseException):
    pass


@pytest.mark.parametrize("kind,attempts", [("digest", 2), ("remind", 2), ("remind", 3)])
def test_schedule_records_success_only_after_delivery(tmp_path, monkeypatch, kind, attempts):
    clock = [0]
    calls = []

    def pause(s):
        clock[0] += s
        if clock[0] >= 5400:
            raise StopLoop

    def send(st):
        calls.append(clock[0])
        ok = len(calls) == attempts and attempts < 3
        result = {"почта": "ok" if ok else "SMTP unavailable"}
        return result if kind == "digest" else {"docs": 1, "letters": int(ok), "result": result}

    monkeypatch.setattr(notify, "time", SimpleNamespace(time=lambda: clock[0], sleep=pause))
    monkeypatch.setattr(core, "DATA", str(tmp_path))
    monkeypatch.setattr(core, "load_settings", lambda: {kind + "_enabled": True, kind + "_hour": 0, "digest_weekday": 0})
    monkeypatch.setattr(notify, "send_digest" if kind == "digest" else "send_reminders", send)
    with pytest.raises(StopLoop):
        (notify.digest_loop if kind == "digest" else notify.remind_loop)()
    assert calls == ([0, 3600] if kind == "digest" else [i * 600 for i in range(attempts)])
    assert bool(list(tmp_path.iterdir())) == (attempts == 2)


@pytest.mark.parametrize("security", ["ssl", "starttls", "none"])
def test_email_mime_and_transport(monkeypatch, security):
    events = []

    class Mail:
        def __init__(self, host, port, timeout, context=None):
            assert (host, port) == ("smtp.invalid", 2525)
            assert bool(context) == (security == "ssl")

        def starttls(self, context):
            events.append("tls")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            events.append("close")

        def login(self, login, secret):
            events.append(login)

        def send_message(self, message):
            events.append(message)

    monkeypatch.setattr(notify, "smtplib", SimpleNamespace(SMTP=Mail, SMTP_SSL=Mail))
    st = {"smtp_host": "smtp.invalid", "smtp_port": 2525, "smtp_user": "app@example.org",
          "smtp_security": security, "notify_to": "user@example.org; broken"}
    assert notify.send_email(st, "Тест", "текст", "<b>текст</b>", attachments=[
        ("сводка.pdf", b"%PDF", "application", "pdf")]) == "ok"
    assert ("tls" in events) == (security == "starttls") and events[-1] == "close"
    assert events[-3] == "app@example.org"
    msg = events[-2]
    assert str(msg["To"]) == "user@example.org"
    file, = msg.iter_attachments()
    assert file.get_filename() == "сводка.pdf" and file.get_payload(decode=True) == b"%PDF"


@pytest.mark.parametrize("channel", ["telegram", "webhook", "both"])
def test_failed_channel_does_not_cancel_others(monkeypatch, channel):
    sent = []

    def post(url, **kw):
        sent.append(kw)
        if channel == "both":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(503 if ("json" in kw) == (channel == "telegram") else 200)

    monkeypatch.setattr(httpx, "post", post)
    st = {"telegram_enabled": True, "telegram_token": "stub", "telegram_chat": "test", "webhook_url": "https://test.invalid"}
    result = notify.dispatch(st, "done", "A < B", "A & B", "", {"event": "done"})
    assert sum(v == "ok" for v in result.values()) == int(channel != "both")
    assert "A &lt; B" in sent[0]["json"]["text"] and "A &amp; B" in sent[0]["json"]["text"]
    assert json.loads(sent[1]["content"]) == {"event": "done"}


@pytest.mark.parametrize("response", [{}, {"result": {}}, {"result": {"task": {}}}, {"error": "UNAVAILABLE"}])
def test_bitrix_does_not_mark_an_unconfirmed_task(monkeypatch, tmp_path, response):
    monkeypatch.setattr(core, "get_job", lambda jid: {"name": "Сводка"})
    monkeypatch.setattr(core, "job_dir", lambda jid: str(tmp_path))
    monkeypatch.setattr(users, "get", lambda login: None)
    monkeypatch.setattr(analytics, "job_stats", lambda job: None)
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(200, json=response))
    st = {"bitrix_webhook": "https://test.invalid/rest/1/dev/", "bitrix_default_responsible": 12}
    with pytest.raises(ValueError, match="Битрикс24"):
        control.bitrix_task(st, 1, "проверить")
    assert control.bitrix_task_of(1) is None and not Path(tmp_path, "bitrix.json").exists()


def test_only_listed_documents_are_delivered_via_telegram(monkeypatch, pending):
    rows = [{"job": i, "name": f"Документ {i}", "pending": 1, "department": "", "owner": "worker",
             "author": "Автор", "days": 8} for i in range(1, 32)]
    monkeypatch.setattr(notify, "pending_reviews", lambda st, only=None: rows)
    messages = []
    monkeypatch.setattr(notify, "send_telegram", lambda st, summary: messages.append(summary) or "ok")
    st = {"telegram_enabled": True}
    notify.send_reminders(st)
    assert len(json.loads(pending.read_text())) == 30 and "Документ 31" not in messages[0]
    assert notify.send_reminders(st)["docs"] == 1 and "Документ 31" in messages[1]
    assert notify.send_reminders(st)["docs"] == 0


def test_long_telegram_names_are_never_cut_in_the_middle(monkeypatch, pending):
    rows = [{"job": i, "name": f"N{i} " + "&" * 200, "pending": 1, "department": "", "owner": "worker",
             "author": "Автор", "days": 8} for i in range(1, 8)]
    monkeypatch.setattr(notify, "pending_reviews", lambda st, only=None: rows)
    messages = []
    monkeypatch.setattr(notify, "send_telegram", lambda st, summary: messages.append(summary) or "ok")
    notify.send_reminders({"telegram_enabled": True})
    sent = json.loads(pending.read_text())
    assert 0 < len(sent) < len(rows) and len(messages[0]) <= 4000
    assert messages[0].endswith("(Автор)")
    assert messages[0].count("&amp;") == len(sent) * 200


@pytest.mark.parametrize("mode,expected", [("goal", True), ("always", True), ("unverified", True),
                                           ("disabled", False), ("already_sent", False), ("running", False)])
def test_automatic_bitrix_task_uses_policy(tmp_path, monkeypatch, mode, expected):
    work = {"status": "running" if mode == "running" else "done", "pages": 10, "findings": 4, "verify_ok": False}
    monkeypatch.setattr(core, "get_job", lambda jid: work)
    monkeypatch.setattr(core, "job_dir", lambda jid: str(tmp_path))
    if mode == "already_sent":
        (tmp_path / "bitrix.json").write_text('{"task":12}')
    config = {"bitrix_auto": [mode] if mode in {"goal", "unverified"} else ["always"],
              "bitrix_webhook": "" if mode == "disabled" else "https://bitrix.invalid", "goal_density": 2}
    calls = []
    monkeypatch.setattr(core, "load_settings", lambda: config)
    monkeypatch.setattr(control, "bitrix_task", lambda st, jid, reason: calls.append((jid, reason)))
    control.bitrix_on_job(7)
    assert len(calls) == int(expected)
    if expected:
        assert calls[0][0] == 7 and calls[0][1]
