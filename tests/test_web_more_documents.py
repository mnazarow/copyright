"""Сравнение версий, языковые варианты и поврежденные отчеты."""
import io
import json
import threading
import zipfile
from pathlib import Path

import pytest
import test_storage_regressions as fixtures
from conftest import make_pdf
from test_backup_consistency import _review
from test_storage_regressions import job

from app import compare, core, langcmp, reports
from app.pipeline import common, run

storage = fixtures.storage


def test_missing_comparison_data(storage):
    assert compare.compare(999, 998) is None
    assert langcmp.compare(999, 998) is None
    a, b = job(), job()
    assert compare.page_texts(a) == []
    assert langcmp.compare(a, b) is None
    Path(core.job_dir(b), "state.json").unlink()
    assert compare.compare(a, b) is None
    assert compare.default_pair(a) == (a, b)
    core.update_job(b, status="failed")
    assert compare.default_pair(a) == (None, a)


def test_comparison_preserves_hidden_finding_and_ignores_unchanged_pages(storage):
    a, b = job(), job()
    f = {"id": 1, "page": 1, "type": "Орфография", "rule": "spell", "bad": "нассос", "good": "насос", "note": "Лишняя буква"}
    core.save_state(a, {"findings": [f]})
    for jid in (a, b):
        core.write_json_atomic(Path(core.job_dir(jid), "dump.json"),
                               {"lines": [{"pdf_page": 1, "lines": [{"text": "Нассос 500 Вт"}]}]})
    result = compare.compare(a, b)
    assert result["changed_pages"] == result["fixed"] == []
    assert result["hidden"] == [{"old": f}]
    assert compare.rows_csv(result)[1] == ["нет в отчете, фрагмент остался", 1, "", "Орфография",
                                          "нассос", "насос", "Лишняя буква"]
    assert compare.safe_name("Каталог № 2.pdf") == "Каталог_2.pdf"


def test_similarity_boundaries():
    assert compare.similarity("", "новая страница") == 0
    assert compare.similarity("слово " * 3100, "слово " * 3000) == 1
    assert compare.similarity("слово " * 6100, "другое") == 0


def test_deleted_page_preview_and_size_limit(storage, monkeypatch):
    a, b = job(), job()
    assert compare.page_diff_png(a, 999, 1, "a") is None
    for jid, pages in [(a, 2), (b, 1)]:
        make_pdf(str(Path(core.job_dir(jid), "source.pdf")), pages=pages, lines=["Размер"])
    picture, deletions = compare.page_diff_png(a, b, 2, "a")
    assert picture.startswith(b"\x89PNG") and deletions > 0
    monkeypatch.setattr(common, "MAX_PIXELS", 1)
    assert compare.page_diff_png(a, b, 1, "b") is None


def test_bilingual_suppressed_tokens_and_overflow():
    assert langcmp._blank("ABCDEFG", [(0, 4), (1, 2), (3, 6)]) == "      G"
    assert langcmp.extract("0 и 1 spl-320 " + "9" * 500 + " кг", "ru") == ({}, {}, {})
    assert langcmp._fmt("24.6", "ru") == "24,6"
    assert langcmp._fmt("EVR32", "ru") == "EVR32"


def test_bilingual_sign_of_zero():
    assert langcmp.extract("−0 °С", "ru") == langcmp.extract("0 °C", "en")


def test_legacy_docx_requires_nonempty_document():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as f:
        f.writestr("[Content_Types].xml", "types")
        f.writestr("word/document.xml", "")
    with pytest.raises(reports.Conflict, match="Word"):
        reports.check_export(buffer, "docx_review", None)


@pytest.mark.parametrize("pages", [[], [{"pdf_page": 2, "lines": []}], [{"pdf_page": 1, "lines": []}]])
def test_legacy_dump_lost_page_or_text(pages):
    with pytest.raises(reports.Conflict, match="dump.json"):
        reports.check_dump(io.StringIO(json.dumps({"lines": pages, "pages_count": len(pages)})), (None, 1, set(), []))


