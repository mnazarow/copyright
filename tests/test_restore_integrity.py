"""Регрессии восстановления. Задания и резервные копии находятся в отдельной временной папке."""
import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import test_storage_regressions as fixtures
from fastapi.testclient import TestClient
from test_backup_consistency import _review

from app import analytics, backup, core, main, reports

storage = fixtures.storage


@pytest.mark.parametrize("kind", ["empty", "same-size", "json", "state"])
def test_approved_content_must_match_before_rotation_or_safety_copy(storage, kind):
    jid, folder, state = _review(storage)
    digest = reports.fingerprint(core.get_job(jid), state)
    core.update_job(jid, wf_state="signed" if kind in ("same-size", "empty") else "approved", wf_digest=digest)
    good = backup.run()
    if kind == "state":
        state["meta"]["summary"] = "Другой текст итога"
        core.save_state(jid, state)
    else:
        path = folder / state["verify"]["files"]["json" if kind == "json" else "docx"]
        original = path.read_bytes()
        path.write_bytes(b"" if kind == "empty" else original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(ValueError, match="отчет"):
        backup.run()
    with pytest.raises(ValueError, match="отчет"):
        backup.restore(good, live=False)
    assert backup.verify(good)["ok"] and len(backup.listing()) == 1
    with pytest.raises(reports.Conflict):
        reports.current(core.get_job(jid))
    backup.restore(good, live=False, safety_copy=False)
    restored = core.get_job(jid)
    assert restored["wf_digest"] == digest
    assert reports.current(restored)["verify"]["ok"]
    # Повторное сохранение и восстановление не изменяют отпечаток согласования.
    backup.restore(backup.run(), live=False, safety_copy=False)
    assert reports.current(core.get_job(jid))["verify"]["ok"]


@pytest.mark.parametrize("content", [None, b"{", b"{}", b'{"lines":[],"pages_count":0}'])
def test_broken_dump_cannot_displace_valid_snapshot(storage, content):
    jid, folder, _ = _review(storage)
    good = backup.run()
    dump = folder / "dump.json"
    if content is None:
        dump.unlink()
    else:
        dump.write_bytes(content)
    with pytest.raises(ValueError, match="dump.json"):
        backup.run()
    assert backup.verify(good)["ok"] and len(backup.listing()) == 1
    backup.restore(good, live=False, safety_copy=False)
    reports.mark_dirty(core.get_job(jid))
    assert reports.current(core.get_job(jid))["verify"]["ok"]
    assert core.get_job(jid)["verify_score"] == "25/25"


def test_safety_copy_stays_visible_after_moving_data(storage):
    source = backup.run()
    local = storage.parent / "local"
    local_prompt = Path(core.CUSTOM_PROMPT)
    local_prompt.write_text("настройка текущего сервера")
    core.update_settings(lambda st: st.update(backup_dir=str(local), backup_password="test-local"))
    with open(source, "rb") as fh:
        uploaded = backup.save_upload(fh)
    result = backup.restore(uploaded, live=False)
    name = result["safety"]
    assert name in {row["name"] for row in backup.listing()}
    assert backup.path_of(name) == str(local / name)
    assert backup.verify(backup.path_of(name))["ok"]
    assert not local_prompt.exists()
    backup.restore(backup.path_of(name), live=False, safety_copy=False)
    assert local_prompt.read_text() == "настройка текущего сервера"


@pytest.fixture
def client(storage):
    core.update_settings(lambda st: st.update(auth_required=False))
    with contextlib.closing(TestClient(main.app, headers={"Origin": "http://testserver"})) as c:
        yield c


def test_restoring_twice_changes_generation_and_preserves_used_ids(storage, client):
    jid, _, state = _review(storage)
    fid = state["findings"][0]["id"]
    path = f"/api/jobs/{jid}"
    endpoint = f"{path}/findings/{fid}"
    # Моделируем архив с перезапущенным заданием и уже существующую вкладку.
    core.update_job(jid, generation=1)
    good = backup.run()
    seen = {1}
    previous = fixtures.job()
    for _ in range(2):
        backup.restore(good, live=False, safety_copy=False)
        assert core.get_job(previous) is None
        fresh = client.get(path).raise_for_status().json()
        gen = fresh["generation"]
        assert gen not in seen and gen < 2**53
        assert analytics.job_stats(core.get_job(jid))["generation"] == gen
        assert f'name="generation" value="{gen}"' in client.get(f"/job/{jid}").text
        assert f"/control/remind/{jid}?generation={gen}" in client.get("/control").text
        for old in seen:
            stale = {"generation": old, "revision": 0}
            assert client.post(endpoint, json={**stale, "status": "rejected"}).status_code == 409
            assert client.post(path + "/rebuild", json=stale).status_code == 409
            assert client.post(path + "/workflow", json={**stale, "action": "take"}).status_code == 409
            assert client.post(f"/control/remind/{jid}?generation={old}").status_code == 409
            assert client.post(f"/job/{jid}/bitrix?generation={old}").status_code == 409
            item = {"job": jid, "id": fid, **stale}
            assert client.post("/api/analytics/bulk", json={"status": "rejected", "items": [item]}).status_code == 409
            for action in ("delete", "restart", "cancel"):
                assert client.post(f"/job/{jid}/{action}", data=stale).status_code == 409
        assert core.get_job(jid)["revision"] == 0
        assert client.post(endpoint, json={"generation": gen, "revision": 0, "status": "accepted"}).status_code == 200
        assert core.load_state(jid)["findings"][0]["status"] == "accepted"
        seen.add(gen)
        current = fixtures.job()
        assert current > previous
        assert client.post(f"/api/jobs/{previous}/findings/1", json={"generation": 0, "status": "rejected"}).status_code == 404
        previous = current
        # Счетчики должны сохраниться даже при удалении всех заданий до следующего восстановления.
        core.delete_job(jid)
        core.delete_job(previous)


def test_live_restore_refuses_pending_edit_and_retries(storage, client, monkeypatch):
    jid, _, state = _review(storage)
    good = backup.run()
    entered, release = threading.Event(), threading.Event()
    original = reports.mark_dirty

    def hold(job):
        entered.set()
        assert release.wait(10)
        original(job)

    monkeypatch.setattr(reports, "mark_dirty", hold)
    path = f"/api/jobs/{jid}/findings/{state['findings'][0]['id']}"
    body = {"generation": 0, "revision": 0, "status": "rejected"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        edit = pool.submit(client.post, path, json=body)
        try:
            assert entered.wait(5)
            with pytest.raises(RuntimeError, match="незавершенные запросы"):
                backup.restore(good, wait=0.1)
            assert not core.PAUSED.is_set()
            assert len(backup.listing()) == 1
        finally:
            release.set()
        assert edit.result(timeout=5).status_code == 200
    result = backup.restore(good)
    assert core.load_state(jid)["findings"][0]["status"] == "new"
    assert client.post(path, json=body).status_code == 409
    backup.restore(backup.path_of(result["safety"]), live=False, safety_copy=False)
    assert core.load_state(jid)["findings"][0]["status"] == "rejected"


def test_prompt_reset_survives_restart_and_restore(storage, client, monkeypatch):
    old = storage.parent / "program/prompts/custom_prompt.md"
    old.parent.mkdir(parents=True)
    old.write_text("старый мастер-промпт")
    monkeypatch.setattr(core, "APP_DIR", str(old.parent.parent))
    core.init_db()
    current = Path(core.CUSTOM_PROMPT)
    assert current.read_text() == old.read_text()
    assert client.post("/settings/prompt", data={"reset": "1"}, follow_redirects=False).status_code == 303
    assert not current.exists()
    saved = backup.run()
    core.init_db()
    assert not current.exists()
    current.write_text("изменение после сброса")
    backup.restore(saved, live=False, safety_copy=False)
    core.init_db()
    assert not current.exists()
