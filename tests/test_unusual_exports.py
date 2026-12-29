"""Повторная рецензия, автоматическая нумерация, таблицы и неразрывные символы."""
import csv
import shutil
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import openpyxl
import pymupdf
import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml.ns import qn
from docx.shared import Pt
from test_document_edits import _find
from test_export_matching import _accepted, _review
from test_pipeline_regressions import _jsx, _process, _rules
from test_v16 import run_jsx

from app.pipeline import edits, exports, indesign, office


@pytest.mark.parametrize("style,first,second", [
    ("List Number", "1.", "2."), ("List Bullet", "\uf0b7", "\uf0b7"),
    ("inherited", "1.", "2."), ("direct", "1.", "2."),
])
@pytest.mark.parametrize("prose", ["См. рисунок 11.", "См. раздел 1. Установить бак.", "Установить бак."])
def test_automatic_word_list_beats_unrelated_reference(tmp_path, style, first, second, prose):
    doc = Document()
    if style == "inherited":
        doc.styles.add_style(style, WD_STYLE_TYPE.PARAGRAPH).base_style = doc.styles["List Number"]
    for text in ["Установить бак.", "Снять крышку."]:
        p = doc.add_paragraph(text)
        if style == "direct":
            p._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 5
        else:
            p.style = style
    doc.add_paragraph(prose)
    findings = _find(first + " Установить бак.", second + " Снять крышку.")
    status, root = _review(tmp_path, doc, findings)
    assert status == (1, 1, 0)
    assert _accepted(root) == ["Установить бак;", "Снять крышку.", prose]


def test_direct_numbering_can_cancel_inherited_style(tmp_path):
    doc = Document()
    p = doc.add_paragraph("Установить бак.", style="List Number")
    p._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0
    doc.add_paragraph("Установить бак.", style="List Number")
    doc.add_paragraph("Снять крышку.", style="List Number")
    status, root = _review(tmp_path, doc, _find("1. Установить бак.", "2. Снять крышку."))
    assert status == (1, 1, 0)
    assert _accepted(root) == ["Установить бак.", "Установить бак;", "Снять крышку."]


@pytest.mark.parametrize("style,first,second", [("List Number", "1.", "2."), ("List Bullet", "•", "•")])
def test_automatic_list_after_unit_and_punctuation_changes(tmp_path, style, first, second):
    lines = ["Поставить бак 5 л;", "Проверить давление.", "Поставить бак 5л."]
    fs = _find(first + " Поставить бак 5л.", second + " Проверить давление.")
    point, = [f for f in fs if f["rule"] == "list_end"]
    doc = Document()
    for i, line in enumerate(lines):
        doc.add_paragraph(line, style=style if i < 2 else None)
    status, root = _review(tmp_path, doc, [point])
    assert status[1] == 0 and _accepted(root) == lines
    if shutil.which("node"):
        original = "\r".join(lines)
        assert _jsx(tmp_path, original, [point]) == original


@pytest.mark.parametrize("item,other", [
    ("• Установить бак;", "• Установить бак."),
    ("1. Установить бак;", "См. раздел 1. Установить бак."),
    ("а) Установить бак;", "См. пункт а) Установить бак."),
    ("• Уста\u00adновить  бак;", "• Установить бак."),
])
def test_completed_item_must_not_move_change_to_last_point(tmp_path, item, other):
    marker = item.split()[0]
    second = {"1.": "2.", "а)": "б)"}.get(marker, "•")
    f, = _find(marker + " Установить бак.", second + " Снять крышку.")
    lines = [item, second + " Снять крышку;", other]
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    status, root = _review(tmp_path, doc, [f])
    assert status[1] == 0 and _accepted(root) == lines
    if shutil.which("node"):
        text = "\r".join(lines)
        assert _jsx(tmp_path, text, [f]) == text


@pytest.mark.parametrize("marker,second", [("1.", "2."), ("а)", "б)")])
def test_reference_inside_sentence_is_not_a_list_marker(tmp_path, marker, second):
    lines = ["См. пункт " + marker + " Установить бак.", marker + " Установить бак.", second + " Наполнить бак."]
    expected = [lines[0], lines[1][:-1] + ";", lines[2]]
    f, = _find(*lines[1:])
    doc = Document()
    doc.add_paragraph("\n".join(lines))
    status, root = _review(tmp_path, doc, [f])
    assert status == (1, 1, 0) and _accepted(root) == ["".join(expected)]
    assert len(list(root.iter(qn("w:br")))) == 2
    if shutil.which("node"):
        assert _jsx(tmp_path, "\r".join(lines), [f]) == "\r".join(expected)
        assert _jsx(tmp_path, "\r".join(expected), [f]) == "\r".join(expected)


