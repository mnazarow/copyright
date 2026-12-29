"""Согласование и версии отчетов через настоящий API на временных данных из conftest."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_pdf
from fastapi.testclient import TestClient

from app import core, main, users, workflow
from app.main import app


@pytest.mark.parametrize("password", ["", "   "])
def test_required_login_without_password_fails_closed(monkeypatch, password):
    previous = core.load_settings()
    monkeypatch.setattr(core, "ADMIN_PASSWORD", password)
    try:
        core.save_settings({"auth_required": True})
        with pytest.raises(RuntimeError, match="KORREKTOR_ADMIN_PASSWORD"), TestClient(app):
            pytest.fail("Сервис запустился без пароля администратора")
        # Запрос без lifespan проверяет и саму защиту маршрутов.
        with closing(TestClient(app)) as client:
            assert client.get("/api/jobs").status_code == 401
    finally:
        core.save_settings(previous)


@pytest.fixture(scope="module")
def clients():
    with ExitStack() as stack:
        stack.callback(core.save_settings, core.load_settings())
        core.save_settings({
            "workflow_enabled": True, "workflow_require_verified": True,
            "workflow_require_reviewed": True, "workflow_sign_required": True,
            "workflow_allow_self": False, "auth_required": True, "mode": "rules",
            "ai_provider": "none", "lt_enabled": False, "hunspell_enabled": False,
            "report_formats": ["docx", "json"],
        })

        def login(name, role=None):
            client = stack.enter_context(TestClient(app, headers={"Origin": "http://testserver"}))
            password = core.ADMIN_PASSWORD if not role else "Review12345"
            if role:
                users.save(name, name, role, password)
                stack.callback(users.delete, name)
            r = client.post("/login", data={"login": name, "password": password}, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/", r.headers
            return client

        yield SimpleNamespace(admin=login("admin"), editor=login("review_editor", "corrector"),
                              manager=login("review_manager", "manager"))


def wait_for_job(client, jid):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{jid}").raise_for_status().json()
        if job["status"] == "done":
            assert job["verify_ok"] and job["findings_list"], job
            return job
        assert job["status"] in ("queued", "running"), job
        time.sleep(0.1)
    pytest.fail(f"Задание {jid} не завершилось")


@contextmanager
def uploaded_job(clients, path):
    make_pdf(str(path), pages=1, lines=["Каталог", "Двойной  пробел между словами.", "SPL-1010"])
    r = clients.admin.post("/api/jobs", data={"mode": "rules"},
                           files={"file": (path.name, path.read_bytes(), "application/pdf")})
    jid, = r.raise_for_status().json()["jobs"]
    try:
        yield wait_for_job(clients.admin, jid)
    finally:
        clients.admin.post(f"/job/{jid}/delete", follow_redirects=False)


@pytest.fixture
def job(clients, tmp_path):
    with uploaded_job(clients, tmp_path / "Документ.pdf") as result:
        yield result


def bulk(client, job, status, **version):
    items = [{"job": job["id"], "id": f["id"], **version} for f in job["findings_list"]]
    return client.post("/api/analytics/bulk", json={"items": items, "status": status, "rebuild": False})


def test_download_reflects_latest_decisions(clients, job):
    editor = clients.editor
    path = f"/api/jobs/{job['id']}"
    report = path + "/report?format=json"
    original = editor.get(report).raise_for_status().json()["findings"]
    assert original
    for finding in job["findings_list"]:
        editor.post(f"{path}/findings/{finding['id']}", json={"status": "rejected"}).raise_for_status()
    pending = editor.get(path).json()
    assert pending["report_dirty"] and not pending["verify_ok"] and not pending["verify"]
    assert editor.get(report).raise_for_status().json()["findings"] == []
    rebuilt = editor.get(path).json()
    assert not rebuilt["report_dirty"] and rebuilt["findings"] == 0
    assert rebuilt["revision"] == rebuilt["report_revision"] > job["revision"]
    bulk(editor, job, "accepted").raise_for_status()
    downloaded = editor.get(f"/job/{job['id']}/file/json").raise_for_status().json()
    assert len(downloaded["findings"]) == len(original)


@pytest.fixture
def approved(clients, job):
    bulk(clients.editor, job, "accepted").raise_for_status()
    r = clients.editor.post(f"/api/jobs/{job['id']}/workflow", json={"action": "approve"})
    assert r.raise_for_status().json()["state"] == "approved"
    return job["id"]


def assert_edits_blocked(editor, job, **version):
    path = f"/api/jobs/{job['id']}"
    fid = job["findings_list"][0]["id"]
    state = core.load_state(job["id"])
    revision = core.get_job(job["id"])["revision"]
    assert editor.post(f"{path}/findings/{fid}", json={"status": "rejected", **version}).status_code == 409
    assert bulk(editor, job, "rejected", **version).status_code == 409
    assert editor.post(path + "/rebuild", json={"summary": "Другой итог", **version}).status_code == 409
    assert core.load_state(job["id"]) == state
    assert core.get_job(job["id"])["revision"] == revision


@pytest.mark.parametrize("stage", ["approved", "signed"])
def test_locked_reports_cannot_be_changed(clients, job, approved, stage):
    path = f"/api/jobs/{approved}"
    if stage == "signed":
        r = clients.manager.post(path + "/workflow", json={"action": "sign"})
        assert r.raise_for_status().json()["state"] == "signed"
    before = clients.editor.get(path + "/report").raise_for_status().content
    assert_edits_blocked(clients.editor, job)
    assert core.get_job(approved)["wf_state"] == stage
    assert clients.editor.get(path + "/report").raise_for_status().content == before


@pytest.mark.parametrize("changed", ["state", "docx", "json", "source"])
def test_sign_rejects_changes_after_approval(clients, approved, changed):
    path = f"/api/jobs/{approved}"
    state = core.load_state(approved)
    if changed == "source":
        filename = core.get_job(approved)["source_name"]
    else:
        filename = "state.json" if changed == "state" else state["verify"]["files"][changed]
    target = Path(core.job_dir(approved), filename)
    original = target.read_bytes()
    if changed == "state":
        state["meta"]["summary"] = "Изменено после согласования"
        core.save_state(approved, state)
    else:
        target.write_bytes(original + b" ")
    # Все замечания по-прежнему разобраны, отказ должен быть из-за изменения версии.
    assert not workflow.blockers(core.get_job(approved))
    assert clients.manager.post(path + "/workflow", json={"action": "sign"}).status_code == 409
    assert clients.manager.get(path + "/report").status_code == 409
    if changed == "source":
        for name in ("zip", "indesign.jsx", "checks.xlsx", "file/json", "file/source"):
            assert clients.manager.get(f"/job/{approved}/{name}").status_code == 409
    assert core.get_job(approved)["wf_state"] == "approved"
    assert [event["action"] for event in workflow.history(approved)] == ["approve"]
    target.write_bytes(original)
    signed = clients.manager.post(path + "/workflow", json={"action": "sign"})
    assert signed.raise_for_status().json()["state"] == "signed"
    if changed == "source":
        target.unlink()
        assert clients.manager.get(path + "/report").status_code == 409
        assert core.get_job(approved)["wf_state"] == "signed"


def test_migrated_reports_are_rebuilt_once_on_first_download(clients, job):
    jid = job["id"]
    path = f"/api/jobs/{jid}"
    state = core.load_state(jid)
    for f in state["findings"]:
        f["status"] = "rejected"
    for field in ("source_name", "source_sha256", "coverage"):
        state.pop(field, None)
    state["preflight"].update(scans=[1], ocr_done=[])
    core.save_state(jid, state)
    # База после устаревшей миграции. Решения есть в state.json, выгрузка осталась прежней.
    core.update_job(jid, source_name="", source_sha256="", revision=0, report_revision=0)
    with core._lock:
        core.init_db()
    pending = clients.editor.get(path).raise_for_status().json()
    assert pending["report_dirty"] and not pending["verify"]
    report = clients.editor.get(path + "/report?format=json").raise_for_status().json()
    assert report["findings"] == [] and report["coverage"]["checked_pages"] == 0
    assert "Проверка неполная" in report["document"]["summary"]
    fresh = core.get_job(jid)
    assert fresh["revision"] == fresh["report_revision"] > 0
    assert fresh["source_sha256"] and fresh["source_name"] == "source.pdf"
    with core._lock:
        core.init_db()
    assert core.get_job(jid)["revision"] == fresh["revision"]
    assert clients.editor.post(path + "/workflow", json={"action": "approve"}).status_code == 409


def test_bulk_and_edit_serialize_checks_and_writes(clients, job, tmp_path, monkeypatch):
    first_saved, edit_attempted = threading.Event(), threading.Event()
    real_save, real_edit = core.save_state, main._edit_finding

    with uploaded_job(clients, tmp_path / "Другой.pdf") as other:
        a, b = job["id"], other["id"]
        items = [{"job": j["id"], "id": j["findings_list"][0]["id"], "generation": 0, "revision": 0}
                 for j in (job, other)]

        def pause_after_save(jid, state):
            real_save(jid, state)
            if jid == a:
                first_saved.set()
                assert edit_attempted.wait(10)

        def edit(jid, fid, body):
            if jid == b:
                edit_attempted.set()
            return real_edit(jid, fid, body)

        endpoint = f"/api/jobs/{b}/findings/{items[1]['id']}"
        with monkeypatch.context() as m, ThreadPoolExecutor(1) as pool:
            m.setattr(core, "save_state", pause_after_save)
            m.setattr(main, "_edit_finding", edit)
            request = pool.submit(clients.editor.post, "/api/analytics/bulk",
                                  json={"items": items, "status": "accepted", "rebuild": False})
            assert first_saved.wait(10)
            stale = clients.manager.post(endpoint, json={"status": "rejected", "generation": 0, "revision": 0})
            result = request.result(timeout=10).raise_for_status().json()
        assert stale.status_code == 409 and result["changed"] == {str(a): 1, str(b): 1}
        for jid in (a, b):
            assert core.get_job(jid)["revision"] == 1
            assert core.load_state(jid)["findings"][0]["status"] == "accepted"
        with core.db() as c:
            assert c.execute("SELECT COUNT(*) FROM audit WHERE action='bulk' AND target=?", (f"{a}, {b}",)).fetchone()[0] == 1
        # В обратном порядке второе задание уже изменено к началу массовой операции.
        clients.manager.post(endpoint, json={"status": "rejected", "generation": 0, "revision": 1}).raise_for_status()
        for item in items:
            item["revision"] = 1
        stale = clients.editor.post("/api/analytics/bulk", json={"items": items, "status": "new"})
        assert stale.status_code == 409
        assert core.get_job(a)["revision"] == 1 and core.get_job(b)["revision"] == 2
        assert core.load_state(a)["findings"][0]["status"] == "accepted"
        assert core.load_state(b)["findings"][0]["status"] == "rejected"


def test_restart_rejects_previous_generation_and_stale_revision(clients, job):
    jid = job["id"]
    r = clients.admin.post(f"/job/{jid}/restart", follow_redirects=False)
    assert r.status_code == 303
    fresh = wait_for_job(clients.editor, jid)
    assert fresh["generation"] == job["generation"] + 1
    assert fresh["findings_list"][0]["id"] == job["findings_list"][0]["id"]
    assert_edits_blocked(clients.editor, job, generation=job["generation"])
    assert_edits_blocked(clients.editor, job)  # старый клиент без номера запуска
    version = {k: fresh[k] for k in ("generation", "revision")}
    fid = fresh["findings_list"][0]["id"]
    edit = clients.editor.post(f"/api/jobs/{jid}/findings/{fid}", json={"status": "accepted", **version})
    revision = edit.raise_for_status().json()["revision"]
    assert revision > version["revision"]
    assert_edits_blocked(clients.editor, fresh, **version)
    version["revision"] = revision
    r = bulk(clients.editor, fresh, "rejected", **version)
    assert r.raise_for_status().json()["changed"][str(jid)] == len(fresh["findings_list"])
