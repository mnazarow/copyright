"""Проверка геометрии PDF, раздельных слоев и сбоев распознавания."""
import json

import pymupdf
import pytest
from conftest import FONT
from test_layout import _run_layout, check
from test_pipeline_regressions import _process, _rules

from app import core, workflow
from app.pipeline import edits, layout, preflight
from app.pipeline.common import PageIndex

_ITEMS = ("Установить насос.", "Проверить крепление.", "Закрыть клапан.")


@pytest.mark.parametrize("order", ["markers_first", "markers_last", "reverse", "inline_reverse"])
def test_pdf_drawing_order_does_not_change_list_or_dot_positions(tmp_path, order):
    # Все четыре варианта выглядят одинаково в программе просмотра.
    signs = [(55, 120 + i * 18, "▪") for i in range(3)]
    words = [(80, 120 + i * 18, text) for i, text in enumerate(_ITEMS)]
    rows = {
        "markers_first": signs + words,
        "markers_last": words + signs,
        "reverse": [row for pair in zip(words, signs) for row in pair],
        "inline_reverse": [(55, y, "▪ " + s) for _, y, s in reversed(words)],
    }[order]
    found, path = _run_layout(tmp_path, [rows])
    assert [f["fix"] for f in found if f["rule"] == "list_end"] == [s[:-1] + ";" for s in _ITEMS[:-1]]
    with pymupdf.open(path) as pdf:
        page = pdf[0]
        marks = sorted(a.vertices[0] for a in page.annots())
        dots = sorted(page.search_for("."), key=lambda r: r.y0)
        assert len(marks) == 2
        for point, expected in zip(marks, sorted((r.x0, r.y0) for r in dots[:-1])):
            assert point == pytest.approx(expected, abs=.01)


def test_two_columns_with_small_number_markers_in_separate_layer(tmp_path):
    rows = [(x + 28, y, s) for x, items in [(60, _ITEMS), (350, _ITEMS[::-1])]
            for y, s in zip((110, 128, 146), items)]
    rows += [(x, 112 + 18 * i, f"{i + 1})") for x in (60, 350) for i in range(3)]
    found, path = _run_layout(tmp_path, [rows])
    assert {f["fix"] for f in found if f["rule"] == "list_end"} == {s[:-1] + ";" for s in _ITEMS}
    with pymupdf.open(path) as pdf:
        page = pdf[0]
        marks = [(round(x), round(y)) for a in page.annots() for x, y in a.vertices[::4]]
        assert sorted(marks) == sorted((round(r.x0), round(r.y0)) for r in page.search_for(".") if r.y0 < 128)


def test_reverse_order_page_breaks_use_physical_rows_and_do_not_cross_blank_page(tmp_path):
    found, _ = _run_layout(tmp_path, [
        [(750, "Согласно ТУ 27.51.25-010-"), (732, "Размеры бака")],
        [(740, "Проверить ра-"), (100, "Сведения о баке"), (82, "5615385-2018.")],
        [],
        [(82, "йон монтажа."), (130, "Проверить эле-"), (148, "мент.")],
    ])
    assert [(f["page"], f["good"]) for f in found if f["rule"] in ("line_break", "designation_break")] == [
        (1, "ТУ 27.51.25-010-5615385-2018")]
    assert not edits.plan(next(f for f in found if f["rule"] == "designation_break"))


@pytest.mark.parametrize("first,second", [
    ("1.", "2."), ("а)", "б)"), ("е)", "ж)"), ("ё)", "ж)"), ("и)", "к)"),
])
def test_separate_numbered_markers_and_reversed_text(first, second):
    def row(x, y, text):
        return {"text": text, "x": x, "right": x + 14, "height": 11, "y": y}
    found, = check(row(85, 120, "Закрыть кран."), row(85, 100, "Открыть кран."),
                   row(65, 100, first), row(65, 120, second))
    assert found["fix"] == "Открыть кран;" and found["marker"] == first


@pytest.mark.parametrize("marker", ["▪", "1.", "а)", "—"])
def test_markers_alone_do_not_count_as_reading_a_scan(marker):
    page = {"big_image": True, "lines": [{"text": marker}] * 3, "foot": ["Страница 1 из 2"]}
    assert not preflight.has_text(page)
    assert preflight.has_text(dict(page, lines=[*page["lines"], {"text": "5 В"}]))


