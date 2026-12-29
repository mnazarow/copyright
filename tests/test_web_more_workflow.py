"""Согласование, уведомления и запуск обработчика в ограниченном окружении."""
import datetime as dt
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_storage_regressions as fixtures
from starlette.requests import Request
from test_backup_consistency import _review
from test_storage_regressions import job
from test_worker_runtime import command  # noqa: F401

from app import analytics, control, core, notify, reports, users, worker, workflow
from app.pipeline import office

storage = fixtures.storage


def test_deadline_and_permission_matrix():
    settings = {"workflow_enabled": True, "workflow_sign_days": 2, "workflow_allow_self": True}
    doc = {"wf_state": "approved", "status": "done", "owner": "owner", "wf_since": "2024-02-28T12:00"}
    assert workflow.due(doc, settings) == dt.date(2024, 3, 1)
    assert workflow.due(dict(doc, wf_since="bad"), settings) is None
    corrector = {"role": "corrector", "login": "test"}
    assert workflow.allowed(None, doc, settings) == []
    assert "sign" not in workflow.allowed(dict(corrector, role="manager"), doc,
                                          dict(settings, workflow_sign_required=False))
    back = dict(doc, wf_state="returned")
    assert workflow.allowed(dict(corrector, role="author"), back, settings) == []
    assert workflow.allowed(corrector, back, settings) == ["take", "fixed"]
    assert workflow.allowed(corrector, dict(doc, wf_state="signed"), settings) == []


@pytest.fixture
def actor(storage, monkeypatch):
    core.update_settings(lambda s: s.update(workflow_enabled=True, workflow_sign_required=False,
                                            workflow_allow_self=True, workflow_require_verified=True))
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1234)})
    request.state.user = {"login": "editor", "role": "corrector"}
    monkeypatch.setattr(workflow, "threading", SimpleNamespace(Thread=lambda target, **k: SimpleNamespace(start=target)))
    return request


def test_invalid_or_concurrent_transition(actor, monkeypatch):
    jid = job()
    with pytest.raises(ValueError, match="неизвестное"):
        workflow.act(actor, jid, "send")
    core.save_state(jid, {"findings": "corrupt"})
    assert workflow.blockers(core.get_job(jid)) == ["состояние документа недоступно"]
    with pytest.raises(ValueError, match="состояние документа"):
        workflow.act(actor, jid, "approve")
    real_allowed = workflow.allowed

    def concurrent(user, row, settings):
        core.update_job(jid, wf_state="review")
        return real_allowed(user, row, settings)

    monkeypatch.setattr(workflow, "allowed", concurrent)
    with pytest.raises(ValueError, match="другой сотрудник"):
        workflow.act(actor, jid, "take")
    assert not workflow.history(jid)


def test_verify_after_rebuild_then_sign_without_manager(actor, storage, monkeypatch):
    jid, _, state = _review(storage)
    state["findings"][0]["status"] = "accepted"
    core.save_state(jid, state)
    with monkeypatch.context() as m:
        m.setattr(reports, "rebuild", lambda row, state: core.update_job(jid, verify_ok=0))
        with pytest.raises(ValueError, match="машинную проверку"):
            workflow.act(actor, jid, "approve")
    assert not workflow.history(jid)
    failed = Mock(side_effect=OSError("нет почты"))
    monkeypatch.setattr(workflow, "_notify", failed)
    assert workflow.act(actor, jid, "approve") == "signed"
    failed.assert_called_once()
    assert workflow.history(jid)[0]["state_to"] == "signed"
    reports.validate_approval(core.get_job(jid), core.load_state(jid))


def test_return_notifies_owner_and_handles_bitrix_outage(monkeypatch):
    st = {"email_enabled": True, "telegram_enabled": True, "webhook_url": "stub", "bitrix_auto": ["returned"],
              "bitrix_webhook": "stub"}
    monkeypatch.setattr(notify, "owner_email", lambda _: "owner@example.com")
    email, telegram, webhook, task = Mock(), Mock(), Mock(), Mock(side_effect=OSError("сбой"))
    monkeypatch.setattr(notify, "send_email", email)
    monkeypatch.setattr(notify, "send_telegram", telegram)
    monkeypatch.setattr(notify, "send_webhook", webhook)
    monkeypatch.setattr(control, "bitrix_task", task)
    workflow._notify(st, {"id": 8, "name": "Каталог <2>"}, "return", "returned", {"login": "автор"}, "A&B")
    assert email.call_args.args[-1] == ["owner@example.com"]
    assert "A&amp;B" in telegram.call_args.args[-1]
    assert webhook.call_args.args[-1]["state"] == "returned"
    assert "A&B" in task.call_args.args[-1]


