"""Формы, пакетная загрузка и отмена операций при сбоях ввода-вывода."""
import asyncio
import io
import json
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import openpyxl
import pytest
import test_storage_regressions as fixtures
import test_web_more_admin as web
from conftest import make_pdf
from fastapi import HTTPException
from starlette.datastructures import FormData
from starlette.requests import Request
from test_backup_consistency import _review
from test_storage_regressions import job

from app import core, main, reports, users
from app.pipeline import common, products

storage = fixtures.storage
client = web.client


def req(payload=None, role="admin"):
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})
    request.state.user = {"login": "user", "role": role}
    if payload is not None:
        request.json = AsyncMock(return_value=payload)
    return request


def archive():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("ignored.txt", "x")
        z.writestr("a/one.pdf", b"%PDF-one")
        z.writestr("b/two.pdf", b"%PDF-two")
        z.writestr("a/.skip.pdf", b"%PDF-skip")
    return data.getvalue()


def test_form_upload_archive_and_author_department(client, monkeypatch):
    monkeypatch.setattr(core, "kick", Mock())
    web.configure(upload_author_required=True)
    assert client.post("/upload", files={"files": ("one.pdf", b"%PDF-one")}).status_code == 400
    web.session(client, department="Проект")
    web.configure(department_scope=True)
    data = {"department": "Иное", "profile": "soft", "note": "Внимание"}
    page = web.redirect(client.post("/upload", files={"files": ("one.pdf", b"%PDF-one")}, data=data))
    row, = core.list_jobs()
    assert page == f"/job/{row['id']}"
    assert row["department"] == "Проект" and row["author"] == "Пользователь"
    opts = json.loads(row["settings"])
    assert opts["profile"] == "soft" and "Внимание" in opts["report_extra_header"]
    page = web.redirect(client.post("/upload", files={"files": ("pack.zip", archive())}))
    assert page.startswith("/batch/") and client.get(page).status_code == 200
    assert {j["filename"] for j in core.list_jobs(batch=page.split("/")[-1])} == {"one.pdf", "two.pdf"}
    assert client.get("/batch/absent").status_code == 404


@pytest.mark.parametrize("path,field", [("/upload", "files"), ("/api/jobs", "file")])
def test_request_without_supported_files(client, path, field, monkeypatch):
    monkeypatch.setattr(core, "kick", Mock())
    assert client.post(path, files={field: ("unsupported.txt", b"not pdf")}).status_code == 400
    assert not core.list_jobs()


def test_zip_rollback_after_bad_member(storage):
    # Подменяем только содержимое второго файла, в оглавлении остается прежняя CRC.
    bad = archive().replace(b"%PDF-two", b"%PDF-bad")
    with pytest.raises(HTTPException) as exc:
        main._store_upload("b", "broken.zip", bad, {}, 1024)
    assert exc.value.status_code == 400 and "two.pdf" in exc.value.detail
    assert not core.list_jobs() and not list(Path(core.JOBS).iterdir())
    with pytest.raises(HTTPException) as exc:
        main._store_upload("b", "large.zip", archive(), {}, 1024, budget={"jobs": 1, "bytes": 40})
    assert exc.value.status_code == 413 and not core.list_jobs()


def test_creation_failure_before_source_written(storage, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(main, "os", SimpleNamespace(makedirs=Mock(side_effect=PermissionError())))
        with pytest.raises(PermissionError):
            main._store_upload("b", "one.pdf", b"%PDF-one", {}, 100)
    assert not core.list_jobs()


def test_declared_and_actual_upload_limits(storage, monkeypatch):
    web.configure(max_upload_mb=1)
    limit = 2**20
    upload = SimpleNamespace(filename="large.pdf", read=AsyncMock(return_value=b"x" * (limit + 1)), size=limit + 1)
    for files in ([upload] * 201, [upload]):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(main._create_jobs(req(), files))
        assert exc.value.status_code == 413
    assert not upload.read.await_count
    upload.size = None
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main._create_jobs(req(), [upload]))
    upload.read.assert_awaited_once_with(limit + 1)
    assert exc.value.status_code == 413
    upload.read = AsyncMock(return_value=b"%PDF-" + b"x" * (limit - 5))
    original, removed = core.delete_job, []

    def cleanup(jid):
        original(jid)
        removed.append(jid)
        if len(removed) == 1:
            raise OSError("ошибка после удаления")

    monkeypatch.setattr(core, "delete_job", cleanup)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main._create_jobs(req(), [upload] * 4))
    assert exc.value.status_code == 413 and len(removed) == 3 and not core.list_jobs()


