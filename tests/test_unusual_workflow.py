"""Редкие пересечения чтения и записи, неполный набор решений и поврежденные копии."""
import contextlib
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_storage_regressions as fixtures
from fastapi.testclient import TestClient
from test_backup_consistency import _review

from app import analytics, backup, core, main, reports, workflow
from app.pipeline import run

storage = fixtures.storage


@pytest.fixture
def client(storage, monkeypatch):
    core.update_settings(lambda s: s.update(auth_required=False, workflow_enabled=True))
    monkeypatch.setattr(workflow, "_notify", lambda *_: None)
    with contextlib.closing(TestClient(main.app, headers={"Origin": "http://testserver"})) as c:
        yield c


@pytest.mark.parametrize("view", ["job", "analytics"])
def test_page_shows_decision_belonging_to_its_revision(storage, client, monkeypatch, view):
    jid, _, _ = _review(storage)
    writer_lock = core.state_lock(jid)
    reader_started = threading.Event()
    real_lock = core.state_lock

    def observe_lock(key):
        reader_started.set()
        return real_lock(key)

    # Переключаем вкладку точно между записью новой версии в SQLite и заменой JSON.
    with ThreadPoolExecutor(1) as pool:
        with writer_lock:
            job = core.get_job(jid)
            reports.mark_dirty(job)
            monkeypatch.setattr(core, "state_lock", observe_lock)
            url = f"/job/{jid}" if view == "job" else "/api/analytics/findings"
            page = pool.submit(client.get, url)
            page.add_done_callback(lambda _: reader_started.set())
            assert reader_started.wait(10)
            state = core.load_state(jid)
            state["findings"][0]["status"] = "rejected"
            core.save_state(jid, state)
        response = page.result(timeout=10).raise_for_status()
    if view == "job":
        assert f"initJob({jid}, 0, 1)" in response.text
        assert re.search(r'<tr data-id="1"[^>]+data-status="rejected"', response.text)
    else:
        row, = response.json()["rows"]
        assert row["revision"] == 1 and row["status"] == "rejected"


def test_stats_cache_after_edit_with_same_timestamp(storage):
    jid, folder, _ = _review(storage)
    path = folder / "state.json"
    timestamp = path.stat().st_mtime_ns
    assert analytics.job_stats(core.get_job(jid))["findings"][0]["status"] == "new"
    main._edit_finding(jid, 1, {"status": "accepted", "revision": 0})
    os.utime(path, ns=(timestamp, timestamp))
    row, = analytics.explore({})["rows"]
    assert row["revision"] == 1 and row["status"] == "accepted"


def _item(jid, fid=1):
    return {"job": jid, "id": fid, "generation": 0, "revision": 0}


def _bulk(client, rows):
    return client.post("/api/analytics/bulk", json={"items": rows, "status": "accepted", "rebuild": False})


@pytest.mark.parametrize("defect", ["missing", "malformed", "wrong_id", "duplicate_id"])
def test_bulk_checks_all_findings_before_first_write(storage, client, defect):
    first, _, original = _review(storage)
    second, folder, state = _review(storage)
    if defect == "missing":
        (folder / "state.json").unlink()
    elif defect == "malformed":
        state["findings"][0].pop("id")
        core.save_state(second, state)
    elif defect == "duplicate_id":
        state["findings"].append(dict(state["findings"][0]))
        core.save_state(second, state)
    rows = [_item(first), _item(second, 99 if defect == "wrong_id" else 1)]
    response = _bulk(client, rows)
    assert response.status_code == 409
    assert core.load_state(first) == original
    assert core.get_job(first)["revision"] == core.get_job(second)["revision"] == 0


@pytest.mark.parametrize("row", [{"id": 1}, {"job": 1}, None, {"job": 1, "id": 1.2}, {"job": True, "id": 1}])
def test_invalid_row_cannot_be_silently_dropped_or_rounded(storage, client, row):
    jid, _, original = _review(storage)
    assert _bulk(client, [_item(jid), row]).status_code == 400
    assert core.load_state(jid) == original and core.get_job(jid)["revision"] == 0


def test_bulk_limit_and_duplicate_rows(storage, client):
    jid, _, original = _review(storage)
    item = _item(jid)
    assert _bulk(client, [item] * 5001).status_code == 400
    assert core.load_state(jid) == original and core.get_job(jid)["revision"] == 0
    result = _bulk(client, [item] * 5000).raise_for_status().json()
    assert result["changed"] == {str(jid): 1} and core.get_job(jid)["revision"] == 1
    assert _bulk(client, [item]).status_code == 409
    assert core.load_state(jid)["findings"][0]["status"] == "accepted"


