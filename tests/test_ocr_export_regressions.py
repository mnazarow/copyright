"""Сверка фрагментов с измененным оригиналом и защита нераспознанных объектов."""
import csv
import shutil

import openpyxl
import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from test_document_edits import _both, _find
from test_export_matching import _accepted, _review
from test_pipeline_regressions import _jsx

from app.pipeline import exports


@pytest.mark.parametrize("status", ["new", "accepted"])
def test_scan_requires_review_even_without_redundant_manual_flag(tmp_path, status):
    text = "Питание 100В."
    f, = _find(text)
    _both(tmp_path, text, [dict(f, ocr=True, status=status)], text, 0)


@pytest.mark.parametrize("text", ["A20мм", "120мм", "20мм2", "20ммоль", "Ширина 20мм."])
def test_whole_source_should_not_match_inside_another_token(tmp_path, text):
    f, = _find("20мм")
    ok = text.startswith("Ширина")
    _both(tmp_path, text, [f], "Ширина 20 мм." if ok else text, int(ok))


@pytest.mark.parametrize("current", ["Код 5.6.", "Код 5...", "Код 5."])
def test_reworded_list_point_has_to_end_at_actual_sign(tmp_path, current):
    f, = _find("1. Код 5.", "2. Проверить паспорт.")
    f.update(edited=True, bad="Код 5.", good="Марка 5;", fix="Марка 5;")
    del f["edits"]
    ok = current == "Код 5."
    text = "1. " + current
    _both(tmp_path, text, [f], "1. Марка 5;" if ok else text, int(ok))


@pytest.mark.parametrize("marker", ["11.", "См. пункт 1.", "2.", "1."])
def test_long_list_marker_cannot_be_the_suffix_of_another_number(tmp_path, marker):
    words = "Установить бак на плоскую горизонтальную площадку рядом с местом для подключения трубопровода."
    f, = _find("1. " + words, "2. Снять крышку.")
    assert len(f["src"].split()) == 10
    text = marker + " " + words
    ok = marker == "1."
    _both(tmp_path, text, [f], text[:-1] + ";" if ok else text, int(ok))


@pytest.mark.parametrize("tag", ["sdt", "customXml", "smartTag"])
def test_word_never_glues_words_through_an_inline_object(tmp_path, tag):
    doc = Document()
    p = doc.add_paragraph("20")
    wrapper = OxmlElement("w:" + tag)
    content = OxmlElement("w:sdtContent") if tag == "sdt" else wrapper
    if content is not wrapper:
        wrapper.append(content)
    content.append(p.add_run("0")._r)
    p._p.append(wrapper)
    p.add_run("мм")
    status, root = _review(tmp_path, doc, _find("20мм"))
    assert not status[1] and _accepted(root) == ["200мм"]
    assert len(list(root.iter(qn("w:" + tag)))) == 1


def test_original_nbsp_is_not_lost_in_spreadsheet_exports(tmp_path):
    f, = _find("Бак 20л")
    assert " " in f["src"]
    exports.to_csv([f], tmp_path / "out.csv")
    exports.to_xlsx([f], {}, tmp_path / "out.xlsx")
    with (tmp_path / "out.csv").open(encoding="utf-8-sig", newline="") as s:
        _, row = csv.reader(s, delimiter=";")
    book = openpyxl.load_workbook(tmp_path / "out.xlsx")
    try:
        assert row[3] == book["Замечания"]["D2"].value == f["src"]
        assert row[4] == book["Замечания"]["E2"].value == f["fix"]
    finally:
        book.close()


@pytest.mark.parametrize("same", [True, False])
def test_numbered_long_point_after_word_line_break(tmp_path, same):
    words = "Установить бак на плоскую горизонтальную площадку рядом с местом для подключения трубопровода."
    f, = _find("1. " + words, "2. Снять крышку.")
    lines = ["Введение.", "1. " + words] if same else ["1. Другой пункт.", "2. " + words]
    doc = Document()
    doc.add_paragraph("\n".join(lines))
    status, root = _review(tmp_path, doc, [f])
    expected = [lines[0], lines[1][:-1] + ";"] if same else lines
    assert status[1] == int(same)
    assert _accepted(root) == ["".join(expected)]
    if shutil.which("node"):
        assert _jsx(tmp_path, "\r".join(lines), [f]) == "\r".join(expected)


@pytest.mark.parametrize("single", [True, False])
def test_repeated_run_does_not_change_last_item_after_unit_and_point(tmp_path, single):
    f, = [item for item in _find("• Поставить бак 5л.", "• Снять крышку.") if item["rule"] == "list_end"]
    lines = ["• Поставить бак 5 л;", "• Снять крышку;", "• Поставить бак 5л."]
    doc = Document()
    for p in (["\n".join(lines)] if single else lines):
        doc.add_paragraph(p)
    status, root = _review(tmp_path, doc, [f])
    assert not status[1] and _accepted(root) == (["".join(lines)] if single else lines)
    if shutil.which("node"):
        text = "\r".join(lines)
        assert _jsx(tmp_path, text, [f]) == text


def test_completed_item_with_another_number_does_not_hide_a_valid_fix(tmp_path):
    f, = [item for item in _find("1. Поставить бак 5л.", "2. Снять крышку.") if item["rule"] == "list_end"]
    lines = ["11. Поставить бак 5 л;", "1. Поставить бак 5л."]
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    status, root = _review(tmp_path, doc, [f])
    expected = [lines[0], lines[1][:-1] + ";"]
    assert status[1] == 1 and _accepted(root) == expected
    if shutil.which("node"):
        assert _jsx(tmp_path, "\r".join(lines), [f]) == "\r".join(expected)
