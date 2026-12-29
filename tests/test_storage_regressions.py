"""Восстановление, хранение и очередь на отдельной временной БД."""
import hashlib
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from docx import Document

from app import backup, core, crypt


@pytest.fixture
def storage(tmp_path, monkeypatch):
    data = tmp_path / "data"
    dest = tmp_path / "copies"
    (data / "jobs").mkdir(parents=True)
    (data / "batches").mkdir()
    # Очередь общих сквозных тестов не должна брать временные задания этой проверки.
    with core._lock, monkeypatch.context() as m:
        m.delenv("KORREKTOR_BACKUP_PASSWORD", raising=False)
        for name, path in (("DATA", data), ("DB_FILE", data / "korrektor.db"), ("JOBS", data / "jobs"),
                           ("BATCHES", data / "batches"), ("SETTINGS_FILE", data / "settings.json"),
                           ("CUSTOM_PROMPT", data / "custom_prompt.md")):
            m.setattr(core, name, str(path))
        m.setattr(backup, "STATUS", str(data / ".backup_status.json"))
        m.setattr(backup, "ENV_FILE", str(tmp_path / "no-env"))
        m.setattr(core, "_service_lock", None)
        m.setattr(core, "_wal", {"on": None})
        m.setattr(core, "_settings_cache", {"key": None, "value": None})
        m.setattr(core, "_state_locks", {})
        m.setattr(core, "BUSY", {})
        m.setattr(core, "CANCEL", set())
        try:
            core.init_db()
            core.save_settings({"backup_dir": str(dest), "retention_days": 30})
            yield dest
        finally:
            if core._service_lock:
                os.close(core._service_lock[2])


def job(batch=""):
    body = b"%PDF-sample"
    jid = core.create_job(batch, "test", "test.pdf", len(body), {}, source_name="source.pdf",
                          source_sha256=hashlib.sha256(body).hexdigest())
    d = Path(core.job_dir(jid))
    (d / "exports").mkdir(parents=True)
    (d / "source.pdf").write_bytes(body)
    Document().save(d / "exports" / "report.docx")
    core.save_state(jid, {"findings": [], "verify": {"files": {"docx": "exports/report.docx"}}})
    core.update_job(jid, status="done", pages=1, verify_ok=1, verify_score="25/25", finished="2020-01-01")
    return jid


def test_backups_cannot_replace_their_own_directory(storage):
    for target in (core.DATA, Path(core.DATA).parent, Path(core.JOBS) / "copies"):
        with pytest.raises(ValueError):
            backup.run({"backup_dir": str(target)})
    # Отдельная подпапка data допустима, она не архивирует саму себя.
    nested = {"backup_dir": str(Path(core.DATA) / "copies")}
    backup.run(nested)
    with tarfile.open(backup.run(nested)) as t:
        assert not any("/copies/" in p for p in t.getnames())


def test_upload_after_snapshot_not_restored(storage, monkeypatch):
    first = job()
    add_tree = backup._add_tree

    def upload(*args, **kwargs):
        job()
        return add_tree(*args, **kwargs)

    monkeypatch.setattr(backup, "_add_tree", upload)
    path = backup.run()
    chk = backup.verify(path)
    assert chk["ok"] and chk["db_jobs"] == chk["jobs"] == 1
    backup.restore(path, live=False, safety_copy=False)
    assert core.load_state(first)["findings"] == []
    new = core.create_job("", "new", "new.docx", 8, {})
    assert not Path(core.job_dir(new)).exists()


@pytest.mark.parametrize("defect", ["source.pdf", "state.json", "exports/report.docx", "corrupt_docx",
                                   "extra", "hash", "version"])
def test_incomplete_backup_cannot_replace_data(storage, defect):
    jid = job()
    path = backup.run()
    bad = str(storage / "bad.tgz")
    with tarfile.open(path) as src, tarfile.open(bad, "w:gz") as dst:
        for m in src:
            if m.name == f"data/jobs/{jid}/{defect}":
                continue
            if defect == "corrupt_docx" and m.name.endswith("/exports/report.docx"):
                m.size = 2
                dst.addfile(m, io.BytesIO(b"PK"))
            elif (defect == "hash" and m.name.endswith("/source.pdf")) or (
                    defect == "version" and m.name.endswith("/settings.json")):
                content = b'{"_version":"invalid"}' if defect == "version" else b"%PDF-edited"
                m.size = len(content)
                dst.addfile(m, io.BytesIO(content))
            else:
                dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        if defect == "extra":
            dst.addfile(tarfile.TarInfo("data/jobs/888/source.pdf"), io.BytesIO())
    added = job()
    assert not backup.verify(bad)["ok"]
    with pytest.raises(ValueError):
        backup.restore(bad, live=False, safety_copy=False)
    assert core.get_job(added) and core.load_state(added)


def test_late_failure_rolls_back_db_and_files(storage, monkeypatch):
    job()
    path = backup.run()
    added = job()
    core.save_settings({"retention_days": 77})

    def fail():
        raise OSError("сбой инициализации после замены БД")

    monkeypatch.setattr(core, "init_db", fail)
    with pytest.raises(OSError, match="сбой инициализации"):
        backup.restore(path, live=False, safety_copy=False)
    assert core.get_job(added) and core.load_state(added)
    assert core.load_settings()["retention_days"] == 77


