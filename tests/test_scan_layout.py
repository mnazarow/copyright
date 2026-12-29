"""Сканы из нескольких фрагментов, окончания пунктов и технические обозначения."""
import json

import pymupdf
import pytest
from conftest import FONT
from test_layout import _run_layout, check
from test_pipeline_regressions import _process, _rules

from app import core, workflow
from app.pipeline import autofix, edits, preflight
from app.pipeline.common import PageIndex
from app.pipeline.scripts.scan import large_image


def _image(folder, text, y, tiles):
    with pymupdf.open() as image, pymupdf.open() as pdf:
        src = image.new_page(width=600, height=840)
        page = pdf.new_page(width=600, height=840)
        for t in range(tiles):
            box = pymupdf.Rect(0, t * 840 / tiles, 600, (t + 1) * 840 / tiles)
            page.insert_image(box, stream=src.get_pixmap(clip=box).tobytes())
        page.insert_text((60, y), text, fontname="dv", fontfile=FONT)
        pdf.save(folder / "source.pdf")


@pytest.mark.parametrize("native,y,tiles", [
    ("Страница 1 из 1", 775, 1), ("Page 1 of 1", 775, 1), ("Стр. 1 / 2", 775, 2),
    ("Монтаж насоса", 85, 1), ("Инструкция по установке", 810, 2),
])
def test_scan_list_not_hidden_by_label_or_heading(tmp_path, monkeypatch, native, y, tiles):
    _image(tmp_path, native, y, tiles)

    def ocr(page, **kwargs):
        # В распознанном слое даже заголовок может оказаться с опечаткой.
        page.insert_text((60, y), "Ошибка распознавания", fontname="dv", fontfile=FONT)
        for i, t in enumerate(("▪ Установить насос.", "▪ Проверить давление.", "▪ Закрыть клапан.")):
            page.insert_text((60, 180 + i * 16), t, fontname="dv", fontfile=FONT)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    st = _rules(ocr_enabled=True, workflow_require_reviewed=True)
    state = _process(tmp_path, st)
    assert state["verify"]["ok"] and state["preflight"]["ocr_done"] == [1]
    assert [f["fix"] for f in state["findings"]] == ["Установить насос;", "Проверить давление;"]
    assert all(not edits.plan(f) for f in state["findings"])
    page = json.loads((tmp_path / "dump.json").read_text())["lines"][0]
    texts = page["head"] + [r["text"] for r in page["lines"]] + page["foot"]
    assert texts.count(native) == 1 and "Ошибка распознавания" not in texts
    monkeypatch.setattr(core, "load_state", lambda _: state)
    assert workflow.blockers({"id": 1, "verify_ok": True}, st)


@pytest.mark.parametrize("technical,ocr_enabled", [(False, False), (True, False), (False, True), (True, True)])
def test_tiled_page_with_nothing_but_a_heading_remains_unread(tmp_path, monkeypatch, technical, ocr_enabled):
    _image(tmp_path, "Монтаж насоса", 85, 2)
    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", lambda page, **kwargs: page.get_textpage())
    state = _process(tmp_path, _rules(ocr_enabled=ocr_enabled, preflight_enabled=technical))
    assert state["coverage"]["unread_pages"] == [1] and state["coverage"]["checked_pages"] == 0
    monkeypatch.setattr(core, "load_state", lambda _: state)
    assert workflow.blockers({"id": 1, "verify_ok": True}) == ["не удалось прочитать ни одной страницы"]


@pytest.mark.parametrize("text", ["100В", "Длина 100мм.", "Длина 100 мм", "Проверить давление."])
def test_native_body_on_tiled_background_is_not_replaced(tmp_path, monkeypatch, text):
    _image(tmp_path, text, 100, 2)
    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", lambda *a, **kw: pytest.fail("лишний OCR"))
    state = _process(tmp_path, _rules(ocr_enabled=True))
    assert not state["preflight"]["scans"] and not state["coverage"]["partial"]
    assert json.loads((tmp_path / "dump.json").read_text())["lines"][0]["lines"][0]["text"] == text


def test_tiled_scans_and_overlapping_images(tmp_path):
    assert large_image([(0, y, 100, y + 10) for y in range(0, 80, 10)], 100, 100)
    assert not large_image([(0, 0, 100, 35), (0, 15, 100, 50)], 100, 100)
    assert not large_image([(-90, 0, 40, 100)] * 3, 100, 100)
    _image(tmp_path, "Страница 1 из 2", 775, 2)
    assert preflight.preflight(tmp_path / "source.pdf", {}, {})["scans"] == [1]


def test_measurements_at_list_end_and_abbreviations(tmp_path):
    items = ["Установить зазор 10 мм.", "Выдержать расстояние 20 см.", "Подключить питание 100 В.",
             "Установить бак 5 л.", "Проверить давление 5 бар.", "Закрыть клапан."]
    rows = [(100 + 18 * i, "▪ " + t) for i, t in enumerate(items)]
    findings, _ = _run_layout(tmp_path, [rows])
    assert [f["fix"] for f in findings if f["rule"] == "list_end"] == [t[:-1] + ";" for t in items[:-1]]
    assert not check("▪ Выдать 5 шт.", "▪ Материалы см.", "▪ Табл.", "▪ Закрыть клапан.")


@pytest.mark.parametrize("native,text,third,gap,expected", [
    (False, "AQuASTRONG", "wilo", 24, False),
    (True, "AQuASTRONG", "wilo", 24, True),
    (False, "Насос AQuASTRONG", "wilo", 24, True),
    (False, "AQuASTRONG", "230 В", 24, True),
    (False, "AQuASTRONG", "wilo", 4, True),
])
def test_case_in_ocr_logos(native, text, third, gap, expected):
    rows = [{"block": 1, "x": x, "right": x + 68, "height": 20, "y": 98.6, "text": s}
            for x, s in [(28, text), (96 + gap, "РИЛАН"), (214, third)]]
    if not native:
        preflight._mark_logo_rows(rows)
    idx = PageIndex({"lines": [{"pdf_page": 1, "ocr": not native, "lines": rows}]})
    assert bool(autofix.house(idx, {"brand_case": "AQUASTRONG"})) is expected


@pytest.mark.parametrize("a,b", [("ТУ РФ", "27.51.25-010-5615385-2018"), ("ТУ", "РФ 27.51.25-010-5615385-2018")])
def test_tu_with_country_code(a, b):
    f, = check("По " + a, b + ".")
    assert f["good"] == "ТУ РФ 27.51.25-010-5615385-2018" and not edits.plan(f)


def test_suffix_after_noun_is_not_a_compound():
    for left, right in [("насос-", "ом"), ("блок-", "ировку"), ("завод-", "ами")]:
        f, = check(left, right)
        assert f["rule"] == "line_break" and not edits.plan(f)
    for left, right in [("насос-", "агрегат"), ("блок-", "индикатор"), ("завод-", "изготовитель")]:
        assert not check(left, right)


def test_tabbed_list_ending_must_share_block_and_baseline():
    a = {"block": 0, "x": 90, "right": 152, "y": 89, "height": 13, "text": "• Установить"}
    b = dict(a, x=162, right=180, text="бак.")
    c = dict(a, y=104, text="• Открыть вентиль.")
    f, = check(a, b, c)
    assert f["fix"] == "Установить бак;" and f["anchor"][2] == 180
    for other in (dict(b, block=1), dict(b, x=185), dict(b, y=90), dict(b, text="• Бак.")):
        assert not check(a, other, c)
