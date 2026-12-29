"""Отдельное письмо владельцу, пропущенные уведомления и ошибки каналов."""
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import test_storage_regressions as fixtures
from test_storage_regressions import job

from app import analytics, control, core, notify, users

storage = fixtures.storage


def test_empty_channel_settings():
    assert notify.send_email({}, "Отчет", "...") == "нет получателей"
    assert "SMTP" in notify.send_email({}, "Отчет", "...", to=["a@example.org"])
    assert "токен" in notify.send_telegram({}, "текст")
    assert "адрес" in notify.send_webhook({}, {})


def test_failed_starttls_closes_transport(monkeypatch):
    mail = MagicMock()
    mail.starttls.side_effect = OSError("no STARTTLS")
    monkeypatch.setattr(notify.smtplib, "SMTP", Mock(return_value=mail))
    with pytest.raises(OSError, match="STARTTLS"):
        notify.send_email({"smtp_host": "smtp.invalid"}, "Тест", "текст", to=["a@example.org"])
    mail.__exit__.assert_called_once()
    mail.send_message.assert_not_called()


@pytest.mark.parametrize("mode", ["custom", "standard", "duplicate", "failed", "missing"])
def test_notify_job_owners(storage, monkeypatch, mode):
    uid = job()
    users.save("writer", email="writer@example.org")
    core.update_job(uid, name="Глава {pages}", status="failed" if mode == "failed" else "done", owner="writer",
                    error="Нет шрифта")
    st = {"email_enabled": True, "notify_to": "team@example.org; Team@example.org", "notify_events": ["done", "failed"],
          "mail_template_done": "Название {name} ({pages}) — {url}" if mode == "custom" else ""}
    if mode == "duplicate":
        st["notify_to"] += "; WRITER@example.org"
    monkeypatch.setattr(core, "load_settings", lambda: st)
    send = Mock(return_value="ok")
    monkeypatch.setattr(notify, "send_email", send)
    notify.job_event(999 if mode == "missing" else uid)
    if mode == "missing":
        send.assert_not_called()
        return
    first = send.call_args_list[0].args
    if mode == "duplicate":
        assert first[4] == ["team@example.org", "WRITER@example.org"] and send.call_count == 1
        return
    second = send.call_args_list[1].args
    assert first[4] == ["team@example.org"] and second[4] == ["writer@example.org"]
    if mode == "custom":
        assert second[2] == f"Название Глава {{pages}} (1) — /job/{uid}"
        assert "Страниц" in first[2] and "Плотность" not in first[2]
    else:
        assert first[2] == second[2] and ("Нет шрифта" in first[2]) == (mode == "failed")


def test_postprocessing_is_best_effort(storage, monkeypatch, caplog):
    monkeypatch.setattr(core, "load_settings", Mock(side_effect=OSError("configuration unavailable")))
    monkeypatch.setattr(control, "bitrix_on_job", Mock(side_effect=TimeoutError("not connected")))
    notify._after_job(42)
    assert "уведомление по заданию 42" in caplog.text and "Битрикс24 по заданию 42" in caplog.text


def test_weekly_summary_trend_and_ranking(monkeypatch):
    kpi = {"docs": 25, "pages": 102, "density": 3, "precision": 88, "verify_rate": 98}
    stats = {"kpi": kpi, "density": [{"name": "Лист", "density": 3}], "top_rules": [{"label": "Регистр", "n": 4}]}
    monkeypatch.setattr(analytics, "analytics", Mock(side_effect=[stats, {"kpi": dict(kpi, density=2)}]))
    send = Mock(return_value="ok")
    monkeypatch.setattr(notify, "send_webhook", send)
    assert notify.send_digest({"goal_density": 5, "webhook_url": "https://example.invalid"}) == {"вебхук": "ok"}
    payload = send.call_args.args[1]
    assert payload["event"] == "digest" and not payload["over_goal"] and payload["prev_kpi"]["density"] == 2
    monkeypatch.setattr(analytics, "analytics", Mock(side_effect=[dict(stats, top_rules=[]), {"kpi": dict(kpi, density=2)}]))
    text, payload = notify.digest_text({"goal_density": 1})
    assert "+50.0 %" in text and "Лист" in text and "Частые" not in text


@pytest.mark.parametrize("loop", [notify.remind_loop, notify.digest_loop])
def test_schedule_continues_after_failure(storage, monkeypatch, loop, tmp_path, caplog):
    notify._write_mark(tmp_path / "absent" / "mark", "sent")
    assert "не записана" in caplog.text
    monkeypatch.setattr(core, "load_settings", Mock(side_effect=OSError("missing")))
    monkeypatch.setattr(notify, "time", SimpleNamespace(sleep=Mock(side_effect=SystemExit)))
    with pytest.raises(SystemExit):
        loop()
    notify.time.sleep.assert_called_once_with(600)
    assert "missing" in caplog.text


@pytest.mark.parametrize("ok", [True, False])
def test_reminders_fallback_to_webhook(storage, monkeypatch, tmp_path, ok):
    uid = job()
    assert not notify.pending_reviews({}, only=uid)
    core.save_state(uid, {"findings": [{"status": "new"}]})
    monkeypatch.setattr(notify, "REMIND_FILE", str(tmp_path / "reminders"))
    monkeypatch.setattr(notify, "send_telegram", Mock(side_effect=TimeoutError("late")))
    webhook = Mock(return_value="ok", side_effect=None if ok else OSError("connection closed"))
    monkeypatch.setattr(notify, "send_webhook", webhook)
    res = notify.send_reminders({"telegram_enabled": True, "webhook_url": "https://example.invalid"}, only=uid)
    assert "ошибка" in res["result"]["Telegram"] and (res["result"]["вебхук"] == "ok") == ok
    assert bool(notify.reminder_dates()) == ok and webhook.call_args.args[1]["items"][0]["job"] == uid
