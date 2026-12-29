"""Одинаковая пунктуация, адреса и оформление в исходном макете и рецензии."""
import shutil
import zipfile
from xml.etree import ElementTree as ET

import pytest
from docx import Document
from docx.oxml.ns import qn
from test_pipeline_regressions import _jsx, _word

from app.pipeline import autofix, docx_review, edits, indesign, layout, run
from app.pipeline.common import PageIndex
from app.settings_schema import DEFAULTS


def _find(*lines):
    rows = [{"text": text, "block": 0, "line": n, "y": n * 10} for n, text in enumerate(lines)]
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": rows}]})
    hits = autofix.typography(idx, DEFAULTS) + layout.check(idx, DEFAULTS, {"text"})
    findings = autofix.dedupe(autofix.build_findings(hits, 5)[0])
    return run.report_findings({"findings": findings}, DEFAULTS)


def _both(path, text, findings, expected, changes):
    (_, count, _), result = _word(path, text, findings)
    assert (count, result) == (changes, expected)
    if shutil.which("node"):
        assert _jsx(path, text, findings) == expected


@pytest.mark.parametrize("item,other", [
    ("Установить ёмкость.", "Установить емкость."),
    ("Установить\u00a0бак.", "Установить бак."),
    ("Установить бак.", "Установить бак."),
    ("Установить бак. Проверить ёмкость.", "Установить бак. Проверить емкость."),
])
def test_only_the_list_punctuation_changes(tmp_path, item, other):
    f, = _find("• " + item, "• Проверить крепления.", other)
    assert f["source_quote"] == item
    assert "ё" not in f["src"] and "ё" not in f["fix"]
    assert edits.for_export(f)[1] == [{"start": len(item) - 1, "old": ".", "new": ";"}]
    text = other + " | • " + item + " | • Проверить крепления."
    expected = other + " | • " + item[:-1] + "; | • Проверить крепления."
    _both(tmp_path, text, [f], expected, 1)
    note = indesign.items([f])[0]["note"]
    assert ";." not in note and item[:-1] + ";" in note


def test_ambiguous_bullets_and_old_normalized_report_do_not_change_text(tmp_path):
    f, = _find("• Установить бак.", "• Промыть трубы.")
    text = "• Установить бак. | • Установить бак."
    _both(tmp_path, text, [f], text, 0)
    f.pop("source_quote")
    f.pop("marker")
    text = "• Установить\u00a0бак. Установить бак."
    _both(tmp_path, text, [f], text, 0)


def test_two_word_runs_are_not_rewritten_for_semicolon(tmp_path):
    doc = Document()
    a = doc.add_paragraph("• Проверить объем 5 м")
    a.add_run("3").font.superscript = True
    a.add_run(".")
    b = doc.add_paragraph("• Подготовить ")
    b.add_run("бак").bold = True
    b.add_run(".")
    doc.add_paragraph("• Проверить крепления.")
    fs = _find(*(p.text for p in doc.paragraphs))
    doc.save(tmp_path / "source.docx")
    before = (tmp_path / "source.docx").read_bytes()
    assert docx_review.review(tmp_path / "source.docx", fs, tmp_path / "review.docx") == (2, 2, 0)
    assert (tmp_path / "source.docx").read_bytes() == before
    with zipfile.ZipFile(tmp_path / "review.docx") as z:
        xml = ET.fromstring(z.read("word/document.xml"))
        assert [r.text for r in xml.iter(qn("w:delText"))] == [".", "."]
        assert [r.text for ins in xml.iter(qn("w:ins")) for r in ins.iter(qn("w:t"))] == [";", ";"]
        assert ";." not in z.read("word/comments.xml").decode()
    reviewed = Document(tmp_path / "review.docx")
    assert any(r.text == "3" and r.font.superscript for r in reviewed.paragraphs[0].runs)
    assert any(r.text == "бак" and r.bold for r in reviewed.paragraphs[1].runs)


def test_style_of_unit_in_word_is_preserved_when_inserting_gap(tmp_path):
    doc = Document()
    p = doc.add_paragraph("Длина 20")
    p.add_run("мм").bold = True
    fs = _find(p.text)
    doc.save(tmp_path / "source.docx")
    assert docx_review.review(tmp_path / "source.docx", fs, tmp_path / "review.docx") == (1, 1, 0)
    with zipfile.ZipFile(tmp_path / "review.docx") as z:
        xml = ET.fromstring(z.read("word/document.xml"))
    ins, = xml.iter(qn("w:ins"))
    assert "".join(t.text for t in ins.iter(qn("w:t"))) == "20\u00a0мм"
    bold = "".join(r.findtext(qn("w:t")) for r in ins if r.find(".//" + qn("w:b")) is not None)
    assert bold.strip() == "мм"


@pytest.mark.parametrize("src,expected", [
    ("• Выдержать давление 10бар.", "• Выдержать давление 10\u00a0бар;"),
    ("Для бака на 20л и бака на 40л есть запас воды у входа в здание и во дворе.",
     "Для бака на 20\u00a0л и бака на 40\u00a0л есть запас воды у входа в здание и во дворе."),
])
def test_intersecting_quotes_have_independent_targets(tmp_path, src, expected):
    fs = _find(src, "• Подключить воду.")
    assert len(fs) == 2
    for order in (fs, fs[::-1]):
        _both(tmp_path, src, order, expected, 2)


def test_really_intersecting_targets_are_left_for_review(tmp_path):
    fs = [{"type": "Орфография", "src": "abc", "bad": "ab", "good": "xy", "fix": "xyc"},
          {"type": "Орфография", "src": "abc", "bad": "bc", "good": "zx", "fix": "azx"}]
    _both(tmp_path, "abc", fs, "abc", 0)


def test_export_preserves_yo_in_context_and_replacement(tmp_path):
    text = 'Фраза "в ёмкости" приведена ниже.'
    fs = _find(text)
    _both(tmp_path, text, fs, 'Фраза «в ёмкости» приведена ниже.', 1)


@pytest.mark.parametrize("reverse", [False, True])
def test_ocr_and_text_duplicates_are_manual_in_both_orders(tmp_path, reverse):
    f, = _find("• Установить бак.", "• Включить питание.")
    scan = dict(f, page=2, manual=True)
    merged, = autofix.dedupe([scan, f] if reverse else [f, scan])
    assert merged["manual"] and not edits.plan(merged)
    _both(tmp_path, "• Установить бак.", [merged], "• Установить бак.", 0)
