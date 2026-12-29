"""Только временная база. Циклы и сигналы фоновых процессов проверяются без реальных сигналов."""
import fcntl
import importlib.util
import io
import json
import os
import signal
import sqlite3
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_storage_regressions as fixtures
from test_storage_regressions import job

from app import batch, core, notify, users
from app.pipeline import common, run

storage = fixtures.storage


@pytest.fixture
def service(storage, monkeypatch):
    """Отдельный экземпляр диспетчера, чтобы имитация часов не затрагивала другие рабочие потоки."""
    spec = importlib.util.spec_from_file_location("app.isolated_core", core.__file__)
    module = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as patch:
        patch.setenv("KORREKTOR_DATA", core.DATA)
        patch.setenv("KORREKTOR_SECRET", "test-only")
        patch.delenv("KORREKTOR_BUILD", raising=False)
        patch.delenv("KORREKTOR_ATTEMPT_ID", raising=False)
        patch.setattr(subprocess, "run", Mock(side_effect=FileNotFoundError("git")))

        def source(path, *args, **kwargs):
            if str(path).endswith("/BUILD"):
                raise FileNotFoundError
            return open(path, *args, **kwargs)

        patch.setattr(module, "open", source, raising=False)
        spec.loader.exec_module(module)
        assert not module.BUILD and module.SECRET == "test-only"
    monkeypatch.delenv("KORREKTOR_ATTEMPT_ID", raising=False)
    return module


@pytest.mark.parametrize("log,status,expected", [
    (1, "", ""), (0, "", "123 2026-03-01"), (0, " M app/core.py", "123+ 2026-03-01"),
    (FileNotFoundError(), "", ""),
])
def test_version_from_git(service, tmp_path, monkeypatch, log, status, expected):
    (tmp_path / ".git").mkdir()
    service.ROOT = str(tmp_path)
    service.BUILD_FILE = str(tmp_path / "BUILD")
    monkeypatch.delenv("KORREKTOR_BUILD", raising=False)
    result = [log if isinstance(log, Exception) else SimpleNamespace(returncode=log, stdout="123 2026-03-01"),
              SimpleNamespace(returncode=0, stdout=status)]
    service.subprocess = SimpleNamespace(SubprocessError=subprocess.SubprocessError, run=Mock(side_effect=result))
    assert service._build() == expected
    monkeypatch.setenv("KORREKTOR_BUILD", "456 2026-03-02")
    assert service._build() == "456 2026-03-02"
    assert service.build_label("123 dev") == "сборка 123 от dev"


def test_secret_concurrent_creator(service, monkeypatch):
    monkeypatch.delenv("KORREKTOR_SECRET", raising=False)
    path = Path(service.DATA, ".secret")

    def publish(*args):
        path.write_text("other-process")
        raise FileExistsError

    service.os = SimpleNamespace(path=os.path, environ=os.environ, O_WRONLY=os.O_WRONLY,
                                 O_CREAT=os.O_CREAT, O_EXCL=os.O_EXCL, open=publish)
    assert service._secret() == "other-process"
    path.write_text("")
    with pytest.raises(RuntimeError, match="ключ"):
        service._secret()


@pytest.mark.parametrize("content", ["[]", "?", '{"_version":"bad","max_pages":35}', '{"_version":1e999}'])
def test_bad_settings_do_not_mutate_defaults_or_file(storage, content):
    path = Path(core.SETTINGS_FILE)
    path.write_text(content)
    loaded = core.load_settings()
    if "max_pages" in content:
        assert loaded["max_pages"] == 35
    loaded["passes"].append("unknown")
    assert "unknown" not in core.DEFAULTS["passes"] and path.read_text() == content
    assert core.coerce("goal_density", "NaN") == core.DEFAULTS["goal_density"]


@pytest.mark.parametrize("read_only", [False, True])
def test_legacy_settings_migration(storage, monkeypatch, read_only):
    path = Path(core.SETTINGS_FILE)
    path.write_text('{"_version":12,"report_formats":["docx"]}')
    if read_only:
        monkeypatch.setattr(core, "save_settings", Mock(side_effect=PermissionError()))
    st = core.load_settings()
    assert st["report_formats"] == ["docx", "docx_review"]
    assert json.loads(path.read_text())["_version"] == (12 if read_only else core.SETTINGS_VERSION)
    assert core._migrate(dict(st, _version=12)) == st
    assert core._migrate(st.copy()) == st


