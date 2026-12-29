"""Прикладные регрессии из проверки на каталогах."""
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import analytics, batch, compare, core, main, workflow
from app.pipeline.common import norm


def test_whitespace_with_context():
    f = {"bad": "а  б", "good": "а б", "rule": "dspace", "src": "Сначала  была ошибка"}
    fixed = "Сначала была ошибка, потом стала  больше"
    assert not compare.still_there(f, fixed, norm(fixed))
    assert compare.still_there(f, f["src"], norm(f["src"]))


def test_failed_jobs_and_summary_share_department_filter(monkeypatch):
    def row(n, department, state):
        return {"id": n, "status": state, "name": f"Группа {n}", "created": "2026-03-02", "author": "Автор",
                    "department": department, "doc_type": "Каталог", "batch": "a", "wf_state": "review"}
    jobs = [row(1, "А", "done"), row(2, "Б", "done"), row(3, "Б", "failed")]
    monkeypatch.setattr(core, "list_jobs", lambda *a, **kw: jobs)
    for fields, expected in [({"department": "А"}, 0), ({"department": "Б"}, 1),
                             ({"doc_type": "Инструкция"}, 0), ({"author": "Другой"}, 0),
                             ({"q": "Группа 3"}, 1), ({"batch": "b"}, 0), ({"job": "2"}, 0)]:
        assert analytics.failed_jobs(filters=analytics.parse_filters(fields)) == expected
    wf = workflow.summary(department="Б")
    assert wf["counts"]["review"] == 1
    assert [r["id"] for r in wf["rows"]] == [2]


def test_upload_does_not_touch_an_existing_directory(tmp_path, monkeypatch):
    with core._lock:
        if not Path(core.DB_FILE).exists():
            core.init_db()
        old = tmp_path / "old"
        old.mkdir()
        original = old / "source.pdf"
        original.write_bytes(b"older")
        monkeypatch.setattr(core, "job_dir", lambda jid: str(old))
        bid = core.new_batch_id()
        with pytest.raises(HTTPException) as err:
            main._store_upload(bid, "test.pdf", b"%PDF-new", {}, 1024)
        assert err.value.status_code == 409
        assert original.read_bytes() == b"older" and not core.list_jobs(batch=bid)


def test_batch_summary_is_invalid_after_restart_or_delete(tmp_path, monkeypatch):
    jobs = [{"id": n, "generation": 0, "status": "done", "name": f"document-{n}"} for n in (1, 2, 3)]
    monkeypatch.setattr(core, "BATCHES", str(tmp_path))
    monkeypatch.setattr(core, "list_jobs", lambda **kw: jobs)
    monkeypatch.setattr(batch, "analyze", lambda jobs, st: {"requisites": [], "names": [j["name"] for j in jobs]})
    batch.maybe_finish("test")
    assert "document-1" in batch.load("test")["names"]
    jobs[0].update(generation=1, name="updated")
    assert "document-1" not in batch.load("test")["names"]
    jobs.pop(0)
    assert "updated" not in batch.load("test")["names"]
    jobs.pop()
    assert batch.load("test") is None and not Path(tmp_path, "test.json").exists()
