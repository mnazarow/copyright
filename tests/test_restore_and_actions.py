"""Защита открытых отчетов и подтверждения действий из вкладок, открытых до согласования."""
import contextlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_storage_regressions as fixtures
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_backup_consistency import _review

from app import backup, core, main, reports, workflow

storage = fixtures.storage


@pytest.fixture
def client(storage):
    core.update_settings(lambda s: s.update(auth_required=False, workflow_enabled=True))
    with contextlib.closing(TestClient(main.app, headers={"Origin": "http://testserver"})) as c:
        yield c


def _make_legacy(jid, state):
    for k in ("dump_sha256", "output_sha256"):
        state.pop(k)
    core.save_state(jid, state)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("defect", ["docx", "lines", "finding", "empty"])
def test_bad_open_archive_cannot_displace_valid_copy(storage, client, defect, legacy):
    jid, folder, state = _review(storage)
    if legacy:
        _make_legacy(jid, state)
    old = backup.run()
    if defect == "docx":
        (folder / state["verify"]["files"]["docx"]).write_bytes(b"PK")
        assert client.get(f"/api/jobs/{jid}/report").status_code == 409
        assert client.get(f"/job/{jid}/file/docx").status_code == 409
        assert client.get(f"/job/{jid}/zip").status_code == 409
    elif defect == "lines":
        path = folder / "dump.json"
        dump = json.loads(path.read_bytes())
        dump["lines"][0]["lines"] = []
        path.write_text(json.dumps(dump))
    else:
        state["findings"] = [] if defect == "empty" else [{"status": "accepted"}]
        core.save_state(jid, state)
        assert client.get(f"/api/jobs/{jid}/report").status_code == 409
    with pytest.raises(ValueError, match="проверку"):
        backup.run()
    assert Path(old).exists() and backup.verify(old)["ok"] and len(backup.listing()) == 1
    if defect == "docx":
        safety = backup.restore(old, live=False)["safety"]
        backup.restore(backup.path_of(safety), live=False, safety_copy=False)
        assert reports.dirty(core.get_job(jid))
    else:
        assert client.post(f"/api/jobs/{jid}/rebuild", json={}).status_code == 409
        backup.restore(old, live=False, safety_copy=False)
    with zipfile.ZipFile(io.BytesIO(client.get(f"/job/{jid}/zip").raise_for_status().content)) as bundle:
        docx = bundle.read(Path(state["verify"]["files"]["docx"]).name)
    assert docx == client.get(f"/api/jobs/{jid}/report").raise_for_status().content and docx.startswith(b"PK\x03\x04")
    reports.mark_dirty(core.get_job(jid))
    rebuilt = reports.current(core.get_job(jid))
    assert rebuilt["verify"]["ok"] and rebuilt["output_sha256"]["docx"]
    assert backup.verify(backup.run())["ok"]


def test_rebuild_checks_unchanged_text_and_refreshes_output_digests(storage, client):
    jid, folder, state = _review(storage)
    original = state["output_sha256"]
    endpoint = f"/api/jobs/{jid}"
    client.post(endpoint + "/findings/1", json={"status": "rejected"}).raise_for_status()
    assert client.get(endpoint + "/report?format=json").raise_for_status().json()["findings"] == []
    rebuilt = core.load_state(jid)
    assert all(original[k] != v for k, v in rebuilt["output_sha256"].items())
    assert rebuilt["dump_sha256"] == state["dump_sha256"]
    assert backup.verify(backup.run())["ok"]
    (folder / "findings.json").write_text("{}")
    assert client.get(endpoint + "/report?format=json").status_code == 409
    assert client.get(f"/job/{jid}/zip").status_code == 409
    with pytest.raises(ValueError, match="отчета"):
        backup.run()
    assert client.post(endpoint + "/rebuild", json={}).json()["ok"]
    assert backup.verify(backup.run())["ok"]


def test_denied_approval_does_not_change_revision_or_files(storage, client):
    jid, folder, state = _review(storage)
    path = f"/api/jobs/{jid}"
    docx = folder / state["verify"]["files"]["docx"]
    original = docx.read_bytes()
    v = {"generation": 0, "revision": 0}
    assert client.post(path + "/workflow", json={"action": "approve", **v}).status_code == 409
    assert core.get_job(jid)["revision"] == 0 and docx.read_bytes() == original
    assert core.load_state(jid) == state
    assert client.post(path + "/findings/1", json={"status": "accepted", **v}).status_code == 200


def _request(role):
    return SimpleNamespace(state=SimpleNamespace(user={"role": role, "login": role}), client=None, headers={})


@pytest.mark.parametrize("action", [main.job_delete, main.job_restart])
def test_author_needs_fresh_confirmation_after_decisions_and_workflow(storage, client, monkeypatch, action):
    jid, folder, _ = _review(storage)
    core.update_job(jid, owner="author")
    monkeypatch.setattr(workflow, "_notify", lambda *_: None)
    author = _request("author")
    page = client.get(f"/job/{jid}").raise_for_status().text
    assert page.count('name="stage" value="pending"') == 2
    assert page.count('name="revision" value="0"') >= 2
    main._edit_finding(jid, 1, {"status": "accepted", "revision": 0})
    with pytest.raises(HTTPException) as err:
        action(author, jid, 0, 0, "pending")
    assert err.value.status_code == 409
    assert workflow.act(_request("corrector"), jid, "approve", revision=1) == "approved"
    assert workflow.act(_request("manager"), jid, "sign", revision=2) == "signed"
    for revision, stage in [(None, None), (0, "pending"), (2, "approved")]:
        with pytest.raises(HTTPException) as err:
            action(author, jid, 0, revision, stage)
        assert err.value.status_code == 409
        assert core.get_job(jid)["wf_state"] == "signed" and (folder / "state.json").exists()
    assert client.get(f"/job/{jid}").text.count('name="stage" value="signed"') == 2
    stranger = _request("author")
    stranger.state.user["login"] = "another"
    with pytest.raises(HTTPException) as err:
        action(stranger, jid, 0, 2, "signed")
    assert err.value.status_code == 403
    assert action(author, jid, 0, 2, "signed").status_code == 303
    if action is main.job_restart:
        assert core.get_job(jid)["generation"] == 1 and core.get_job(jid)["status"] == "queued"
    else:
        assert core.get_job(jid) is None