def test_invalid_single_setting(service):
    real = service.coerce

    def convert(k, v):
        if k == "max_pages":
            raise ValueError("invalid")
        return real(k, v)

    service.coerce = convert
    service.save_settings({"max_pages": 7, "retention_days": 33})
    st = service.load_settings()
    assert st["max_pages"] == service.DEFAULTS["max_pages"] and st["retention_days"] == 33


@pytest.mark.parametrize("failure", ["open", "json"])
def test_atomic_setting_failure(service, failure):
    path = Path(service.SETTINGS_FILE)
    before = path.read_bytes()
    if failure == "open":
        service.open = Mock(side_effect=PermissionError())
    with pytest.raises(PermissionError if failure == "open" else TypeError):
        service._write_settings({"bad": object()})
    assert path.read_bytes() == before and not list(path.parent.glob("settings.json.*.tmp"))


def test_sqlite_wal_fallback(service, tmp_path, caplog):
    service.DB_FILE = ":memory:"
    with service.db() as c:
        assert c.execute("SELECT 1").fetchone()[0] == 1 and not service._wal["on"]
    service._enable_wal()
    assert "WAL недоступен" in caplog.text
    service.DB_FILE = str(tmp_path / "missing" / "db")
    service._enable_wal()
    assert "WAL не включен" in caplog.text
    service.DB_FILE = str(tmp_path / "broken")
    Path(service.DB_FILE).write_bytes(b"not a database")
    service._wal["on"] = None
    with service.db() as c, pytest.raises(sqlite3.DatabaseError):
        c.execute("SELECT * FROM sqlite_master")


