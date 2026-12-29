"""Проверка адреса правки от совпадения в строке до рецензии Word и JSX."""
import shutil
import zipfile
from xml.etree import ElementTree as ET

import pytest
from conftest import make_pdf
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from test_pipeline_regressions import _jsx, _word

from app.pipeline import autofix, docx_review, edits, run
from app.pipeline.common import PageIndex
from app.settings_schema import DEFAULTS


def _index(text):
    row = {"text": text, "x": 60, "y": 95, "right": 510, "height": 13}
    return PageIndex({"lines": [{"pdf_page": 1, "lines": [row]}]})


def _findings(text, threshold=5):
    hits = autofix.typography(_index(text), DEFAULTS)
    findings, _ = autofix.build_findings(hits, threshold)
    return autofix.dedupe(findings)


@pytest.mark.parametrize("prefix", [
    "ГОСТ 10-20 и трубы диаметром ",
    "Согласно ГОСТ Р 10-20 диаметр равен ",
    "Согласно ГОСТ Р ИСО 10-20 диаметр равен ",
    "  Паспорт ТУ РФ 10-20, для труб диаметром ",
    "ГОСТ 10-20 разработан специально для монтажа и поставки оборудования в здания с трубами диаметром ",
])
def test_match_position_survives_window_and_both_exports(tmp_path, prefix):
    src = prefix + "10-20 мм."
    target = prefix + "10–20 мм."
    f, = _findings(src)
    op, = edits.plan(f)
    assert f["anchor"] == [60, 95, 510, 108]
    assert src.index(f["src"]) + op["start"] == len(prefix)
    assert _word(tmp_path, src, [f]) == ((1, 1, 0), target)
    if shutil.which("node"):
        assert _jsx(tmp_path, src, [f]) == target


def test_report_colors_the_range_not_the_standard(tmp_path):
    src = "ГОСТ 10-20 и трубы диаметром 10-20 мм."
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=[src])
    settings = dict(DEFAULTS, mode="rules", hunspell_enabled=False, lt_enabled=False,
                    products_enabled=False, report_formats=["docx"])
    state = run.process(str(tmp_path), "Размер", settings, lambda _: None, lambda *_: None)
    assert state["verify"]["ok"]
    doc = Document(tmp_path / state["verify"]["files"]["docx"])
    cells = doc.tables[0].rows[1].cells
    for cell, marker in [(cells[3], "10-20"), (cells[4], "10–20")]:
        runs = cell.paragraphs[0].runs
        assert "ГОСТ 10-20" in "".join(r.text for r in runs if not r.bold)
        assert marker in "".join(r.text for r in runs if r.bold)


@pytest.mark.parametrize("src,target,n,threshold", [
    ("Размеры 20мм, 120мм, 25мм.", "Размеры 20 мм, 120 мм, 25 мм.", 3, 5),
    ("Размеры 20мм, 120мм, 25мм.", "Размеры 20 мм, 120 мм, 25 мм.", 3, 3),
    ("Размеры 120мм, 20мм, 25мм.", "Размеры 120 мм, 20 мм, 25 мм.", 3, 5),
    ("Размеры 20мм, 20мм, 20мм.", "Размеры 20 мм, 20 мм, 20 мм.", 3, 5),
    ("V=12000кг, P=12000кг", "V = 12 000 кг, P = 12 000 кг", 2, 5),
    ("Размеры 20x30мм, 21х40мм", "Размеры 20 × 30 мм, 21 × 40 мм", 2, 5),
    ("ГОСТ 10-20, труба 10-20 мм и бак 10-20 л", "ГОСТ 10-20, труба 10–20 мм и бак 10–20 л", 2, 5),
])
def test_repeated_tokens_and_overlaps(tmp_path, src, target, n, threshold):
    f, = _findings(src, threshold)
    if threshold == 3:
        assert f["systemic"] == 3
    assert edits.apply(src, edits.plan(f)) == f["fix"] == target
    assert _word(tmp_path, src, [f]) == ((n, n, 0), target)
    if shutil.which("node"):
        assert _jsx(tmp_path, src, [f]) == target


def test_glossary_substring_is_not_a_separate_word():
    src = "Водонасос и насос"
    hits = autofix.house(_index(src), {"glossary": "агрегат: насос"})
    f, = autofix.dedupe(autofix.build_findings(hits, 5)[0])
    assert edits.apply(src, edits.plan(f)) == "Водонасос и агрегат"


def _field_char(p, kind):
    marker = OxmlElement("w:fldChar")
    marker.set(qn("w:fldCharType"), kind)
    p.add_run()._r.append(marker)


def _field(p, result, simple=False, nested=False):
    if simple:
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), " = 10 + 10 ")
        field.append(p.add_run(result)._r)
        p._p.append(field)
        return
    _field_char(p, "begin")
    formula = OxmlElement("w:instrText")
    formula.text = " = 10 + 10 "
    p.add_run()._r.append(formula)
    _field_char(p, "separate")
    if nested:
        _field(p, "")
    p.add_run(result)
    _field_char(p, "end")


def _review(tmp_path, doc, findings, expected):
    src = tmp_path / "source.docx"
    out = tmp_path / "review.docx"
    doc.save(src)
    before = src.read_bytes()
    assert docx_review.review(src, findings, out) == expected
    assert src.read_bytes() == before
    with zipfile.ZipFile(out) as z:
        return ET.fromstring(z.read("word/document.xml"))


@pytest.mark.parametrize("simple,nested,inside", [
    (False, False, "20"), (True, False, "20"), (False, True, "20"),
    (False, False, "20мм"), (True, False, "20мм"),
])
def test_word_fields_are_annotated_without_changing_results(tmp_path, simple, nested, inside):
    doc = Document()
    p = doc.add_paragraph("Длина ")
    _field(p, inside, simple, nested)
    if inside == "20":
        p.add_run("мм")
    xml = _review(tmp_path, doc, _findings("Длина 20мм"), (1, 0, 0))
    assert not list(xml.iter(qn("w:ins"))) and not list(xml.iter(qn("w:del")))
    assert "".join(t.text or "" for t in xml.iter(qn("w:t"))) == "Длина 20мм"
    tags = [e.tag for e in xml.iter()]
    fields = [i for i, tag in enumerate(tags) if tag in (qn("w:fldSimple"), qn("w:fldChar"))]
    assert tags.index(qn("w:commentRangeStart")) < min(fields)
    assert tags.index(qn("w:commentRangeEnd")) > max(fields)


@pytest.mark.parametrize("simple", [False, True])
def test_no_replacement_across_empty_field(tmp_path, simple):
    doc = Document()
    p = doc.add_paragraph("Длина 20")
    _field(p, "", simple)
    p.add_run("мм")
    _review(tmp_path, doc, _findings("Длина 20мм"), (1, 0, 0))


def test_word_can_still_change_plain_text_after_field(tmp_path):
    doc = Document()
    p = doc.add_paragraph("Длина ")
    _field(p, "20")
    p.add_run(" мм, ширина 40мм")
    xml = _review(tmp_path, doc, _findings("Длина 20 мм, ширина 40мм"), (1, 1, 0))
    assert "".join(t.text or "" for t in xml.iter(qn("w:t"))) == "Длина 20 мм, ширина 40 мм"
