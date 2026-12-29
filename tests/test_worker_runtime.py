"""Изолированный запуск, прерывание и сбои фонового обработчика без сигналов процессу pytest."""
import errno
import io
import json
import signal
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_storage_regressions as fixtures
from test_storage_regressions import job

from app import batch, core, worker
from app.pipeline import office, run
from app.pipeline.common import Cancelled

storage = fixtures.storage


@pytest.mark.parametrize("args", [[], ["job"], ["unknown", "1"], ["job", "1", "2"]])
def test_cli_usage(args, capsys):
    assert worker.main(args) == 2
    assert "python -m app.worker" in capsys.readouterr().err


@pytest.fixture
def command(monkeypatch, tmp_path):
    callbacks = {}
    monkeypatch.setattr(worker, "signal", SimpleNamespace(SIGTERM=signal.SIGTERM, SIGUSR1=signal.SIGUSR1,
                                                         signal=callbacks.__setitem__))
    monkeypatch.setattr(worker, "faulthandler", SimpleNamespace(enable=lambda: None))
    monkeypatch.setattr(core, "apply_log_level", lambda: None)
    monkeypatch.setattr(core, "BATCHES", str(tmp_path))
    monkeypatch.setattr(core, "CANCEL", set())
    monkeypatch.delenv("KORREKTOR_PARENT_PID", raising=False)
    real_open = open

    def file(path, *args):
        return io.StringIO() if path == "/proc/self/oom_score_adj" else real_open(path, *args)

    monkeypatch.setattr(worker, "open", file, raising=False)
    return callbacks


def test_worker_cancel_only_its_job(command, monkeypatch):
    def work(jid):
        assert jid == 42 and not core.CANCEL
        command[signal.SIGUSR1]()
        assert core.CANCEL == {42}
    monkeypatch.setattr(core, "_run_job", work)
    assert worker.main(["job", "42"]) == 0
    assert command[signal.SIGTERM] is worker._interrupted


def test_batch_worker_serializes_summaries(tmp_path, command, monkeypatch):
    import fcntl
    called = []

    def finish(key):
        with (tmp_path / ".summary.lock").open("a") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        called.append(key)

    monkeypatch.setattr(batch, "maybe_finish", finish)
    assert worker.main(["batch", "docs"]) == 0 and called == ["docs"]
    with (tmp_path / ".summary.lock").open("a") as check:
        fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("group_leader", [True, False])
def test_sigterm_cleanup(monkeypatch, group_leader):
    events = []
    monkeypatch.setattr(worker, "signal", SimpleNamespace(SIGTERM=15, SIG_IGN=1, signal=lambda *a: None))
    monkeypatch.setattr(office, "kill_running", lambda: events.append("office"))

    def finish(code):
        raise SystemExit(code)

    monkeypatch.setattr(worker, "os", SimpleNamespace(getpgid=lambda _: 7 if group_leader else 1, getpid=lambda: 7,
                                                     killpg=lambda pid, sig: events.append((pid, sig)), _exit=finish))
    with pytest.raises(SystemExit) as end:
        worker._interrupted()
    assert end.value.code == worker.EXIT_INTERRUPTED == core.EXIT_INTERRUPTED
    assert events == (["office", (7, 15)] if group_leader else ["office"])


@pytest.mark.parametrize("error,description", [
    (MemoryError(), "памяти"), (OSError(errno.ENOSPC, "ENOSPC"), "место"),
    (PermissionError(errno.EACCES, "EACCES", "work.pdf"), "work.pdf"),
    (sqlite3.OperationalError("database is locked"), "база данных занята"),
    (subprocess.TimeoutExpired("extract", 15), "15 с"), (ValueError(), "ValueError"),
])
def test_worker_failure_published_and_recoverable(storage, monkeypatch, error, description):
    jid = job()
    monkeypatch.delenv("KORREKTOR_ATTEMPT_ID", raising=False)

    def process(folder, name, st, log, progress, jid, status, should_stop):
        assert not should_stop()
        progress(0.42, "Вычитка")
        status("Ждем ответ")
        raise error

    monkeypatch.setattr(run, "process", process)
    core._run_job(jid)
    row = core.get_job(jid)
    assert row["status"] == "failed" and description in row["error"] and "Вычитка" in row["error"]
    assert "Traceback" not in row["error"] and "Traceback" in Path(core.job_dir(jid), "job.log").read_text()
    assert jid not in core.CANCEL


