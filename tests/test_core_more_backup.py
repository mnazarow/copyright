"""Поврежденные и конкурирующие архивы, реальные файлы, сбои импорта и отката."""
import io
import os
import runpy
import sqlite3
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_storage_regressions as fixtures
from test_backup_consistency import _review
from test_storage_regressions import job

from app import analytics, backup, core, crypt

storage = fixtures.storage


@pytest.mark.parametrize("encrypted", [False, True])
def test_backup_environment_redaction(storage, encrypted):
    text = ("KORREKTOR_PORT=9000\nKORREKTOR_SECRET=private-key\nexport KORREKTOR_ADMIN_PASSWORD=private-password\n"
            "KORREKTOR_BACKUP_PASSWORD=private-backup\n")
    Path(backup.ENV_FILE).write_text(text)
    st = dict(core.load_settings(), backup_password="test" if encrypted else "")
    path = backup.run(st)
    with backup._Plain(path, st) as plain, tarfile.open(plain) as tar:
        item = tar.getmember("etc/korrektor.env")
        assert item.mode == 0o600
        archived = tar.extractfile(item).read().decode()
    assert "KORREKTOR_PORT=9000" in archived
    if encrypted:
        assert archived == text
    else:
        assert "private" not in archived


def test_decrypt_failure_removes_temporary_and_releases_lock(storage, monkeypatch):
    src = storage.parent / "truncated.tgz.enc"
    src.write_bytes(crypt.MAGIC)
    with pytest.raises(ValueError, match="не расшифрована"):
        backup.restore(src, live=False)
    assert not list(Path(core.DATA).glob(".restore-decrypt-*"))
    assert not backup._restoring.locked()
    # Диск заполнен еще до открытия файла.
    monkeypatch.setattr(backup, "tempfile", SimpleNamespace(mkstemp=Mock(side_effect=OSError("full"))))
    assert "full" in backup.verify(src)["errors"][0]


def test_parallel_backup_and_restore_denied(storage):
    with backup._running, pytest.raises(RuntimeError, match="уже выполняется"):
        backup.run()
    with backup._restoring, pytest.raises(RuntimeError, match="уже выполняется"):
        backup.restore(storage / "copy")
    assert not backup.path_of("../copy.tgz")


def test_rotating_backup_with_missing_checksum(storage):
    st = dict(core.load_settings(), backup_keep=1)
    previous = backup.run(st)
    Path(previous + ".sha256").unlink()
    newer = backup.run(st)
    assert not Path(previous).exists() and backup.verify(newer)["ok"]


def test_wrong_encryption_flag_and_cleanup_failure_keep_last_copy(storage, monkeypatch):
    original = backup.run()

    def remove(path):
        if str(path).endswith(".part"):
            raise PermissionError("cannot remove temporary")
        os.remove(path)

    proxy = SimpleNamespace(**dict(vars(os), remove=remove))
    monkeypatch.setattr(backup, "os", proxy)
    monkeypatch.setattr(backup, "verify", Mock(return_value={"ok": True, "encrypted": True}))
    with pytest.raises(ValueError, match="шифрования"):
        backup.run()
    assert not backup._running.locked() and backup.listing()[0]["name"] == Path(original).name


def test_scan_omits_disappearing_files_and_special_entries(storage, monkeypatch):
    root = Path(core.DATA)
    (root / "old").mkdir()
    (root / "old" / "nested").mkdir()
    for name in ("gone", "excluded", "socket", "large"):
        (root / name).write_bytes(b"content")
    (root / "symbolic").symlink_to(root / "large")
    seen = []
    real = tarfile.TarFile.gettarinfo

    def info(tar, name=None, arcname=None, fileobj=None):
        seen.append(arcname)
        if arcname == "data/old":
            raise PermissionError
        if arcname == "data/gone":
            raise FileNotFoundError
        if arcname == "data/socket":
            return None
        if arcname == "data/excluded" and fileobj:
            return None
        return real(tar, name, arcname, fileobj)

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", info)
    monkeypatch.setattr(backup, "SNAPSHOT_MAX", 3)
    archive = backup.run()
    with tarfile.open(archive) as tar:
        assert tar.extractfile("data/large").read() == b"content"
        assert all("data/" + item not in tar.getnames() for item in ("gone", "socket", "symbolic", "excluded", "old"))
    assert "data/old/nested" not in seen and seen.count("data/excluded") == 2


