"""Как сбои и неполное распознавание влияют на сравнение, копирование и согласование."""
from pathlib import Path

import pytest
import test_storage_regressions as fixtures
import test_web_more_admin as web
import test_web_more_workflow as approvals
from test_backup_consistency import _review
from test_reaudit_compare import body, ending, version
from test_unusual_batches import BID, _job, _page

from app import backup, batch, compare, core, langcmp, reports, workflow

storage = fixtures.storage
client = web.client
actor = approvals.actor


def test_unread_pages_do_not_give_clean_language_check(client):
    a = version(body("Масса 4 кг"), body("Страница 2 из 2"))
    b = version(body("Weight 4 kg"), {"lines": [], "big_image": True})
    query = f"?a={a}&b={b}"
    result = client.get("/api/compare/lang" + query).json()
    assert not result["ok"] and not result["rows"]
    assert result["a"]["unread_pages"] == result["b"]["unread_pages"] == [2]
    html = client.get("/compare/lang" + query).text
    assert "Сверка неполная" in html
    assert "Расхождений в значениях" not in html
    csv = client.get("/compare/lang/export" + query).text
    assert csv.count("страница не прочитана") == 2


def test_recorded_unread_page_with_visible_header_changes_both_comparisons(storage):
    item = ending("Проверить подачу воды.", 2)
    a = version(body("Насос 20 кг"), body(item["src"]), findings=[item])
    b = version(body("Насос 20 кг"), {"lines": [], "head": ["Монтаж насоса"]})
    assert langcmp.compare(a, b)["ok"] is False
    # В слое могут оставаться отдельные подписи. Охват предыдущей проверки хранится в state.
    state = core.load_state(b)
    state.update(report_base="test", meta={}, verify={}, coverage={"checked_pages": 1, "unread_pages": [2], "partial": True})
    core.save_state(b, state)
    result = compare.compare(a, b)
    assert result["unverified"] == [{"old": item}] and not result["fixed"]
    assert langcmp.compare(a, b)["b"]["unread_pages"] == [2]


def test_reloaded_coverage_invalidates_bilingual_cache(storage):
    a, b = [version(body("Насос 20 кг"), body("Монтаж насоса")) for _ in range(2)]
    assert langcmp.compare(a, b)["ok"]
    state = core.load_state(b)
    state.update(report_base="test", meta={}, verify={}, coverage={"checked_pages": 1, "unread_pages": [2], "partial": True})
    core.save_state(b, state)
    assert not langcmp.compare(a, b)["ok"]


@pytest.mark.parametrize("damage", ["changed_text", "lost_page"])
def test_changed_dump_cannot_turn_all_findings_into_fixes(storage, damage):
    jid, folder, state = _review(storage)
    a = version(body("Ширина 200мм"), findings=state["findings"])
    if damage == "changed_text":
        core.write_json_atomic(folder / "dump.json", {"pages_count": 1, "lines": [dict(body("Насос"), pdf_page=1)]})
    else:
        # В старой версии не было контрольных сумм. Число страниц уже сохранялось.
        for key in ("output_sha256", "dump_sha256", "coverage"):
            state.pop(key)
        state["pages"] = 2
        core.save_state(jid, state)
    assert compare.compare(a, jid) is None
    assert langcmp.compare(a, jid) is None


@pytest.mark.parametrize("change", [
    {"checked_pages": True}, {"checked_pages": -1}, {"checked_pages": 0}, {"unread_pages": "1"},
    {"unread_pages": [0]}, {"unread_pages": [3]}, {"unread_pages": [True]}, {"unread_pages": [1, 1]},
    {"unread_pages": [1], "checked_pages": 1, "partial": False},
])
def test_invalid_coverage_cannot_be_approved_or_backed_up(change):
    state = {"pages": 2, "findings": [], "meta": {}, "verify": {}, "report_base": "test",
             "coverage": {"checked_pages": 2, "unread_pages": [], "partial": False, **change}}
    with pytest.raises(reports.Conflict):
        reports.validate_state(state)
    with pytest.raises(ValueError):
        backup._state_outputs(state, 1)
    assert workflow.blockers({"id": 1, "verify_ok": 1}, {"workflow_require_reviewed": False}, state=state)


def test_contradictory_coverage_blocks_approval_before_rebuild(actor, storage):
    jid, folder, state = _review(storage)
    state["findings"][0]["status"] = "accepted"
    state["coverage"].update(checked_pages=1, unread_pages=[1], partial=True)
    core.save_state(jid, state)
    before = core.get_job(jid)
    original = (folder / "state.json").read_bytes()
    with pytest.raises(ValueError):
        workflow.act(actor, jid, "approve")
    assert core.get_job(jid) == before and original == (folder / "state.json").read_bytes()


def test_page_labels_do_not_make_unrelated_scans_look_like_versions(storage):
    jobs = [_job(name, _page("Страница 1 из 2"), _page(name)) for name in ("Монтаж", "Продажи")]
    assert not batch.analyze(jobs, {})["groups"]


def test_new_dump_invalidates_cached_group(storage):
    _, b = [_job(name, _page("Монтаж насоса")) for name in ("Насос", "Арматура")]
    assert batch.load(BID)["groups"]
    path = Path(core.job_dir(b["id"])) / "dump.json"
    core.write_json_atomic(path, {"lines": [dict(_page("Монтаж крана"), pdf_page=1)]})
    assert not batch.load(BID)["groups"]


def test_unread_page_does_not_take_the_match_of_a_repeated_finding(storage):
    first, second = [ending("Проверить подачу воды.", n) for n in (1, 2)]
    content = body(first["src"])
    a = version(content, content, findings=[first, second])
    b = version({"lines": [], "big_image": True}, content, findings=[second])
    result = compare.compare(a, b)
    assert result["remain"] == [{"old": second, "new": second}]
    assert result["unverified"] == [{"old": first}]
    assert result["hidden"] == result["fixed"] == []


def test_broken_scan_geometry_does_not_break_batch_page(storage):
    _job("Насос", {"lines": [{"text": "Насос", "y": "верх"}], "page_height": 100})
    _job("Арматура", _page("Насос"))
    assert batch.load(BID) is None


def test_confirmed_ocr_text_in_margins_is_not_discarded_as_title(storage):
    headings = ["Установка насоса", "Отключение питания"]
    page = {"lines": [{"text": s, "y": y, "height": 12} for s, y in zip(headings, [14, 36])],
            "ocr": True, "big_image": True, "page_height": 800}
    a, b = version(page), version(body(" ".join(headings)))
    assert compare.compare(a, b)["changed_pages"] == []
    languages = langcmp.compare(a, b)
    assert languages["ok"] and not languages["a"]["unread_pages"]
