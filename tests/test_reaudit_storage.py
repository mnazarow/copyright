"""Отказы и конкурентные изменения на границах снимка и восстановления."""
import os
import tarfile
from pathlib import Path

import pytest
import test_storage_regressions as fixtures

from app import backup, core

storage = fixtures.storage


def test_rotation_cannot_remove_safety_copy_during_restore(storage, monkeypatch):
    core.update_settings(lambda st: st.update(backup_keep=1))
    original = backup.run()
    jid = fixtures.job()
    migrate = backup._migrate_stage

    def concurrent_backup(*args):
        with pytest.raises(RuntimeError, match="уже выполняется"):
            backup.run()
        migrate(*args)

    with monkeypatch.context() as m:
        m.setattr(backup, "_migrate_stage", concurrent_backup)
        safety = storage / backup.restore(original, live=False)["safety"]
    assert backup.verify(original)["ok"] and backup.verify(safety)["ok"]
    assert not core.get_job(jid)
    backup.restore(safety, live=False, safety_copy=False)
    assert core.load_state(jid)
    assert backup.verify(backup.run())["ok"]


@pytest.mark.parametrize("step", ["scandir", "stat"])
def test_inaccessible_batch_must_not_displace_complete_backup(storage, monkeypatch, step):
    folder = Path(core.BATCHES) / "latest"
    folder.mkdir()
    (folder / "result.txt").write_text("batch data")
    st = dict(core.load_settings(), backup_keep=1)
    original = backup.run(st)
    target, attr = (os, "scandir") if step == "scandir" else (tarfile.TarFile, "gettarinfo")
    real = getattr(target, attr)

    def deny_read(*args, **kw):
        if args[-1] == str(folder):
            raise PermissionError(13, "cannot read batch", str(folder))
        return real(*args, **kw)

    with monkeypatch.context() as m:
        m.setattr(target, attr, deny_read)
        with pytest.raises(PermissionError, match="cannot read batch"):
            backup.run(st)
    assert [item["name"] for item in backup.listing()] == [Path(original).name]
    with tarfile.open(original) as tar:
        assert tar.extractfile("data/batches/latest/result.txt").read() == b"batch data"


@pytest.mark.parametrize("existing", [False, True])
def test_restore_aborted_after_database_commit(storage, monkeypatch, existing):
    fixtures.job()
    archive = backup.run()
    later = fixtures.job()
    copy = backup._db_copy
    initial = storage.parent / "first.db"

    def interrupted(src, dst):
        copy(src, dst)
        if dst == core.DB_FILE and Path(src).parent.name != "_old":
            raise OSError("interrupted after commit")

    with monkeypatch.context() as m:
        if not existing:
            m.setattr(core, "DB_FILE", str(initial))
        m.setattr(backup, "_db_copy", interrupted)
        with pytest.raises(OSError, match="after commit"):
            backup.restore(archive, live=False, safety_copy=False)
        if existing:
            assert core.get_job(later)
        else:
            assert not initial.exists()
    assert core.load_state(later) and not list(Path(core.DATA).glob(".restore-*"))


def test_old_settings_migration_cannot_overwrite_newer_save(storage, monkeypatch):
    Path(core.SETTINGS_FILE).write_text('{"_version":12,"max_pages":15}')
    migrate = core._migrate

    def concurrent_edit(st):
        core.save_settings({"max_pages": 90})
        return migrate(st)

    monkeypatch.setattr(core, "_migrate", concurrent_edit)
    core.load_settings()
    assert core.load_settings()["max_pages"] == 90


@pytest.mark.parametrize("after_move", [False, True])
def test_interrupted_move_preserves_previous_jobs(storage, monkeypatch, after_move):
    snapshot = backup.run()
    jid = fixtures.job()
    move = os.replace

    def stop(src, dst):
        if src == core.JOBS:
            if after_move:
                move(src, dst)
            raise KeyboardInterrupt
        move(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", stop)
        with pytest.raises(KeyboardInterrupt):
            backup.restore(snapshot, live=False, safety_copy=False)
    assert core.get_job(jid) and core.load_state(jid)
    assert not list(Path(core.DATA).glob(".restore-*"))


def test_missing_copy_source_cannot_empty_an_existing_database(storage):
    import sqlite3

    source = storage.parent / "missing ?#.db"
    jid = fixtures.job()
    with pytest.raises(sqlite3.OperationalError):
        backup._db_copy(source, core.DB_FILE)
    assert not source.exists() and core.get_job(jid)


def test_cli_backup_obeys_lock_of_running_service(storage, monkeypatch):
    import subprocess
    import sys

    add = backup._add_tree

    def concurrent_backup(*args):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "app.backup", "backup"],
            cwd=core.ROOT, env=dict(os.environ, KORREKTOR_DATA=core.DATA),
            capture_output=True, text=True, timeout=20, check=False)
        assert result.returncode and "уже выполняется" in result.stderr
        return add(*args)

    monkeypatch.setattr(backup, "_add_tree", concurrent_backup)
    path = backup.run()
    assert backup.verify(path)["ok"] and len(backup.listing()) == 1
    with tarfile.open(path) as tar:
        assert "data/.backup.lock" not in tar.getnames()