def test_encryption_does_not_stage_plain_data_on_destination(storage, monkeypatch):
    job()
    add_tree = backup._add_tree

    def inspect(*args, **kw):
        assert not list(storage.iterdir())
        return add_tree(*args, **kw)

    def interrupted(plain, output, password):
        assert Path(plain).parent.parent == Path(core.DATA)
        assert Path(output).parent == storage
        raise RuntimeError("прервано")

    monkeypatch.setattr(backup, "_add_tree", inspect)
    monkeypatch.setattr(crypt, "encrypt_file", interrupted)
    with pytest.raises(RuntimeError, match="прервано"):
        backup.run({"backup_dir": str(storage), "backup_password": "test"})
    assert not list(storage.iterdir())
    assert not list(Path(core.DATA).glob(".restore-backup-*"))


def test_stale_cleanup_and_attempt(storage):
    jid = job()
    expired = core.expired_jobs(core.load_settings())[0]
    assert core.restart_job(jid)
    assert not core.delete_expired(expired)
    core.update_job(jid, status="running")
    assert not core.update_job(jid, expected_attempt=expired["attempt_id"], status="failed")
    assert core.get_job(jid)["status"] == "running"
    core.update_job(jid, status="done", finished=expired["finished"])
    assert not core.delete_expired(expired)
    assert core.delete_expired(core.get_job(jid))
    assert not core.get_job(jid)


def test_old_supervisor_does_not_stop_or_fail_next_run(storage, monkeypatch):
    jid = job()
    core.update_job(jid, status="running", attempt_id=1)
    core.BUSY[jid] = 1

    class PreviousWorker:
        returncode = 0

        def wait(self, *a, **kw):
            if core.BUSY[jid] == 1:
                core.update_job(jid, status="done")
                assert core.restart_job(jid)
                core.update_job(jid, status="running", attempt_id=3)
                core.BUSY[jid] = 3
                assert core.cancel_job(jid) == "stopping"
            return self.returncode

    monkeypatch.setattr(core, "_spawn", lambda args: PreviousWorker())
    monkeypatch.setattr(core, "_kill_group", lambda proc: None)
    core._supervise(jid)
    assert core.get_job(jid)["status"] == "running"
    assert jid in core.CANCEL


def test_resume_interrupted_removal_and_reset(storage):
    a, b = job("group"), job("group")
    summary = Path(core.BATCHES) / "group.json"
    summary.write_text("{}")
    assert core.claim_idle(a, "deleting") and core.claim_idle(b, "restarting")
    core.init_db()
    assert core.get_job(a) is None and not summary.exists()
    assert not (Path(core.job_dir(b)) / "exports").exists()
    assert (Path(core.job_dir(b)) / "source.pdf").is_file()
    assert core.cancel_job(b) == "stopped"
    row = core.get_job(b)
    assert row["generation"] == 1 and row["status"] == "failed"
    assert not any(row[k] for k in ("verify_ok", "verify_score", "pages", "finished", "started", "findings"))


def test_repeat_legacy_docx_keeps_only_original(storage):
    jid = job()
    core.update_job(jid, filename="letter.docx", source_name="", source_sha256="")
    original = Path(core.job_dir(jid)) / "source.docx"
    original.write_bytes(b"Word")
    assert core.restart_job(jid)
    assert original.read_bytes() == b"Word"
    assert not original.with_suffix(".pdf").exists()


def test_second_service_cannot_requeue_live_work(storage):
    jid = job()
    core.update_job(jid, status="running")
    env = dict(os.environ, KORREKTOR_DATA=core.DATA)
    p = subprocess.run([sys.executable, "-B", "-c", "from app import core; core.init_db()"],
                       check=False, env=env, cwd=core.ROOT, capture_output=True, text=True, timeout=10)
    assert p.returncode != 0 and "уже занята" in p.stderr
    assert core.get_job(jid)["status"] == "running"


def test_relative_data_directory_passes_to_child(storage, tmp_path):
    env = dict(os.environ, KORREKTOR_DATA="./relative", PYTHONPATH=core.ROOT)
    (tmp_path / "other").mkdir()
    p = subprocess.run([sys.executable, "-B", "-c",
                        ("import os, pymupdf; from app import core; assert os.path.isabs(core.job_dir(1)); "
                        "core.init_db(); core.save_settings({'mode':'rules','hunspell_enabled':False}); "
                        "j=core.create_job('', 'a', 'a.pdf', 1, {}); os.mkdir(core.job_dir(j)); "
                        "doc=pymupdf.open(); doc.new_page().insert_text((50,50),'One two three.'); "
                        "doc.save(os.path.join(core.job_dir(j),'source.pdf')); doc.close(); "
                        "core.ROOT=os.path.abspath('other'); core._spawn(['job',j]).wait(20); "
                        "assert core.get_job(j)['status']=='done', core.get_job(j)['error']")],
                       check=False, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