@pytest.mark.parametrize("broken", ["missing", "findings", "verify"])
def test_open_and_edit_broken_job_never_overwrite_it(storage, client, broken):
    jid, folder, state = _review(storage)
    path = folder / "state.json"
    if broken == "missing":
        path.unlink()
    else:
        state[broken] = None
        core.save_state(jid, state)
    original = path.read_bytes() if path.exists() else None
    endpoint = f"/api/jobs/{jid}"
    assert client.get(endpoint).status_code == 409
    response = client.get(f"/job/{jid}")
    assert response.status_code == 409 and "Не удалось открыть отчет" in response.text
    assert f'action="/job/{jid}/restart"' in response.text and 'id="findings"' not in response.text
    assert client.post(endpoint + "/findings/1", json={"status": "accepted"}).status_code == 409
    assert client.post(endpoint + "/rebuild", json={"summary": "Итог"}).status_code == 409
    assert core.get_job(jid)["revision"] == 0
    assert (path.read_bytes() if path.exists() else None) == original


@pytest.mark.parametrize("sidecar", [b"", b"\xff\xfe\x80", b"no checksum\n"])
def test_unreadable_checksum_reports_failure_without_touching_live_data(storage, sidecar):
    jid, folder, _ = _review(storage)
    path = backup.run()
    original = (folder / "state.json").read_bytes()
    Path(path + ".sha256").write_bytes(sidecar)
    result = backup.verify(path)
    assert not result["ok"] and result["errors"]
    with pytest.raises(ValueError, match="контрольная сумма"):
        backup.restore(path, live=False)
    assert core.get_job(jid)["status"] == "done"
    assert (folder / "state.json").read_bytes() == original


@pytest.mark.parametrize("defect", ["dump.json", "source.pdf", "write"])
def test_failed_rebuild_can_retry_from_same_tab(storage, client, monkeypatch, defect):
    jid, folder, state = _review(storage)
    url = f"/api/jobs/{jid}/rebuild"
    body = {"generation": 0, "revision": 0}

    def interrupted(*args):
        (folder / state["verify"]["files"]["docx"]).write_bytes(b"PK")
        raise OSError("Запись прервана")

    if defect == "write":
        with monkeypatch.context() as patch:
            patch.setattr(run, "build_report", interrupted)
            assert client.post(url, json=body).status_code == 409
            assert reports.dirty(core.get_job(jid))
    else:
        path = folder / defect
        original = path.read_bytes()
        path.write_bytes(b"{}")
        assert client.post(url, json=body).status_code == 409
        path.write_bytes(original)
    assert core.get_job(jid)["revision"] == 0 and core.load_state(jid) == state
    assert client.post(url, json=body).raise_for_status().json()["ok"]
    current = core.get_job(jid)
    assert current["revision"] == 1 and not reports.dirty(current)


def test_restored_approval_needs_fresh_confirmation_and_a_different_manager(storage, client):
    jid, _, _ = _review(storage)
    core.update_settings(lambda s: s.update(workflow_allow_self=False, workflow_sign_required=True))
    core.update_job(jid, owner="author")
    main._edit_finding(jid, 1, {"status": "accepted", "revision": 0})

    def manager(login):
        return SimpleNamespace(state=SimpleNamespace(user={"login": login, "role": "manager"}), client=None, headers={})

    reviewer, signer = manager("reviewer"), manager("signer")
    assert workflow.act(reviewer, jid, "approve", generation=0, revision=1) == "approved"
    original = client.get(f"/api/jobs/{jid}/report").raise_for_status().content
    archive = backup.run()
    assert workflow.act(signer, jid, "sign", generation=0, revision=2) == "signed"
    safety = backup.restore(archive, live=False)["safety"]
    restored = core.get_job(jid)
    gen = core.edit_generation(restored)
    assert gen and restored["wf_state"] == "approved"
    with pytest.raises(reports.Conflict):
        workflow.act(signer, jid, "sign", generation=0, revision=2)
    with pytest.raises(ValueError, match="недоступно"):
        workflow.act(reviewer, jid, "sign", generation=gen, revision=2)
    assert [e["action"] for e in workflow.history(jid)] == ["approve"]
    assert workflow.act(signer, jid, "sign", generation=gen, revision=2) == "signed"
    backup.restore(backup.path_of(safety), live=False, safety_copy=False)
    assert core.get_job(jid)["wf_state"] == "signed"
    assert client.get(f"/api/jobs/{jid}/report").raise_for_status().content == original