def test_unavailable_or_incomplete_state(storage, monkeypatch):
    jid = job()
    with pytest.raises(reports.Conflict, match="неполное"):
        reports.load_checked(jid)
    row = core.get_job(jid)
    with pytest.raises(reports.Conflict, match="не готово"):
        reports.check(dict(row, status="queued"))
    with pytest.raises(reports.Conflict, match="еще не готов"):
        reports.current(dict(row, status="failed"))
    with pytest.raises(reports.Conflict, match="недоступен"):
        reports.rebuild(dict(row, wf_state="signed"), core.load_state(jid))
    paused = threading.Event()
    paused.set()
    monkeypatch.setattr(core, "PAUSED", paused)
    with pytest.raises(reports.Conflict, match="Восстановление"):
        reports.current(dict(row, revision=1))


def test_approval_and_rebuild_require_all_files(storage, monkeypatch):
    jid, folder, state = _review(storage)
    row = core.get_job(jid)
    with pytest.raises(reports.Conflict, match="суммы"):
        reports.validate_state(dict(state, output_sha256={}))
    with pytest.raises(reports.Conflict, match="исходного документа"):
        reports.approval_parts(row, dict(state, source_sha256=""))
    with pytest.raises(reports.Conflict, match="не собран"):
        reports.approval_parts(row, dict(state, verify={"files": {}}))
    (folder / state["verify"]["files"]["docx"]).unlink()
    with pytest.raises(reports.Conflict, match="Не все файлы"):
        reports.fingerprint(row, state)
    monkeypatch.setattr(run, "build_report", lambda *_: {"error": "конвертация прервана"})
    with pytest.raises(reports.Conflict, match="конвертация прервана"):
        reports.rebuild(row, state, new_revision=True)
    assert reports.dirty(core.get_job(jid))


def test_summary_unchanged_then_reset(storage):
    jid, _, state = _review(storage)
    row = core.get_job(jid)
    state["summary_edited"] = True
    state["meta"]["summary"] = "Согласовано вручную"
    reports.rebuild(row, state, "  Согласовано вручную  ")
    assert core.load_state(jid)["summary_edited"] is True
    reports.rebuild(row, state, " ")
    assert core.load_state(jid)["summary_edited"] is False


@pytest.mark.parametrize("damage", ["missing", "empty", "malformed", "restarted"])
def test_comparison_requires_two_ready_versions_with_text(storage, damage):
    first, second = job(), job()
    core.save_state(first, {"findings": [{"rule": "spell", "bad": "ошипка", "good": "ошибка", "page": 1}]})
    for jid in first, second:
        core.write_json_atomic(Path(core.job_dir(jid), "dump.json"),
                               {"lines": [{"pdf_page": 1, "lines": [{"text": "ошипка 5 кг"}]}]})
    path = Path(core.job_dir(second), "dump.json")
    if damage == "missing":
        path.unlink()
    elif damage == "empty":
        core.write_json_atomic(path, {"lines": [{"pdf_page": 1, "lines": []}]})
    elif damage == "malformed":
        path.write_text('{"lines": null}')
    else:
        core.update_job(second, status="running")
    assert compare.compare(first, second) is None
    assert langcmp.compare(first, second) is None


@pytest.mark.parametrize("same_length", [True, False])
def test_comparison_preserves_page_numbers_with_gaps(storage, same_length):
    first, second = job(), job()
    pages = [
        {"lines": [], "head": ["Каталог насосов"]},
        {"lines": []},
        {"lines": [{"text": "Масса\t1\u202f200\u00a0кг"}]},
        {"lines": [{"text": "Рабочее давление 2 бар"}]},
    ]
    other = [
        pages[0], pages[1],
        {"lines": [{"text": "Масса 1 200 кг"}]},
        {"lines": [], "big_image": True},
    ]
    if not same_length:
        other.pop()
    for jid, content in [(first, pages), (second, other)]:
        data = {"pages_count": len(content), "lines": [dict(page, pdf_page=n) for n, page in enumerate(content, 1)]}
        core.write_json_atomic(Path(core.job_dir(jid), "dump.json"), data)
        core.update_job(jid, pages=len(content))
    result = compare.compare(first, second)
    assert result["changed_pages"] == [{"page": 3, "similarity": 100}, {"page": 4, "similarity": 0}]
    languages = langcmp.compare(first, second)
    assert languages["by_page"] == same_length
    row, = languages["rows"]
    assert row["page"] == (4 if same_length else 0)
    assert row["only_a"] == ["2 бар"] and not row["only_b"]
