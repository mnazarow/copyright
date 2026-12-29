"""Текст без координат, неоднозначная вёрстка, служебные символы в Word."""
import time
from unittest.mock import Mock

import httpx
import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from app.pipeline import docx_review as word
from app.pipeline import layout, spell
from app.pipeline.common import Cancelled, PageIndex
from app.pipeline.scripts.scan import large_image


def test_irregular_strips_on_scan():
    assert not large_image([], -1, 0)
    assert large_image([(120, 10, 60, 40), (-60, 0, 110, 70)], 100, 100)


def test_multi_column_cutoff_and_indent():
    rows = [{"x": i * 60, "y": 30, "height": 10} for i in range(40)]
    assert layout._columns(rows) == rows
    assert not layout._new_paragraph(rows[0], {"text": "Монтаж."}, dict(rows[1], text="Осмотр"))


def test_bare_ocr_lines_and_measurement_codes():
    idx = PageIndex({"lines": [{"pdf_page": i, "page_height": 800, "lines": [
        {"block": 0, "text": " "}, {"block": 1, "text": "•"}, {"block": 1, "text": f"Пункт {i}."},
    ]} for i in (1, 2)]})
    assert not layout.check(idx, {}, {"text", "layout"})
    assert not layout._split({"pdf_page": 1}, {"text": "ГОСТ-"}, {"text": "Р"}, 0, set())


@pytest.mark.parametrize("next_text,x", [
    ("1. Раздел", 10), ("основание;", 10), ("продолжение", 10), ("• Другой пункт.", 40)
])
def test_ambiguous_page_ends(next_text, x):
    def page(i, text, left, y):
        return {"pdf_page": i, "page_height": 800, "lines": [
            {"x": left, "y": y, "right": 100, "height": 10, "text": text, "block": i}]}
    idx = PageIndex({"lines": [page(1, "• Проверить", 10, 740), page(2, next_text, x, 40)]})
    assert not layout.check(idx, {}, {"text"})


def test_empty_or_exempt_dictionary(monkeypatch):
    monkeypatch.setattr(spell.shutil, "which", lambda _: "hunspell")
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": [{"text": "Термосифон водо-"}, {"text": "снабжение"}]}]})
    st = {"hunspell_enabled": True, "whitelist": "термосифон"}
    call = Mock(return_value=Mock(returncode=0, stdout="& Термосифон 0 1:", stderr=""))
    monkeypatch.setattr(spell.subprocess, "run", call)
    assert not spell.hunspell(idx, st)
    call.assert_not_called()
    assert not spell.hunspell(idx, dict(st, whitelist=""))
    assert call.call_args.kwargs["input"] == "Термосифон"


def test_external_checker_progress_cancellation_and_bad_replacement(monkeypatch):
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": []}]})
    st = {"lt_enabled": True}
    log = []
    monkeypatch.setattr(httpx, "Client", lambda **kw: httpx_no_network)
    from contextlib import nullcontext
    httpx_no_network = nullcontext()
    with pytest.raises(Cancelled):
        spell.languagetool(idx, st, should_stop=lambda: True)
    clock = iter((0, 31, 32))
    monkeypatch.setattr(time, "time", lambda: next(clock, 32))
    assert not spell.languagetool(idx, st, log.append)
    assert "0 из 1" in log[0] and "32 с" in log[0]
    assert not spell._lt_match({"offset": 0, "length": 1, "replacements": [None]}, "а", None)


def test_hyperlink_empty_and_special_runs():
    doc = Document()
    p = doc.add_paragraph("пуск")
    p.add_run()
    link = OxmlElement("w:hyperlink")
    p._p.append(link)
    r = p.add_run("ка")._r
    link.append(r)
    assert len(word._isolate(p, 0, 6, set())) == 2
    r.append(OxmlElement("w:noBreakHyphen"))
    r.append(OxmlElement("w:footnoteReference"))
    assert word._ptext(p) == "пускка-￼"
    assert word._isolate(p, 6, 7, set()) is None
    assert word._isolate(p, 6, 7, set(), comment=True)
    assert word._isolate(p, 7, 8, set(), comment=True)


def test_indistinguishable_bullets_and_partial_words():
    doc = Document()
    p = doc.add_paragraph("• Пуск. • Пуск.")
    assert word._find([(p, p.text)], "Пуск.", "•") == (p, 2, False)
    assert not word._find([(p, p.text)], " ")
    assert not word._point_target([], ".", "")
    assert not word._point_target([], "Пуск.", "")
    assert not word._point_target([(p, 6, "запуск.", 6)], "пуск.", "")
    assert not word._point_target([(p, 4, "Пуск;", 4)], "Пуск.", "")


def test_comment_placement_requires_addressable_run():
    doc = Document()
    p = doc.add_paragraph("Модель")
    texts = [(p, p.text)]
    assert word._targets(texts, set(), {"src": "Модель", "bad": "иное"}, []) == [(p, 0, 6, None)]
    assert not word._targets(texts, set(), {"src": "Вариант", "bad": "иное"}, [])
    p._p.append(OxmlElement("w:ins"))
    assert not list(word._prepare(doc, [{"src": "\ufffc", "bad": "\ufffc"}]))


def test_nested_conflicts_remain_as_comments_and_deletion_preserves_style():
    doc = Document()
    p = doc.add_paragraph("Мод")
    p.add_run("ель").bold = True
    findings = [{"src": "Модель", "bad": bad, "good": "К", "fix": fix}
                for bad, fix in [("Модель", "К"), ("од", "МКель")]]
    plans = list(word._prepare(doc, findings))
    assert len(plans) == 2 and all(plan[-1] is None for plan in plans)
    ins = OxmlElement("w:ins")
    word._insert_text(ins, word._runs(p), "Моель")
    assert "".join(r.text for r in ins.iter(qn("w:t"))) == "Моель"
    assert ins[-1].find(".//" + qn("w:b")) is not None


def test_compact_list_continues_across_page_boundary():
    idx = PageIndex({"lines": [
        {"pdf_page": i, "page_height": 800, "lines": [
            {"text": text, "x": 60, "right": 140, "y": y, "height": 12, "block": 0}]}
        for i, text, y in [(1, "• Снять кожух.", 710), (2, "• Запустить двигатель.", 80)]
    ]})
    result, = layout.check(idx, {}, {"text"})
    assert result["page"] == 1 and result["rule"] == "list_end"