def test_hardlink_to_skipped_filename_is_archived_with_contents(storage):
    root = Path(core.DATA)
    hidden = root / "a.tmp"
    hidden.write_bytes(b"shared contents")
    (root / "b").hardlink_to(hidden)
    (root / "c").hardlink_to(hidden)
    archive = backup.run()
    assert backup.verify(archive)["ok"]
    with tarfile.open(archive) as tar:
        assert "data/a.tmp" not in tar.getnames() and tar.getmember("data/b").isfile()
        assert tar.getmember("data/c").islnk() and tar.extractfile("data/c").read() == hidden.read_bytes()


@pytest.mark.parametrize("status", ['{"checks":null}', '[]', 'null'])
def test_invalid_status_and_vanished_archive(storage, monkeypatch, status):
    Path(backup.STATUS).write_text(status)
    storage.mkdir()
    (storage / "korrektor-missing.tgz").symlink_to("missing.tgz")
    assert backup.status() == {} and not backup.listing()
    monkeypatch.setattr(backup, "_save_status", Mock(side_effect=OSError("readonly")))
    result = backup.verify(storage / "missing.tgz")
    assert not result["ok"] and "не читается" in result["errors"][0]


@pytest.mark.parametrize("settings", ["[]", '{"_version":99999}', '{"_version":-1}'])
def test_bad_settings_rejected_before_publish(storage, settings):
    st = core.load_settings()
    Path(core.SETTINGS_FILE).write_text(settings)
    with pytest.raises(ValueError, match="файл настроек"):
        backup.run(st)
    assert not list(storage.iterdir())


@pytest.mark.parametrize("case,reason", [
    ("missing_db", "нет базы"), ("directory", "не файл"), ("duplicate", "повторяющиеся"),
    ("empty_db", "таблицы заданий"), ("link", "без исходного файла"),
])
def test_bad_tar_metadata(storage, case, reason):
    path = storage.parent / "copy.tgz"
    with tarfile.open(path, "w:gz") as tar:
        item = tarfile.TarInfo("data/other" if case == "missing_db" else "data/korrektor.db")
        if case == "directory":
            item.type = tarfile.DIRTYPE
        tar.addfile(item)
        if case == "duplicate":
            tar.addfile(item)
        if case == "link":
            link = tarfile.TarInfo("data/other")
            link.type, link.linkname = tarfile.LNKTYPE, "data/gone"
            tar.addfile(link)
    result = backup.verify(path)
    assert not result["ok"] and reason in result["errors"][0]


