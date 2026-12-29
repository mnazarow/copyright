"""Нет текста или совпадают только последние два слова пункта списка."""
from pathlib import Path

import pytest
import test_storage_regressions as fixtures
import test_web_more_admin as web
from test_storage_regressions import job

from app import compare, core, langcmp

storage = fixtures.storage
client = web.client


def version(*pages, findings=()):
    jid = job()
    content = [dict(page, pdf_page=i) for i, page in enumerate(pages, 1)]
    core.write_json_atomic(Path(core.job_dir(jid), "dump.json"), {"lines": content})
    core.save_state(jid, {"pages": len(content), "findings": list(findings)})
    core.update_job(jid, pages=len(content))
    return jid


def body(text):
    return {"lines": [{"text": text}]}


def ending(src, page=1):
    return {"page": page, "type": "Пунктуация", "rule": "list_end", "bad": "подачу воды.",
            "good": "подачу воды;", "src": src, "note": "Промежуточный пункт"}


@pytest.mark.parametrize("empty", [
    {"lines": [], "foot": ["1"]},
    body("Страница 1 из 1"),
    {"lines": [], "head": ["Каталог насосов"], "big_image": True},
    {"lines": [{"text": "1", "y": 760}], "page_height": 800},
    {"lines": [{"text": "стр. 1", "y": 760}], "ocr": True},
])
def test_footer_does_not_prove_correction(storage, empty):
    item = ending("Проверить подачу воды.")
    a = version(body(item["src"]), findings=[item])
    b = version(empty)
    assert compare.compare(a, b) is None
    assert langcmp.compare(a, b) is None


def test_unread_page_keeps_finding_for_review_in_api_and_csv(client):
    item = ending("Проверить подачу воды.", 2)
    intro = body("Инструкция по монтажу")
    a = version(intro, body(item["src"]), findings=[item])
    b = version(intro, {"lines": [], "big_image": True, "foot": ["Страница 2 из 2"]})
    query = f"?a={a}&b={b}"
    result = client.get("/api/compare" + query).json()
    assert result["fixed"] == result["hidden"] == 0 and result["unverified"] == 1
    assert result["details"][1][:2] == ["не проверено, страница не прочитана", 2]
    assert "не проверено" in client.get("/compare/export" + query).text
    assert "Не проверено (1)" in client.get("/compare" + query).text


@pytest.mark.parametrize("keep", [True, False])
def test_list_end_uses_entire_quote_not_shared_suffix(storage, keep):
    first = ending("Проверить подачу воды.")
    second = ending("Перекрыть подачу воды.")
    a = version(body(first["src"] + " " + second["src"]), findings=[first, second])
    b = version(body("Проверить подачу воды; " + second["src"]), findings=[second] if keep else [])
    result = compare.compare(a, b)
    assert result["fixed"] == [{"old": first}]
    assert result["remain"] == ([{"old": second, "new": second}] if keep else [])
    assert result["hidden"] == ([] if keep else [{"old": second}])
    assert result["fixed_pct"] == 50