def test_control_ignores_other_departments_and_unavailable_statistics(storage, monkeypatch):
    a, b = job(), job()
    core.update_job(a, department="A")
    core.update_job(b, department="B")
    stats = Mock(return_value=None)
    monkeypatch.setattr(analytics, "job_stats", stats)
    assert not control.overview(department="A")["rows"]
    stats.assert_called_once()
    assert stats.call_args.args[0]["id"] == a
    assert control._age_days("нет даты", dt.datetime.now()) is None


def test_bitrix_assignment_and_auto_failures(storage, monkeypatch):
    with pytest.raises(ValueError, match="адрес вебхука"):
        control._b24({"bitrix_webhook": "bad"}, "user.get", {})
    with pytest.raises(ValueError, match="не найдено"):
        control.bitrix_task({}, 999, "возврат")
    jid = job()
    monkeypatch.setattr(users, "get", lambda _: {})
    with pytest.raises(ValueError, match="ответственный"):
        control.bitrix_task({}, jid, "возврат")
    api = Mock(return_value={"task": {"id": "4"}})
    monkeypatch.setattr(control, "_b24", api)
    st = {"bitrix_group_id": "7", "bitrix_default_responsible": 3, "bitrix_auto": ["always"], "bitrix_webhook": "stub"}
    monkeypatch.setattr(core, "load_settings", lambda: st)
    control.bitrix_on_job(jid)
    api.assert_not_called()
    core.update_job(jid, findings=5)
    api.side_effect = OSError("сбой")
    control.bitrix_on_job(jid)
    assert not control.bitrix_task_of(jid)
    api.side_effect = None
    control.bitrix_on_job(jid)
    assert control.bitrix_task_of(jid)["task"] == "4"
    assert api.call_args.args[-1]["fields"]["GROUP_ID"] == 7


def test_worker_without_procfs(command, monkeypatch):  # noqa: F811
    monkeypatch.setattr(worker, "open", Mock(side_effect=PermissionError()))
    work = Mock()
    monkeypatch.setattr(core, "_run_job", work)
    assert worker.main(["job", "15"]) == 0
    work.assert_called_once_with(15)


def test_worker_non_main_thread_and_failed_cleanup(monkeypatch):
    monkeypatch.setattr(worker, "signal", SimpleNamespace(SIGTERM=15, SIG_IGN=1, signal=Mock(side_effect=ValueError)))
    monkeypatch.setattr(office, "kill_running", Mock(side_effect=OSError("завершен")))
    exit_process = Mock(side_effect=SystemExit)
    monkeypatch.setattr(worker, "os", SimpleNamespace(_exit=exit_process))
    with pytest.raises(SystemExit):
        worker._interrupted()
    exit_process.assert_called_once_with(worker.EXIT_INTERRUPTED)


def test_worker_parent_lost_during_poll(monkeypatch):
    wait = Mock()
    monkeypatch.setitem(sys.modules, "ctypes", SimpleNamespace(CDLL=Mock(side_effect=OSError)))
    monkeypatch.setattr(worker, "os", SimpleNamespace(environ={"KORREKTOR_PARENT_PID": "234"},
                                                      getppid=Mock(side_effect=[234, 234, 1])))
    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=wait))
    monkeypatch.setattr(worker, "threading", SimpleNamespace(Thread=lambda target, **k: SimpleNamespace(start=target)))
    monkeypatch.setattr(worker, "_interrupted", Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        worker._watch_parent()
    wait.assert_called_once_with(2)


def test_worker_cli_usage_exit(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["app.worker"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(worker.__file__, run_name="__main__")
    assert exc.value.code == 2
    assert "python -m app.worker" in capsys.readouterr().err
