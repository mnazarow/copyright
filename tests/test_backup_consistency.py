"""Проверка архива до ротации, параллельных изменений и данных из прежних версий."""
import hashlib
import io
import json
import tarfile
import threading
from pathlib import Path

import pytest
import test_storage_regressions as fixtures
from conftest import make_pdf
from test_storage_regressions import job

from app import backup, core, crypt, reports
from app.pipeline import run

storage = fixtures.storage


@pytest.mark.parametrize("defect", ["report", "state", "hash", "settings", "encrypted", "footer_missing", "footer_bad"])
def test_bad_archive_preserves_last_valid_copy(storage, monkeypatch, defect):
    jid = job()
    st = dict(core.load_settings(), backup_keep=1, backup_password="test" if defect == "encrypted" else "")
    old = backup.run(st)
    assert backup.verify(old, st)["ok"]
    previous = {f.name: f.read_bytes() for f in storage.iterdir()}
    if defect == "report":
        core.update_job(jid, report_revision=-1)
        (Path(core.job_dir(jid)) / "exports" / "report.docx").unlink()
    elif defect == "state":
        core.save_state(jid, {"findings": [], "verify": {"files": ["missing"]}})
    elif defect == "hash":
        (Path(core.job_dir(jid)) / "source.pdf").write_bytes(b"unrelated")
    elif defect == "settings":
        Path(core.SETTINGS_FILE).write_text('{"_version":"invalid"}')
    elif defect.startswith("footer"):
        snapshot = backup._snapshot

        def corrupt_footer(dbcopy, plain, *args, **kwargs):
            snapshot(dbcopy, plain, *args, **kwargs)
            archive = Path(plain)
            blob = archive.read_bytes()
            archive.write_bytes(blob[:-8] + (b"" if defect == "footer_missing" else b"12345678"))

        monkeypatch.setattr(backup, "_snapshot", corrupt_footer)
    else:
        encrypt = crypt.encrypt_file

        def corrupt(plain, dest, pw):
            encrypt(plain, dest, pw)
            with open(dest, "ab") as fh:
                fh.write(b"trailing data")

        monkeypatch.setattr(crypt, "encrypt_file", corrupt)
    with pytest.raises(ValueError, match="не прошла проверку"):
        backup.run(st)
    assert {f.name: f.read_bytes() for f in storage.iterdir()} == previous
    assert backup.status()["error"] and backup.status()["file"] == old
    assert backup.verify(old, st)["ok"]
    assert not list(Path(core.DATA).glob(".restore-*"))


def _review(storage):
    st = dict(core.load_settings(), mode="rules", ai_provider="none", lt_enabled=False, hunspell_enabled=False,
              report_formats=["docx", "json"], backup_keep=1)
    core.save_settings(st)
    source = Path(make_pdf(str(storage.parent / "input.pdf"), pages=1, lines=["Ширина 200мм"])).read_bytes()
    checksum = hashlib.sha256(source).hexdigest()
    jid = core.create_job("", "test", "test.pdf", len(source), {}, source_name="source.pdf", source_sha256=checksum)
    folder = Path(core.job_dir(jid))
    folder.mkdir()
    (folder / "source.pdf").write_bytes(source)
    state = run.process(str(folder), "test", dict(st, _source_name="source.pdf", _source_sha256=checksum),
                        lambda *_: None, lambda *_: None, job_id=jid)
    assert len(state["findings"]) == 1 and state["verify"]["ok"]
    core.update_job(jid, status="done", findings=1, verify_ok=1, pages=1)
    return jid, folder, state


def test_safety_can_restore_and_rebuild_missing_report(storage):
    jid, folder, state = _review(storage)
    original = backup.run()
    report = folder / state["verify"]["files"]["docx"]
    report.unlink()
    state["findings"][0]["status"] = "rejected"
    reports.mark_dirty(core.get_job(jid))
    core.save_state(jid, state)
    raw = (folder / "state.json").read_bytes()
    with pytest.raises(ValueError, match="файлы отчета"):
        backup.run()
    result = backup.restore(original, live=False)
    assert report.is_file() and core.load_state(jid)["findings"][0]["status"] != "rejected"
    safety = storage / result["safety"]
    assert backup.verify(str(safety))["ok"] and backup.verify(original)["ok"]
    with tarfile.open(safety) as tar:
        assert tar.extractfile(f"data/.safety-original/{jid}.json").read() == raw
    backup.restore(str(safety), live=False, safety_copy=False)
    assert not report.exists() and reports.dirty(core.get_job(jid))
    with core.state_lock(jid):
        restored = reports.current(core.get_job(jid))
    assert not reports.dirty(core.get_job(jid))
    assert report.is_file() and restored["verify"]["ok"]
    assert restored["findings"][0]["status"] == "rejected"
    assert json.loads((folder / restored["verify"]["files"]["json"]).read_text())["findings"] == []


