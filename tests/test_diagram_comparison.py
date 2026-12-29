"""Номера на схемах и обозначения в технических каталогах."""
import pytest
import test_storage_regressions as fixtures
from test_reaudit_compare import body, version

from app import compare, langcmp
from app.pipeline.common import norm

storage = fixtures.storage


def test_short_diagram_labels_and_repeated_positions():
    a = langcmp.extract("Т1 В2 Т1 А3", "ru")
    b = langcmp.extract("T1 B2 A3 T2", "en")
    assert a == ({}, {}, {"T1": 2, "B2": 1, "A3": 1})
    assert langcmp.diff(a[2], b[2]) == (["T1"], ["T2"])


def test_explicit_position_number_includes_one_and_is_not_a_model():
    expected = ({}, {"1": 1, "2": 1}, {})
    assert langcmp.extract("Поз.1 и поз. 2", "ru") == expected
    assert langcmp.extract("Item 1, Pos.2", "en") == expected
    assert langcmp.extract("№1, № 2", "ru") == expected
    assert langcmp.extract("No.1, No. 2", "en") == expected
    assert langcmp.extract("0 и 1", "ru") == ({}, {}, {})


@pytest.mark.parametrize("code, expected", [
    ("SPL-1010", "SPL-1010"), ("SPL‑1010", "SPL-1010"), ("SPL‐1010", "SPL-1010"),
    ("AB-25В", "AB-25B"), ("AB-1,5-3,5кПа", "AB-1.5-3.5KПA"),
])
def test_model_has_priority_over_embedded_unit(code, expected):
    units, numbers, models = langcmp.extract(f"Насос {code} В комплекте двигатель 220 В", "ru")
    assert units == {("220", "В"): 1}
    assert not numbers
    assert models == {expected: 1}


@pytest.mark.parametrize("ru,en,unit", [
    ("10 м²", "10 m2", "м²"), ("10 м3", "10 m³", "м³"), ("10 мм²", "10 mm²", "мм²"),
    ("10 м³/ч", "10 m3/h", "м3/ч"), ("10 кВ", "10 kV", "кВ"), ("10 мА", "10 mA", "мА"),
    ("10 мл", "10 mL", "мл"), ("10 мВ", "10 mV", "мВ"),
    ("10 мкм", "10 µm", "мкм"), ("10 МГц", "10 MHz", "МГц"), ("10 кГц", "10 kHz", "кГц"),
    ("10 Н·м", "10 N·m", "Н·м"), ("10 м³/с", "10 m3/s", "м3/с"), ("10 м³/мин", "10 m³/min", "м3/мин"),
    ("10 мин-1", "10 rpm", "об/мин"), ("10 см³", "10 cm3", "см³"), ("10 см²", "10 cm²", "см²"),
    ("10 мм³", "10 mm3", "мм³"),
])
def test_units_are_distinguished_from_plain_numbers(ru, en, unit):
    assert langcmp.extract(ru, "ru") == langcmp.extract(en, "en") == ({("10", unit): 1}, {}, {})


def test_switches_and_dimension_codes_do_not_capture_dimensions():
    ru = langcmp.extract("DN 50, PN 16, 20Х35мм, QF1", "ru")
    en = langcmp.extract("DN50, PN16, 20 × 35 mm, QF1", "en")
    assert ru == en == ({("35", "мм"): 1}, {"20": 1}, {"DN50": 1, "PN16": 1, "QF1": 1})
    assert langcmp.extract("AB-20X35", "en")[2] == {"AB-20X35": 1}
    assert langcmp.extract("Сталь 30Х13", "ru") == ({}, {}, {"30X13": 1})
    assert langcmp.extract("G 1/2″", "ru") == langcmp.extract('G1/2"', "en") == ({}, {}, {"G1/2": 1})
    assert langcmp.extract("G 2″", "ru") == langcmp.extract('G2"', "en") == ({}, {}, {"G2": 1})
    assert langcmp.extract("Вывод G 25 мм", "ru")[0] == {("25", "мм"): 1}


def test_standards_with_same_year_are_not_equivalent():
    a = langcmp.extract("ГОСТ 12.1.030-81", "ru")
    assert a == langcmp.extract("GOST 12.1.030-81", "en")
    assert a == langcmp.extract("ГОСТ 12.1.030–81", "ru")
    assert a != langcmp.extract("GOST 12.1.031-81", "en")
    assert not a[0] and not a[1]


def test_number_on_separate_line_does_not_become_thousands_prefix(storage):
    a = version({"lines": [{"text": text} for text in ("Поз. 2", "1", "200 мм")]})
    b = version(body("Pos. 2, 200 mm"))
    result = langcmp.compare(a, b)
    assert result["ok"] and result["totals"]["units_a"] == 1


def test_precision_and_long_article_numbers_do_not_collapse():
    assert langcmp.extract("0,0000001 мА", "ru") != langcmp.extract("0.0000002 mA", "en")
    assert langcmp.extract("12345678901234561", "ru") != langcmp.extract("12345678901234562", "en")
    assert langcmp.extract("−0,0000 мм", "ru") == langcmp.extract("0 mm", "en")


@pytest.mark.parametrize("bad, rule, other", [
    ("5мм", "unit", "Ширина 15мм"), ("5мм", "unit", "Размер 2,5мм"),
    ("5мм", "unit", "Код SPL-5мм"), ("А1", "mixed", "На схеме А10"),
    ("SPL-32", "ref", "Насос SPL-320"), ("SPL-32", "ref", "Насос SPL-32.1"),
    ("10-20", "range", "ГОСТ 10-20"), ("5мм", "unit", "Артикул 5мм"),
])
def test_other_model_or_number_cannot_hide_a_fix(bad, rule, other):
    finding = {"rule": rule, "bad": bad, "good": "поправка"}
    assert not compare.still_there(finding, other, norm(other).lower())
    exact = other + ", " + bad + "."
    assert compare.still_there(finding, exact, norm(exact).lower())


def test_unchanged_model_after_label_and_missing_measurement(storage):
    f = {"rule": "ref", "bad": "A1", "good": "A2"}
    assert compare.still_there(f, "Артикул A1", "артикулa1")
    assert not compare.still_there(f, "Артикул A2", "артикулa2")
    assert compare.still_there({"bad": "20мм", "rule": "unit"}, "10-20мм", "10-20мм")
    assert compare.still_there({"bad": "Насос SPL", "rule": "brand"}, "Насос  SPL", "насосspl")
    a, b = version(body("Сталь 30Х13")), version(body("Steel 30X14"))
    assert list(langcmp.rows_csv(langcmp.compare(a, b)))[1] == [1, "обозначения изделий", "30X13", "30X14"]