def test_log_stream_and_final_download(client):
    assert client.get("/api/jobs/999/log").status_code == 404
    jid = job()
    route = f"/job/{jid}/log.txt"
    assert client.get(route).status_code == 404
    raw = ("Данные " * 10 + "\n").encode()
    Path(core.job_dir(jid), "job.log").write_bytes(raw)
    assert client.get(route).content == raw
    assert main.read_log(jid, 0, limit=10)["offset"] > 0
    left, pieces = 0, []
    while left < len(raw):
        chunk = main.read_log(jid, left, limit=7)
        assert chunk["offset"] > left
        left = chunk["offset"]
        pieces.append(chunk["text"])
    assert "".join(pieces) == raw.decode()


def test_job_conflict_and_visibility(client, monkeypatch):
    assert client.post("/job/999/cancel").status_code == 404
    jid = job()
    route = f"/job/{jid}"
    core.update_job(jid, status="running")
    assert client.post(route + "/delete").status_code == 409
    core.update_job(jid, status="done")
    monkeypatch.setattr(core, "claim_idle", Mock(return_value=False))
    monkeypatch.setattr(core, "restart_job", Mock(return_value=False))
    assert client.post(route + "/delete").status_code == client.post(route + "/restart").status_code == 409
    monkeypatch.setattr(core, "cancel_job", Mock(return_value=None))
    assert web.redirect(client.post(route + "/cancel")) == route
    web.session(client)
    web.configure(authors_own_only=False, department_scope=False)
    assert client.post(route + "/cancel").status_code == 403


@pytest.mark.parametrize("kind", ["file/docx", "checks.xlsx", "indesign.jsx", "zip", "page/1.png", "crop/1.png?r=1,1,7,7"])
def test_download_nonexistent_job(client, kind):
    assert client.get("/job/999/" + kind).status_code == 404


def test_export_availability_and_unverified_zip(client, monkeypatch):
    jid = job()
    route = f"/job/{jid}"
    web.configure(report_allow_unverified=False)
    assert client.get(route + "/file/docx").status_code == 403
    assert client.get(route + "/file/unknown").status_code == 404
    monkeypatch.setattr(main, "_indesign", Mock(side_effect=OSError("нет скрипта")))
    with zipfile.ZipFile(io.BytesIO(client.get(route + "/zip").content)) as z:
        assert not z.namelist()
    web.configure(report_allow_unverified=True)
    # Некоторые версии Starlette не объявляют диапазоны у FileResponse.
    with monkeypatch.context() as patch:
        patch.setattr(main, "FileResponse", lambda *a, **kw: SimpleNamespace(headers={"content-type": "application/octet-stream"}))
        assert client.get(route + "/file/docx").content.startswith(b"PK")
    Path(core.job_dir(jid), "exports/report.docx").unlink()
    assert client.get(route + "/file/docx").status_code == 404
    core.update_job(jid, status="queued")
    assert client.get(route + "/file/docx").status_code == 404


def test_preview_unavailable_coordinates_and_io(client, monkeypatch):
    jid = job()
    folder = Path(core.job_dir(jid))
    make_pdf(str(folder / "source.pdf"), pages=1)
    route = f"/job/{jid}"
    assert client.get(route + "/page/2.png").status_code == 404
    for path, status in [("/crop/1.png?r=xx", 400), ("/crop/2.png?r=0,0,10,10", 404), ("/crop/1.png?r=0,0,1,1", 400)]:
        assert client.get(route + path).status_code == status
    with monkeypatch.context() as m:
        m.setattr(common, "pdf_lock", Mock(side_effect=TimeoutError))
        for path in ["/page/1.png", "/crop/1.png?r=0,0,10,10"]:
            assert client.get(route + path).status_code == 503
    with monkeypatch.context() as m:
        m.setattr(main.os, "replace", Mock(side_effect=OSError("нет места")))
        assert client.get(route + "/page/1.png").status_code == 404
    assert not list((folder / "pages").iterdir())


def test_duplicate_image_report(client):
    jid = job()
    state = core.load_state(jid)
    state["images"] = {"duplicates": [{"kind": "same", "places": [{"page": 1, "label": "Рисунок\x07"}]}]}
    core.save_state(jid, state)
    workbook = openpyxl.load_workbook(io.BytesIO(client.get(f"/job/{jid}/checks.xlsx").content))
    assert list(workbook["Изображения"].values)[1] == (1, 1, "Рисунок", "одинаковые")


def test_manual_edit_preserves_original_and_drops_offsets(client, storage):
    jid, _, state = _review(storage)
    path = f"/api/jobs/{jid}/findings/"
    assert client.post(path + "1", content=b"{").status_code == 400
    assert client.post(path + "2", json={"status": "accepted"}).status_code == 404
    assert client.post(path + "1", json={"fix": "ХХ", "good": "ХХХ"}).status_code == 400
    initial = state["findings"][0]
    result = client.post(path + "1", json={"fix": "Ширина 200 мм", "good": "200 мм", "type": "Пунктуация"}).json()
    finding = result["finding"]
    assert finding["type"] == "Пунктуация" and finding["edited"] and "edits" not in finding
    assert finding["orig_fix"] == initial["fix"] and finding["orig_good"] == initial["good"]