@pytest.mark.parametrize("loss", ["approved", "signed", "state.json", "source.pdf", "dump.json"])
def test_safety_refuses_irreplaceable_loss_without_changing_live_data(storage, loss):
    jid, folder, state = _review(storage)
    old = backup.run()
    (folder / state["verify"]["files"]["docx"]).unlink()
    if loss in ("approved", "signed"):
        core.update_job(jid, wf_state=loss)
    else:
        (folder / loss).unlink()
    before = core.get_job(jid)
    files = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        backup.restore(old, live=False)
    assert core.get_job(jid) == before
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == files
    assert backup.verify(old)["ok"]
    assert len(list(storage.iterdir())) == 2


@pytest.mark.parametrize("field", ["generation", "revision", "report_revision"])
def test_snapshot_repeats_when_version_changes(storage, monkeypatch, field):
    jid = job()
    if field == "report_revision":
        core.update_job(jid, revision=1)
    original = backup._add_tree
    attempts = []

    def change(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            with core.state_lock(jid):
                state = core.load_state(jid)
                state["findings"] = [{"id": 1, "status": "rejected"}]
                core.update_job(jid, **{field: 1})
                core.save_state(jid, state)
        return original(*args, **kwargs)

    monkeypatch.setattr(backup, "_add_tree", change)
    path = backup.run()
    assert len(attempts) == 2
    backup.restore(path, live=False, safety_copy=False)
    assert core.get_job(jid)[field] == 1
    assert core.load_state(jid)["findings"][0]["status"] == "rejected"


def test_snapshot_waits_for_edit_already_in_progress(storage, monkeypatch):
    jid = job()
    marked, copied = threading.Event(), threading.Event()
    original = backup._db_copy

    def edit():
        with core.state_lock(jid):
            reports.mark_dirty(core.get_job(jid))
            marked.set()
            assert copied.wait(10)
            state = core.load_state(jid)
            state["findings"] = [{"id": 1, "status": "accepted"}]
            core.save_state(jid, state)

    def signal(*args):
        original(*args)
        copied.set()

    monkeypatch.setattr(backup, "_db_copy", signal)
    thread = threading.Thread(target=edit)
    thread.start()
    try:
        assert marked.wait(10)
        path = backup.run()
    finally:
        copied.set()
        thread.join(10)
    backup.restore(path, live=False, safety_copy=False)
    assert reports.dirty(core.get_job(jid))
    assert core.load_state(jid)["findings"][0]["status"] == "accepted"


def test_continuous_edits_leave_previous_archive_intact(storage, monkeypatch):
    jid = job()
    old = backup.run()
    original = backup._add_tree

    def change(*args, **kwargs):
        reports.mark_dirty(core.get_job(jid))
        return original(*args, **kwargs)

    monkeypatch.setattr(backup, "_add_tree", change)
    with pytest.raises(RuntimeError, match="Задания меняются"):
        backup.run(dict(core.load_settings(), backup_keep=1))
    assert backup.verify(old)["ok"]
    assert len(list(storage.iterdir())) == 2


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("data", [None, b"%P", b"%PDF-ready"])
def test_interrupted_upload_does_not_block_future_backups(storage, interrupted, data):
    full = b"%PDF-ready"
    jid = core.create_job("", "test", "test.pdf", len(full), {}, source_name="source.pdf",
                          source_sha256=hashlib.sha256(full).hexdigest())
    path = Path(core.job_dir(jid)) / "source.pdf"
    if data is not None:
        path.parent.mkdir()
        path.write_bytes(data)
    if interrupted:
        core.init_db()
        assert core.get_job(jid)["status"] == "failed"
    for _ in range(2):
        archive = backup.run()
        assert backup.verify(archive)["ok"]
        backup.restore(archive, live=False, safety_copy=False)
        assert core.get_job(jid)["status"] == "failed"
        if data == full:
            assert path.read_bytes() == full
        else:
            assert not path.exists()


def test_missing_source_of_other_failed_job_is_an_error(storage):
    jid = job()
    core.update_job(jid, status="failed", error="Ошибка обработки")
    (Path(core.job_dir(jid)) / "source.pdf").unlink()
    with pytest.raises(ValueError, match="нет исходного документа"):
        backup.run()


@pytest.mark.parametrize("kind", ["old", "both", "link"])
def test_cli_archive_prompt(storage, kind):
    prompt = Path(core.CUSTOM_PROMPT)
    if kind == "both":
        prompt.write_text("current format")
    auto = backup.run()
    old = str(storage / "old.tgz")
    with tarfile.open(auto) as src, tarfile.open(old, "w:gz") as dst:
        for member in src:
            reader = src.extractfile(member) if member.isfile() else None
            member.name = member.name.replace("data", "var/lib/korrektor", 1)
            dst.addfile(member, reader)
        ti = tarfile.TarInfo("opt/korrektor/app/prompts/custom_prompt.md")
        if kind == "link":
            ti.type, ti.linkname = tarfile.SYMTYPE, "var/lib/korrektor/settings.json"
            dst.addfile(ti)
        else:
            data = b"legacy format"
            ti.size = len(data)
            dst.addfile(ti, io.BytesIO(data))
    prompt.write_text("before restore")
    if kind == "link":
        with pytest.raises(ValueError, match="недопустимые пути"):
            backup.restore(old, live=False, safety_copy=False)
        assert prompt.read_text() == "before restore"
    else:
        backup.restore(old, live=False, safety_copy=False)
        assert prompt.read_text() == ("legacy format" if kind == "old" else "current format")
