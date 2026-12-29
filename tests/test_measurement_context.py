"""Числа в параметрах, диапазонах и артикулах из одного документа."""
import shutil

import pymupdf
import pytest
from conftest import FONT
from test_pipeline_regressions import _jsx, _process, _rules, _word
from test_scan_and_measurements import _corrections

from app.pipeline import autofix, edits
from app.pipeline.common import PageIndex
from app.settings_schema import DEFAULTS


@pytest.mark.parametrize("src,expected", [
    ("Давление 12.5кПа.", "Давление 12,5\xa0кПа."),
    ("Перепад 50Па.", "Перепад 50\xa0Па."),
    ("Площадь 10м².", "Площадь 10\xa0м²."),
    ("Сечение провода 1.5мм².", "Сечение провода 1,5\xa0мм²."),
    ("Объем 3.5м³.", "Объем 3,5\xa0м³."),
    ("Расход 3.5м³/ч.", "Расход 3,5\xa0м³/ч."),
    ("Вход 5.5В.", "Вход 5,5\xa0В."),
    ("Ток 0.75мА.", "Ток 0,75\xa0мА."),
    ("Ток 10А.", "Ток 10\xa0А."),
    ("Температура -15.7ºС.", "Температура -15,7\xa0°С."),
    ("Нагрев 15.7˚C.", "Нагрев 15,7\xa0°C."),
    ("Давление 1.5-3.5кПа.", "Давление 1,5–3,5\xa0кПа."),
    ("Диапазон 1.5–3.5 кПа.", "Диапазон 1,5–3,5 кПа."),
    ("Напор 10-20мм.", "Напор 10–20\xa0мм."),
    ("Насос НС-2.5мм, диаметр 5.6мм.", "Насос НС-2.5мм, диаметр 5,6\xa0мм."),
])
def test_values_are_corrected_consistently(tmp_path, src, expected):
    f, = _corrections(src)
    assert f["fix"] == expected == edits.apply(src, edits.plan(f))
    assert _word(tmp_path, src, [f])[1] == expected
    if shutil.which("node"):
        assert _jsx(tmp_path, src, [f]) == expected
    assert not _corrections(expected)


@pytest.mark.parametrize("text", [
    "Артикул AB-2.5мм.", "Артикул AB2.5мм.", "Артикул KP1.5В.", "Артикул XX1.5бар.",
    "Код № 2.5кПа.", "Код 10-20", "Артикул 20x30мм", "Версия 1.5-2.3",
    "Модель НС-2.5мм.", "Насос AB2,5бар", "Насос KP12000мм", "ГОСТ Р МЭК 60204-1-2007",
    "ул. Кольцовская, д. 35А, оф. 150", "Видное, вл. 9, стр. 1А", "Корпус 5В",
])
def test_protect_identifiers(text):
    for sep in ("comma", "dot"):
        assert not _corrections(text, decimal_separator=sep)


def test_measurement_settings():
    assert _corrections("Вход 5,5В", decimal_separator="dot")[0]["fix"] == "Вход 5.5\xa0В"
    assert _corrections("Расход 2.5м³/ч", typo_unit=False)[0]["fix"] == "Расход 2,5м³/ч"
    assert _corrections("Температура 1.5ºС", typo_degree=False)[0]["fix"] == "Температура 1,5ºС"
    assert _corrections("1.5-3.5кПа", typo_range_dash=False)[0]["fix"] == "1,5-3,5\xa0кПа"


def test_article_and_measurement_in_pdf(tmp_path):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for i, line in enumerate(("Артикул AB-2.5мм.", "Расход 3.5м³/ч.", "Сечение провода 1.5мм².")):
            page.insert_text((45, 120 + 20 * i), line, fontname="dv", fontfile=FONT)
        pdf.save(tmp_path / "source.pdf")
    state = _process(tmp_path, _rules())
    assert state["verify"]["ok"]
    fixes = {f["fix"] for f in state["findings"] if edits.plan(f)}
    assert fixes == {"Расход 3,5\xa0м³/ч.", "Сечение провода 1,5\xa0мм²."}


def test_systemic_units_in_other_corrections(tmp_path):
    lines = ["Давление 12.5кПа.", "Температура 15.7ºС.", "Расход 3.5м³/ч.", "Вход 5.5В.",
             "Площадь 10м².", "Сечение 1.5мм².", "Объем 3.5м³.", "Размер 2.5x3.5мм."]
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": [{"text": s} for s in lines]}]})
    hits = autofix.typography(idx, DEFAULTS)
    findings = autofix.dedupe(autofix.build_findings(hits, 5)[0])
    assert {f["fix"] for f in findings} == {
        "Температура 15,7\xa0°С.", "Давление 12,5\xa0кПа.", "Размер 2,5 × 3,5\xa0мм.",
    }
    for f in findings:
        assert edits.apply(f["src"], edits.plan(f)) == f["fix"]
        assert _word(tmp_path, f["src"], [f])[1] == f["fix"]
        if shutil.which("node"):
            assert _jsx(tmp_path, f["src"], [f]) == f["fix"]