def test_detect_database_integrity_error_without_crash(storage, monkeypatch):
    path = backup.run()
    connect = sqlite3.connect

    class Checked(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA integrity_check":
                return super().execute("SELECT 'incorrect page count'")
            return super().execute(sql, *args)

    monkeypatch.setattr(backup, "sqlite3", SimpleNamespace(connect=lambda db: connect(db, factory=Checked),
                                                         Error=sqlite3.Error))
    assert backup.verify(path)["errors"] == ["база повреждена: incorrect page count"]


@pytest.mark.parametrize("case", ["no_docx", "no_digest", "dirty", "legacy"])
def test_signed_report_invariants(storage, case):
    jid, _, state = _review(storage)
    if case == "no_docx":
        del state["verify"]["files"]["docx"]
        state.get("output_sha256", {}).pop("docx", None)
        core.save_state(jid, state)
        reason = "нет отчета DOCX"
    elif case == "no_digest":
        core.update_job(jid, wf_state="signed")
        reason = "отсутствует контрольная сумма"
    elif case == "dirty":
        core.update_job(jid, wf_state="approved", wf_digest="obsolete", revision=2)
        reason = "не совпадают версии"
    else:
        core.update_job(jid, wf_state="signed", source_sha256="")
        assert backup.verify(backup.run())["ok"]
        return
    with pytest.raises(ValueError, match=reason):
        backup.run()


def test_wait_for_upload_times_out_and_unpauses_service(storage, monkeypatch):
    archive = backup.run()
    uid = core.create_job("", "name", "source.pdf", 50, {})
    clock = [1]

    def pause(seconds):
        clock[0] += seconds

    monkeypatch.setattr(backup, "time", SimpleNamespace(time=lambda: clock[0], sleep=pause))
    monkeypatch.setattr(core, "kick", Mock())
    with pytest.raises(RuntimeError, match="загрузка документа"):
        backup.restore(archive, wait=2)
    assert clock == [3] and core.get_job(uid)["status"] == "uploading"
    assert not core.PAUSED.is_set() and not core.RESTORING.is_set()


def test_trial_migration_failure_does_not_replace_data(storage, monkeypatch):
    archive = backup.run()
    uid = job()
    result = SimpleNamespace(returncode=1, stderr="bad migration")
    monkeypatch.setattr(backup, "subprocess", SimpleNamespace(run=Mock(return_value=result), DEVNULL=-3))
    with pytest.raises(ValueError, match="подготовить базу"):
        backup.restore(archive, live=False, safety_copy=False)
    assert core.get_job(uid)["status"] == "done"


def test_restore_first_database_without_settings(storage, monkeypatch):
    uid = job()
    config = core.load_settings()
    Path(core.SETTINGS_FILE).unlink()
    archive = backup.run(config)
    # storage уже подменяет DB_FILE. Вложенную подмену снимаем до завершения фикстуры.
    with monkeypatch.context() as patch:
        patch.setattr(core, "DB_FILE", str(storage.parent / "new.db"))
        patch.setattr(analytics, "decisions_changed", Mock(side_effect=RuntimeError("refresh failed")))
        result = backup.restore(archive, live=False, safety_copy=False)
        assert result["jobs"] == 1 and core.get_job(uid)["restore_base"] == 1 << 32
        assert Path(core.SETTINGS_FILE).is_file()


def test_restore_generation_overflow_refuses_old_tabs(storage):
    path = backup.run()
    with core.db() as c:
        c.execute("INSERT INTO app_meta VALUES('restore_epoch', ?)", ((1 << 21) - 1,))
    uid = job()
    with pytest.raises(ValueError, match="диапазон версий"):
        backup.restore(path, live=False, safety_copy=False)
    assert core.get_job(uid)["status"] == "done"


@pytest.mark.parametrize("error", ["file", "database"])
def test_failed_rollback_preserves_old_data(storage, monkeypatch, error, caplog):
    job()
    archive = backup.run()
    later = job()
    monkeypatch.setattr(core, "load_state", lambda _: None)  # проверка после установки базы
    replace = os.replace
    db_copy = backup._db_copy

    def move(src, dst):
        if error == "file" and Path(src).parts[-2:] == ("_old", "jobs"):
            raise PermissionError("rollback folders")
        replace(src, dst)

    def copy(src, dst):
        if error == "database" and Path(src).parent.name == "_old":
            raise PermissionError("rollback database")
        db_copy(src, dst)

    monkeypatch.setattr(backup, "_db_copy", copy)
    monkeypatch.setattr(os, "replace", move)
    with pytest.raises(ValueError if error == "file" else PermissionError):
        backup.restore(archive, live=False, safety_copy=False)
    old, = Path(core.DATA).glob(".restore-*/_old")
    assert "Откат не завершен" in caplog.text
    if error == "file":
        assert (old / "jobs" / str(later) / "state.json").exists()
    else:
        with closing(sqlite3.connect(old / "korrektor.db")) as c:
            assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2


def test_upload_aborted_or_oversized(storage, monkeypatch):
    monkeypatch.setattr(backup, "MAX_UPLOAD", 3)
    with pytest.raises(ValueError, match="архив больше"):
        backup.save_upload(io.BytesIO(b"1234"))
    assert not list(storage.iterdir())

    def lose_part(path, _):
        Path(path).unlink()
        raise OSError("disconnected")

    monkeypatch.setattr(os, "replace", lose_part)
    with pytest.raises(OSError, match="disconnected"):
        backup.save_upload(io.BytesIO(b"123"))
    assert not list(storage.iterdir())


def test_colliding_upload_does_not_truncate_existing_partial(storage, monkeypatch):
    storage.mkdir()
    dest = storage / "korrektor-upload-20251010-121314.tgz"
    part = Path(str(dest) + ".part")
    part.write_bytes(b"other transfer")
    monkeypatch.setattr(backup, "_unique", lambda *a: (dest.name, str(dest)))
    with pytest.raises(FileExistsError):
        backup.save_upload(io.BytesIO(b"new transfer"))
    assert part.read_bytes() == b"other transfer"


def test_upload_finishes_before_partial_file_is_reserved(storage, monkeypatch):
    dest = storage / "korrektor-upload-20251010-121314.tgz"

    def collision(*args):
        dest.write_bytes(b"other upload")
        return dest.name, str(dest)

    monkeypatch.setattr(backup, "_unique", collision)
    with pytest.raises(FileExistsError):
        backup.save_upload(io.BytesIO(b"new transfer"))
    assert dest.read_bytes() == b"other upload"
    assert not Path(str(dest) + ".part").exists()


def test_backup_cli(storage, monkeypatch, capsys):
    def cli(*argv):
        monkeypatch.setattr(sys, "argv", ["backup", *map(str, argv)])
        backup._cli()

    monkeypatch.delitem(sys.modules, "app.backup")
    monkeypatch.setattr(sys, "argv", ["backup"])
    with pytest.raises(SystemExit) as usage:
        runpy.run_module("app.backup", run_name="__main__")
    assert usage.value.code == 2 and "использование" in capsys.readouterr().out
    cli("backup")
    copy = storage / backup.listing()[0]["name"]
    assert copy.exists()
    with pytest.raises(SystemExit) as check:
        cli("verify", copy)
    assert check.value.code == 0 and "ok: True" in capsys.readouterr().out
    cli("restore", copy, "--no-safety")
    assert "Восстановлено" in capsys.readouterr().out
    enc, plain = storage.parent / "test.enc", storage.parent / "plain.tgz"
    crypt.encrypt_file(copy, enc, "test")
    for action in (("restore", enc), ("decrypt", enc, plain)):
        with pytest.raises(SystemExit) as err:
            cli(*action)
        assert err.value.code == 1 and "Ошибка" in capsys.readouterr().out
    monkeypatch.setenv("KORREKTOR_BACKUP_PASSWORD", "test")
    cli("decrypt", enc, plain)
    assert plain.read_bytes() == copy.read_bytes()


def test_backup_loop_tries_only_once_on_failed_disk(storage, monkeypatch, caplog):
    config = {"backup_enabled": True, "backup_hour": 0}
    load = Mock(side_effect=[ValueError("unreadable"), config, config])
    monkeypatch.setattr(core, "load_settings", load)
    monkeypatch.setattr(backup, "run", Mock(side_effect=OSError("full")))
    monkeypatch.setattr(backup, "time", SimpleNamespace(sleep=Mock(side_effect=[None, None, SystemExit])))
    with pytest.raises(SystemExit):
        backup.loop()
    assert "расписание" in caplog.text
    backup.run.assert_called_once_with(config)