def test_service_lock_and_directory_switch(service, tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="занята"):
        service._claim_service()
    service.DATA = str(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", Mock(side_effect=PermissionError()))
        with pytest.raises(PermissionError):
            service._claim_service()
    service._claim_service()
    try:
        previous = service._service_lock[2]
        service.DATA = str(tmp_path / "other")
        os.mkdir(service.DATA)
        service._claim_service()
        with pytest.raises(OSError):
            os.fstat(previous)
    finally:
        os.close(service._service_lock[2])


def test_prompt_copy_failure_retry(service, tmp_path, caplog):
    service.APP_DIR = str(tmp_path)
    old = tmp_path / "prompts" / "custom_prompt.md"
    old.parent.mkdir()
    old.write_text("original")
    service.shutil = Mock(copy=Mock(side_effect=PermissionError()))
    with service.db() as c:
        c.execute("DELETE FROM app_meta WHERE key='prompt_migrated'")
        with pytest.raises(PermissionError):
            service._import_prompt(c, str(old))
        service._import_prompt(c, None)
        assert "не удалось перенести" in caplog.text
        assert not c.execute("SELECT * FROM app_meta WHERE key='prompt_migrated'").fetchone()
        Path(service.CUSTOM_PROMPT).write_text("current")
        service._import_prompt(c, None)
        assert Path(service.CUSTOM_PROMPT).read_text() == "current"


def test_job_access_and_incomplete_restart(service):
    jid = job("batch")
    service.update_job(jid, owner="me", status="running")
    assert service.list_jobs(owner="me") == service.list_jobs(batch="batch", owner=users.Scope("me"))
    assert not service.list_jobs(owner="other")
    assert service.update_job(jid) is None
    assert not service.restart_job(jid)
    service._reset_job(jid, None)
    assert service.get_job(jid)["status"] == "running"
    assert service.cancel_job(jid) == "stopped"
    folder = Path(service.job_dir(jid))
    (folder / "state.json").write_text("invalid")
    assert service.load_state(jid) is None
    (folder / "source.pdf").unlink()
    assert service.restart_job(jid)
    row = service.get_job(jid)
    assert row["status"] == "failed" and "подготовке" in row["error"]


def test_lock_files_released_on_io_failure(service, monkeypatch):
    jid = job()
    lk = service.state_lock(jid)
    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", Mock(side_effect=OSError()))
        with lk:
            assert lk.fh is None
    with lk:
        handle = lk.fh
        lk.fh = Mock(close=Mock(side_effect=OSError()))
        handle.close()
    assert lk.fh is None and lk.depth == 0
    with lk:
        assert lk.fh is not None


def test_inline_postprocessing_failures(service, monkeypatch, caplog):
    monkeypatch.setenv("KORREKTOR_JOB_PROCESS", "off")
    service._run_job = Mock()
    monkeypatch.setattr(notify, "job_event_async", Mock(side_effect=RuntimeError("notify offline")))
    monkeypatch.setattr(batch, "maybe_finish", Mock(side_effect=RuntimeError("batch offline")))
    service.trim_memory = Mock()
    service._process(111)
    service._process(job())
    service._process(job("docs"))
    assert service.trim_memory.call_count == 2 and service._run_job.call_count == 2
    batch.maybe_finish.assert_called_once_with("docs")
    assert "batch offline" in caplog.text and "notify offline" in caplog.text


@pytest.mark.parametrize("event", ["restarted", "interrupted", "deleted"])
def test_job_notifications_require_current_attempt(service, monkeypatch, event):
    uid = job("delivery")

    def supervise(jid):
        if event == "restarted":
            service.update_job(jid, attempt_id=2)
        elif event == "deleted":
            service.delete_job(jid)
        else:
            return "interrupted"

    service._supervise = supervise
    service.finish_batch = Mock()
    monkeypatch.setenv("KORREKTOR_JOB_PROCESS", "1")
    monkeypatch.setattr(notify, "job_event_async", Mock())
    service._process(uid)
    notify.job_event_async.assert_not_called()
    service.finish_batch.assert_not_called()


def test_log_unavailable_and_missing_job(service):
    assert service._supervise(999) is None and service._run_job(999) is None
    service._job_log_line(999, "missing")
    jid = job()
    Path(service.job_dir(jid), "job.log").mkdir()
    service._run_job(jid)
    assert "журнал задания" in service.get_job(jid)["error"]
    service._spawn = Mock(side_effect=OSError("no resources"))
    service._supervise(jid)
    assert "не запустился" in service.get_job(jid)["error"]
    assert "SIGINT" in service._death_reason(-signal.SIGINT, False)
    assert "кодом 5" in service._death_reason(5, False)


def test_forced_shutdown_after_grace(service):
    jid = job()
    service.update_job(jid, status="running")
    service.BUSY[jid] = 0
    service.CANCEL.add(jid)
    proc = SimpleNamespace(pid=45, returncode=-9, wait=Mock(side_effect=[
        subprocess.TimeoutExpired("fake", 1), subprocess.TimeoutExpired("fake", 1),
        subprocess.TimeoutExpired("fake", 1), -9, OSError("pid gone")]))
    service._spawn = Mock(return_value=proc)
    service.os = SimpleNamespace(path=os.path, makedirs=os.makedirs, kill=Mock(side_effect=OSError()))
    service._kill_group = Mock()
    service.time = SimpleNamespace(time=Mock(side_effect=[5, 20, 70]))
    service._supervise(jid)
    assert service._kill_group.call_count == 2 and jid not in service.CANCEL
    service.os.kill.assert_called_once_with(proc.pid, signal.SIGUSR1)
    assert service.get_job(jid)["step"] == "Остановлено"


@pytest.mark.parametrize("mode", ["done", "failed", "timeout"])
def test_batch_watchdog(service, monkeypatch, mode, caplog):
    monkeypatch.setenv("KORREKTOR_JOB_PROCESS", "1")
    job("pack")
    job("pack")
    status = 0 if mode == "done" else 1
    waits = [subprocess.TimeoutExpired("fake", 1), OSError()] if mode == "timeout" else [status, status]
    proc = SimpleNamespace(returncode=status, wait=Mock(side_effect=waits))
    service._spawn = Mock(return_value=proc)
    service._kill_group = Mock()
    service.finish_batch("pack")
    service._spawn.assert_called_once_with(["batch", "pack"])
    service._kill_group.assert_called_once_with(proc)
    assert ("не завершилась" in caplog.text) == (mode == "timeout")
    assert ("завершился с кодом" in caplog.text) == (status != 0)


@pytest.mark.parametrize("settings", ["{", "null", '[["max_pages", 8], ["bad"]]'])
def test_status_watchdog_survives_local_io_errors(service, monkeypatch, settings, caplog):
    jid = job()
    service.update_job(jid, settings=settings)
    folder = service.job_dir(jid)
    log = io.StringIO()
    watchdog = {}
    writes = []
    elapsed = [10]

    def write(**kw):
        if set(kw) in ({"beat"}, {"step", "beat"}):
            raise sqlite3.OperationalError("locked")
        writes.append(kw)

    def process(d, name, st, emit, progress, key, *, status, should_stop):
        assert st["max_pages"] == service.DEFAULTS["max_pages"]
        watchdog["emit"] = emit
        progress(.1, "Разбор")
        progress(.2, "Разбор")
        status("ожидание")
        service.CANCEL.add(jid)
        status("отмена")
        service.CANCEL.clear()
        log.close()
        progress(1, "Готово")
        return {"pages": 1, "verify": {"ok": True}}

    def tick(_):
        elapsed[0] += 30
        return elapsed[0] > 75

    def thread(target, **kw):
        return SimpleNamespace(start=target)

    event = threading.Event()
    event.wait = tick
    service.threading = SimpleNamespace(Thread=thread, Lock=threading.Lock, Event=lambda: event)
    service.time = SimpleNamespace(time=lambda: elapsed[0])
    service.write_json_atomic = Mock(side_effect=OSError("disk full"))
    monkeypatch.setattr(run, "process", process)
    caplog.set_level("INFO", logger="korrektor")
    service._run_logged_job(jid, service.get_job(jid), folder, write, log)
    watchdog["emit"]("late write")
    assert writes[-1]["status"] == "done" and "late write" not in caplog.text
    assert "настройки задания повреждены" in caplog.text and "идет" in caplog.text and "timing.json" in caplog.text


def test_shutdown_reraises_despite_failed_status(service, monkeypatch, caplog):
    jid = job()
    monkeypatch.setattr(run, "process", Mock(side_effect=SystemExit(9)))

    def write(**kw):
        if kw.get("status") == "failed":
            raise OSError("status unavailable")

    with pytest.raises(SystemExit) as exc:
        service._run_logged_job(jid, service.get_job(jid), service.job_dir(jid), write, io.StringIO())
    assert exc.value.code == 9 and "статус ошибки не записан" in caplog.text


@pytest.mark.parametrize("mode", ["db-failed", "new-attempt", "error"])
def test_queue_survives_db_and_job_failures(service, mode, caplog):
    jid = job()
    service.update_job(jid, status="queued")
    db = service.db
    service.PAUSED.set()
    with service.service_activity() as admitted:
        assert not admitted and service._active == 0

    def sleep(seconds):
        if seconds == 1:
            service.PAUSED.clear()
            service.db = Mock(side_effect=sqlite3.OperationalError("locked"))
        elif seconds == 5:
            service.db = db
        else:
            raise AssertionError(seconds)

    def action(j):
        if mode == "new-attempt":
            service.BUSY[j] += 1
        elif mode == "db-failed":
            service.db = Mock(side_effect=[sqlite3.OperationalError("failed"), SystemExit()])
        raise OSError("worker failure")

    service._process = action
    service.time = SimpleNamespace(sleep=sleep)
    service._queue_event = Mock(wait=Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        service.worker_loop()
    assert "очередь заданий" in caplog.text and "worker failure" in caplog.text
    assert service.BUSY == ({jid: 2} if mode == "new-attempt" else {})
    assert core.get_job(jid)["status"] == ("running" if mode == "db-failed" else "failed")


def test_cleanup_and_memory_loops(service, monkeypatch, caplog):
    monkeypatch.setenv("MALLOC_ARENA_MAX", "2")
    service.ctypes = Mock()
    service.limit_malloc_arenas()
    service.ctypes.CDLL.assert_not_called()
    service.time = SimpleNamespace(sleep=Mock(side_effect=[None, SystemExit]))
    monkeypatch.setattr(common, "release_pdf_memory", Mock(side_effect=RuntimeError("pdf failed")))
    with pytest.raises(SystemExit):
        service.memory_loop()
    assert "освобождение памяти" in caplog.text
    assert not service.expired_jobs({})
    busy, idle = job(), job()
    service.BUSY[busy] = 1
    service.PAUSED.set()

    def sleep(delay):
        if delay == 60:
            service.PAUSED.clear()
            return
        raise SystemExit

    service.time = SimpleNamespace(sleep=sleep)
    service.trim_memory = Mock()
    monkeypatch.setattr(users, "cleanup_audit", Mock(side_effect=OSError("audit locked")))
    with pytest.raises(SystemExit):
        service.cleanup_loop()
    assert service.get_job(busy) and not service.get_job(idle)
    assert "очистка" in caplog.text