@pytest.mark.skipif(not office.soffice(), reason="Нужен LibreOffice")
def test_rendered_numbering_round_trip(tmp_path):
    doc = Document()
    doc.add_paragraph("Порядок действий:")
    for text in ("Установить бак.", "Снять заглушку.", "Проверить давление."):
        p = doc.add_paragraph(text, style="List Number")
        p.paragraph_format.line_spacing = Pt(15)
        p.paragraph_format.space_after = Pt(0)
    doc.add_paragraph("См. рисунок 11.")
    doc.save(tmp_path / "source.docx")
    st = _rules(report_formats=["docx", "docx_review", "pdf_annot"], _source_name="source.docx")
    state = _process(tmp_path, st)
    assert state["verify"]["ok"]
    assert [f["marker"] for f in state["findings"] if f["rule"] == "list_end"] == ["1.", "2."]
    files = state["verify"]["files"]
    with ZipFile(tmp_path / files["docx_review"]) as z:
        root = ET.fromstring(z.read("word/document.xml"))
        assert _accepted(root)[1:] == ["Установить бак;", "Снять заглушку;", "Проверить давление.", "См. рисунок 11."]
    with pymupdf.open(tmp_path / files["pdf_annot"]) as pdf:
        p = pdf[0]
        y = [a.rect.y0 for a in p.annots() if a.type[1] == "Highlight"]
        assert len(y) == 2 and max(y) < p.search_for("Проверить")[0].y0


def test_merged_word_cells_and_nested_table_processed_once(tmp_path):
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    merged = table.cell(0, 0).merge(table.cell(1, 0))
    merged.text = "Ширина 20мм."
    nested = table.cell(1, 1).add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "Высота 40мм."
    findings = _find(merged.text, nested.cell(0, 0).text)
    status, root = _review(tmp_path, doc, findings)
    assert status == (2, 2, 0)
    assert [s for s in _accepted(root) if s] == ["Ширина 20 мм.", "Высота 40 мм."]


@pytest.mark.skipif(not shutil.which("node"), reason="Нужен Node.js")
def test_jsx_emoji_offsets_and_separate_stories(tmp_path):
    lines = ["🔧 Длина 20мм, ширина 40мм.", "🚰 Емкость 5л."]
    findings = _find(*lines)
    assert len(findings) == 2
    for f in findings:
        f["status"] = "accepted" if "Длина" in f["src"] else "new"
    js, n = indesign.build(findings, "Схема 🔧", 7, accepted_only=True)
    assert n == 2 and js.isascii()
    result = run_jsx(js, [{"text": s} for s in lines], [True, False, True, True], tmp_path)
    assert result["stories"] == ["🔧 Длина 20 мм, ширина 40 мм.", lines[1]]
    assert len(result["notes"]) == len(result["conditions"]) == 2


@pytest.mark.parametrize("bad", [None, "20мм", {}, [], [{"start": 0, "old": "20", "new": "30"}]])
def test_unverified_edits_never_apply_different_fix(bad):
    f = {"type": "Типографика", "src": "20мм", "fix": "20 мм", "edits": bad}
    assert edits.plan(f) == []


@pytest.mark.parametrize("empty", [True, False])
def test_csv_xlsx_agree_on_empty_reports_and_irregular_text(tmp_path, empty):
    f = {"page": 7, "clause": "раздел 4", "type": "Текст", "src": '🔧 "бак";\n20мм',
         "fix": "20\xa0мм", "note": "\x01=1+1"}
    rows = [] if empty else [f]
    exports.to_csv(rows, tmp_path / "export.csv")
    exports.to_xlsx(rows, {"header_lines": ["@проект"], "summary": "Итог 🔧"}, tmp_path / "export.xlsx")
    with (tmp_path / "export.csv").open(encoding="utf-8-sig", newline="") as stream:
        csv_rows = list(csv.reader(stream, delimiter=";"))
    book = openpyxl.load_workbook(tmp_path / "export.xlsx")
    try:
        sheet = book["Замечания"]
        assert bool(sheet.tables) == bool(rows) and sheet.freeze_panes == "A2"
        assert csv_rows == [[str(x) for x in r] for r in sheet.values]
        assert csv_rows[0] == exports.COLS and len(csv_rows) == len(rows) + 1
        assert book["Документ"]["A1"].value == "'@проект"
        if rows:
            assert csv_rows[1][3:] == [f["src"], f["fix"], "'=1+1"]
            assert sheet["F2"].data_type == "s"
    finally:
        book.close()
