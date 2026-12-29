"""Повторная проверка геометрии PDF, обозначений и чисел в технических инструкциях."""
import json
import shutil

import pymupdf
import pytest
from conftest import FONT
from test_layout import _run_layout, check
from test_pipeline_commands import execute
from test_pipeline_regressions import _jsx, _word
from test_scan_and_measurements import _corrections

from app.pipeline import edits, layout
from app.pipeline.common import PageIndex


@pytest.mark.parametrize("dots_first", [True, False])
def test_list_periods_on_a_separate_pdf_layer(tmp_path, dots_first):
    font = pymupdf.Font(fontfile=FONT)
    rows = [(55, 100, "▪ Закрыть клапан"), (55, 118, "▪ Проверить давление"),
            (55, 136, "▪ Включить насос"), (55, 154, "▪ Снять показания")]
    dots = [(x + font.text_length(t, 11), y, ".") for x, y, t in rows]
    dots[2] = (355, 136, ".")  # точка в соседнем столбце
    findings, annotated = _run_layout(tmp_path, [dots + rows if dots_first else rows + dots])
    points = [f for f in findings if f["rule"] == "list_end"]
    assert [f["fix"] for f in points] == ["Закрыть клапан;", "Проверить давление;"]
    for f in points:
        assert edits.apply(f["src"], edits.plan(f)) == f["fix"]
    with pymupdf.open(annotated) as pdf:
        page = pdf[0]
        marks = sorted(a.vertices[0] for a in page.annots())
        expected = sorted((r.x0, r.y0) for r in page.search_for(".") if r.y0 < 120)
        assert len(marks) == len(expected) == 2
        for point, dot in zip(marks, expected):
            assert point == pytest.approx(dot, abs=.01)


def test_detached_periods_in_headers_and_independent_cells(tmp_path, monkeypatch):
    font = pymupdf.Font(fontfile=FONT)
    with pymupdf.open() as doc:
        page = doc.new_page()
        for y, text in [(40, "▪ Проверить насос"), (100, "▪ Закрыть кран"), (118, "▪ Включить питание")]:
            page.insert_text((40, y), text, fontname="dv", fontfile=FONT)
        for x, y in [(40 + font.text_length("▪ Проверить насос", 11), 40), (350, 100), (350, 118)]:
            page.insert_text((x, y), ".", fontname="dv", fontfile=FONT)
        doc.save(tmp_path / "input.pdf")
    execute(monkeypatch, tmp_path, "extract.py")["doc"].close()
    page = json.loads((tmp_path / "dump.json").read_text())["lines"][0]
    assert page["head"] == ["▪ Проверить насос."]
    assert [r["text"] for r in page["lines"]] == ["▪ Закрыть кран", "▪ Включить питание", ".", "."]


def test_two_digit_number_starts_a_new_list_without_preceding_designation():
    f, = check("11. Проверить насос.", "12. Выключить питание.")
    assert f["rule"] == "list_end" and f["fix"] == "Проверить насос;"


@pytest.mark.parametrize("marker, count", [("▪", 1), ("▪\xa0", 1), ("• ", 0)])
def test_ocr_continues_across_pages_only_with_the_same_bullet(marker, count):
    pages = [{"pdf_page": pg, "page_height": 800, "ocr": True,
              "lines": [{"text": text, "x": 50, "y": y, "height": 12, "right": 200}]}
             for pg, y, text in [(1, 740, "▪ Открыть кран."), (2, 80, marker + "Проверить уровень.")]]
    hits = layout.check(PageIndex({"lines": pages}), {}, {"text"})
    assert len(hits) == count
    assert all(h["manual"] and h["good"] == "Открыть кран;" for h in hits)


@pytest.mark.parametrize("left, right, expected", [
    ("ГОСТ 12.1.030-", "81. Монтаж выполняет специалист.", "ГОСТ 12.1.030-81"),
    ("ГОСТ 12.1.038–", "82. Порядок установки.", "ГОСТ 12.1.038–82"),
    ("ТУ 27.51.25-010\u00ad", "56153885-2018", "ТУ 27.51.25-010-56153885-2018"),
])
def test_number_at_start_of_line_is_part_of_a_standard(left, right, expected):
    f, = check("Согласно " + left, right)
    assert f["rule"] == "designation_break" and f["good"] == expected
    assert not edits.plan(f)
    assert not check("Диапазон 10–", "20 мм.")
    assert not check("Проверить оборудование по ГОСТ", "12. Снять защиту.")


@pytest.mark.parametrize("dash", ["-", "–"])
def test_date_interval_is_not_a_designation(dash):
    assert not check("Срок проверки 01.03.2024" + dash, "31.03.2024.")


def test_gost_year_and_list_across_page_edge(tmp_path):
    points, _ = _run_layout(tmp_path, [
        [(740, "▪ Проверить по ГОСТ 12.1.030-")],
        [(70, "81. Выполнить заземление."), (88, "▪Включить насос.")],
    ])
    assert {(f["rule"], f["fix"]) for f in points} == {
        ("designation_break", "Проверить по ГОСТ 12.1.030-81"),
        ("list_end", "81. Выполнить заземление;"),
    }
    assert all(not edits.plan(f) for f in points)


@pytest.mark.parametrize("text, expected", [
    ("Код AB-1,5-3,5кПа. Давление 3,5кПа.", "Код AB-1,5-3,5кПа. Давление 3,5\xa0кПа."),
    ("Артикул 1,5-3,5кПа. Вход 100В.", "Артикул 1,5-3,5кПа. Вход 100\xa0В."),
    ("Краны  1  и  2  в  комплекте.", "Краны 1 и 2 в комплекте."),
    ("Размер 10Х20мм.", "Размер 10 × 20\xa0мм."),
    ("Сечение 1.5X2.5мм.", "Сечение 1,5 × 2,5\xa0мм."),
    ("Температура -12.6° С.", "Температура -12,6\xa0°С."),
    ("Температура 80 ° C.", "Температура 80 °C."),
])
def test_technical_proofreading_roundtrip(tmp_path, text, expected):
    f, = _corrections(text)
    assert f["fix"] == expected == edits.apply(text, edits.plan(f))
    assert _word(tmp_path, text, [f])[1] == expected
    if shutil.which("node"):
        assert _jsx(tmp_path, text, [f]) == expected
    assert not _corrections(expected)


@pytest.mark.parametrize("text", [
    "Сталь 30Х13.", "Артикул 10Х20мм.", "Деталь АБ-10X20мм.", "Код № 1,5-3,5кПа.",
    "Код НС-12.6° С.", "Угол 90° С обратной стороны.", "ГОСТ 12.1.030–81.",
])
def test_material_grades_codes_and_angle_remain_intact(text):
    assert not _corrections(text)