def test_invalid_rebuild_data_does_not_advance_revision(client, storage):
    jid, _, _ = _review(storage)
    path = f"/api/jobs/{jid}/rebuild"
    assert client.post(path, content=b"{").status_code == 400
    assert core.get_job(jid)["revision"] == 0
    assert client.post(path).json()["ok"]


@pytest.mark.parametrize("endpoint,args", [(main.api_finding, (1, 2)), (main.api_rebuild, (1,))])
def test_review_handlers_check_author_role(endpoint, args):
    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint(*args, req(role="author")))
    assert error.value.status_code == 403


def test_bulk_invalid_versions_and_noop(client, storage):
    jid, _, _ = _review(storage)
    row = {"job": jid, "id": 1, "revision": 0}
    url = "/api/analytics/bulk"
    assert client.post(url, json={"status": "missing"}).status_code == 400
    for fid in (0, -1, 2**63):
        assert client.post(url, json={"status": "new", "items": [dict(row, id=fid)]}).status_code == 400
    assert client.post(url, json={"status": "new", "items": [row, dict(row, revision=1)]}).status_code == 409
    response = client.post(url, json={"status": "new", "items": [row]}).json()
    assert not response["rebuilding"] and not response["changed"]
    assert core.get_job(jid)["revision"] == 0


def test_rebuild_many_waits_then_skips_stale_and_keeps_going(storage, monkeypatch):
    first, other, last = job(), job(), job()
    for jid in [first, other, last]:
        core.update_job(jid, revision=1)
    flag = threading.Event()
    flag.set()
    monkeypatch.setattr(core, "PAUSED", flag)
    wait = Mock(side_effect=lambda _: flag.clear())
    monkeypatch.setattr(main, "time", SimpleNamespace(sleep=wait))
    rebuild = Mock(side_effect=[OSError("занято"), {}])
    monkeypatch.setattr(reports, "rebuild", rebuild)
    main._rebuild_many({first: 0, other: 5, last: 0})
    wait.assert_called_once_with(1)
    assert [call.args[0]["id"] for call in rebuild.call_args_list] == [first, last]


def test_glossary_append_merge_and_whitelist_case(storage):
    web.configure(glossary="", whitelist="")
    for bad, added in [("нассос", True), ("насосc", True), ("Нассос", False)]:
        assert asyncio.run(main.api_glossary(req({"good": "насос", "bad": bad})))["added"] == added
    assert core.load_settings()["glossary"] == "насос: нассос, насосc"
    result = asyncio.run(main.api_whitelist(req({"words": ["Корректор", "корректор", "два слова"]})))
    assert result["added"] == ["Корректор"]


def test_json_analytics_and_all_docs(client):
    parsed = client.get("/api/analytics/export?format=json").json()
    assert parsed["kpi"]["docs"] == 0
    assert client.get("/docs/missing").status_code == 404
    assert web.redirect(client.get("/about")) == "/docs/methodology"
    page = client.get("/docs/all")
    assert page.status_code == 200
    for key, _ in main.DOC_PAGES:
        assert f'id="doc-{key}"' in page.text


def test_settings_preview_and_prompt_idempotent_reset(client):
    products.save("Артикул;Наименование\nABC-1;Мотор".encode(), "ref.csv", products.PATH())
    assert main._products_info()["items"] == 1
    original = core.load_settings()["profile"]
    assert client.get("/settings?applied=strict").status_code == 200
    assert core.load_settings()["profile"] == original
    assert "saved" in web.redirect(client.post("/settings/prompt", data={"reset": "1"}))
    assert "saved" in web.redirect(client.post("/settings/prompt"))
    assert not Path(core.CUSTOM_PROMPT).exists()


def test_settings_secret_rotation_and_audit(storage, monkeypatch):
    monkeypatch.setattr(core, "apply_log_level", Mock())
    request = req()
    for form, expected in [({"smtp_password": "private-sample"}, "private-sample"),
                           ({"smtp_password": "••••"}, "private-sample"),
                           ({"smtp_password__clear": "1"}, "")]:
        request.form = AsyncMock(return_value=FormData(dict(form, smtp_host="test.local")))
        assert web.redirect(asyncio.run(main.settings_save(request))) == "/settings?saved=1"
        st = core.load_settings()
        assert st["smtp_password"] == expected and st["smtp_host"] == "test.local"
    assert "private-sample" not in str(users.audit_rows(action="settings"))