@pytest.mark.parametrize("result", ["stale", "cancelled", "done", "unverified"])
def test_attempt_and_timing(storage, monkeypatch, result):
    jid = job()
    folder = Path(core.job_dir(jid))
    generation = core.get_job(jid)["attempt_id"]
    monkeypatch.setenv("KORREKTOR_ATTEMPT_ID", str(generation + (result == "stale")))

    def process(folder, name, st, log, progress, jid, status, should_stop):
        assert st["_source_name"] == "source.pdf"
        progress(0.4, "Текст")
        if result == "cancelled":
            core.CANCEL.add(jid)
            assert should_stop()
        progress(0.9, "Сборка")
        return {"pages": 4, "verify": {"count": 3, "ok": result == "done", "passed": 25 if result == "done" else 24,
                                      "total": 25}}

    monkeypatch.setattr(run, "process", process)
    core._run_job(jid)
    row = core.get_job(jid)
    assert jid not in core.CANCEL
    if result == "stale":
        assert not (folder / "job.log").exists() and row["pages"] == 1
    elif result == "cancelled":
        assert row["status"] == "failed" and row["step"] == "Остановлено"
    else:
        assert (row["status"], row["pages"], row["findings"]) == ("done", 4, 3)
        assert bool(row["verify_ok"]) == (result == "done")
        assert [r["step"] for r in json.loads((folder / "timing.json").read_text())] == ["Текст", "Сборка"]


@pytest.mark.parametrize("cancel", [False, True])
def test_interrupt_requeues_only_active_attempt(storage, monkeypatch, cancel):
    jid = job()
    core.update_job(jid, status="running", attempts=2)
    core.BUSY[jid] = core.get_job(jid)["attempt_id"]
    monkeypatch.setattr(core, "_spawn", lambda args: SimpleNamespace(returncode=75, wait=lambda *a, **kw: None))
    monkeypatch.setattr(core, "_kill_group", lambda proc: None)
    monkeypatch.setattr(core, "kick", lambda: None)
    monkeypatch.setattr(core, "time", SimpleNamespace(sleep=lambda delay: core.CANCEL.add(jid) if cancel else None))
    assert core._supervise(jid) == "interrupted"
    row = core.get_job(jid)
    assert row["attempts"] == 1 and row["status"] == ("failed" if cancel else "queued")
    assert jid not in core.CANCEL


@pytest.mark.parametrize("stop", [False, True])
def test_pipeline_terminates_hung_child(tmp_path, stop):
    error = Cancelled if stop else subprocess.TimeoutExpired
    with pytest.raises(error):
        run.sh(["-c", "import time; time.sleep(60)"], tmp_path, timeout=0.1, should_stop=lambda: stop)


def test_script_progress_and_diagnostics(tmp_path):
    events = []
    code = """import sys
print("result")
for line in ("@progress 1/3", "@progress broken", "строка журнала", "@progress 3/3"):
    print(line, file=sys.stderr)
sys.exit(3)
"""
    rc, out, err = run.sh(["-c", code], tmp_path, on_progress=lambda i, n: events.append((i, n)))
    assert (rc, out.strip(), err.strip()) == (3, "result", "строка журнала")
    assert events == [(1, 3), (3, 3)]


@pytest.mark.parametrize("parent", ["invalid", "0", "stopped", "running"])
def test_watch_parent_never_runs_orphan_jobs(monkeypatch, parent):
    import sys

    # Никаких настоящих сигналов, фоновых потоков и вызовов Linux prctl.
    def stop():
        raise SystemExit(worker.EXIT_INTERRUPTED)
    pids = iter([100, 1] if parent == "running" else [1])
    pid = parent if parent in {"invalid", "0"} else "100"
    monkeypatch.setattr(worker, "os", SimpleNamespace(environ={"KORREKTOR_PARENT_PID": pid}, getppid=lambda: next(pids)))
    monkeypatch.setitem(sys.modules, "ctypes", SimpleNamespace(CDLL=lambda *a, **k: None))
    monkeypatch.setattr(worker, "threading", SimpleNamespace(Thread=lambda target, **k: SimpleNamespace(start=target)))
    monkeypatch.setattr(worker, "_interrupted", stop)
    if parent in {"0", "invalid"}:
        assert worker._watch_parent() is None
    else:
        with pytest.raises(SystemExit) as err:
            worker._watch_parent()
        assert err.value.code == worker.EXIT_INTERRUPTED