def _hybrid_scan(path, layer):
    with pymupdf.open() as doc, pymupdf.open() as img:
        page = doc.new_page(width=440, height=600)
        src = img.new_page(width=440, height=600)
        for i, s in enumerate(_ITEMS):
            src.insert_text((65, 100 + 16 * i), s, fontname="dv", fontfile=FONT)
        page.insert_image(page.rect, stream=src.get_pixmap().tobytes())
        for i, s in enumerate(_ITEMS):
            page.insert_text((50, 100 + 16 * i), "▪", fontname="dv", fontfile=FONT)
            if layer:
                page.insert_text((65, 100 + 16 * i), s, fontname="dv", fontfile=FONT, render_mode=3)
        page.insert_text((50, 585), "Страница 1 из 1", fontname="dv", fontfile=FONT)
        doc.save(path)


@pytest.mark.parametrize("layer,joined", [(False, False), (False, True), (True, False)])
def test_ocr_only_for_missing_body_and_no_duplicate_marker(tmp_path, monkeypatch, layer, joined):
    _hybrid_scan(tmp_path / "source.pdf", layer)

    def ocr(page, **kwargs):
        assert not layer, "У PDF уже есть скрытый текстовый слой"
        for i, text in enumerate(_ITEMS):
            page.insert_text((50 if joined else 65, 100 + 16 * i), ("▪ " if joined else "") + text,
                             fontname="dv", fontfile=FONT)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    state = _process(tmp_path, _rules(ocr_enabled=True))
    assert state["preflight"]["ocr_done"] == ([] if layer else [1])
    assert state["verify"]["ok"] and state["coverage"]["unread_pages"] == []
    points = [f for f in state["findings"] if f["rule"] == "list_end"]
    assert [p["fix"] for p in points] == ["Установить насос;", "Проверить крепление;"]
    if not layer:
        assert all(p["manual"] and not edits.plan(p) for p in points)
    body = json.loads((tmp_path / "dump.json").read_text())["lines"][0]["lines"]
    assert sum(r["text"].count("▪") for r in body) == 3


@pytest.mark.parametrize("mode", ["disabled", "failed", "no_text"])
def test_marker_only_scan_stays_unread_without_ocr_result(tmp_path, monkeypatch, mode):
    _hybrid_scan(tmp_path / "source.pdf", False)

    def ocr(page, **kwargs):
        if mode == "failed":
            raise RuntimeError("Нет языковой модели")
        assert mode == "no_text"
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    state = _process(tmp_path, _rules(ocr_enabled=mode != "disabled"))
    assert state["coverage"]["unread_pages"] == [1] and not state["coverage"]["checked_pages"]
    assert state["preflight"]["ocr_failed"] == ([1] if mode == "failed" else [])
    monkeypatch.setattr(core, "load_state", lambda _: state)
    assert workflow.blockers({"id": 1, "verify_ok": True}) == ["не удалось прочитать ни одной страницы"]


@pytest.mark.parametrize("width,expected", [(8, 2), (1, 0)])
def test_ocr_vertical_bar_as_marker_requires_square_ink(monkeypatch, width, expected):
    # Tesseract на одном и том же скане может вернуть «ш», «|» или «и» для квадратов.
    # Подменяем только выдачу OCR. Геометрия знаков проверяется по настоящему растру PDF.
    dump = {"lines": [{"pdf_page": 1, "lines": []}]}
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=500)
        lines = []
        for i, text in enumerate(_ITEMS):
            y = 88 + 17 * i
            page.draw_rect((40, y + 2, 40 + width, y + 10), color=None, fill=(0,))
            lines.append({"bbox": (39, y, 270, y + 14), "spans": [
                {"text": "|", "bbox": (39, y, 50, y + 14)},
                {"text": " " + text, "bbox": (51, y, 270, y + 14)}]})
        monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", lambda *a, **kw: object())
        monkeypatch.setattr(pymupdf.Page, "get_text", lambda *a, **kw: {"height": 500, "blocks": [{"lines": lines}]})
        assert preflight._ocr_pages(doc, [1], dump, pytest.fail) == [1]
        assert preflight._ocr_pages(doc, [1], dump, pytest.fail) == [1]
    assert len(dump["lines"][0]["lines"]) == len(_ITEMS)
    hits = layout.check(PageIndex(dump), {}, {"text"})
    assert len(hits) == expected and all(h["manual"] for h in hits)
