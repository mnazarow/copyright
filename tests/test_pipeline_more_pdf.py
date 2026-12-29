"""Проверка технических предупреждений PDF, деградации OCR и резервного позиционирования."""
from unittest.mock import Mock

import pymupdf
import pytest

from app.pipeline import preflight as pf


def test_technical_profile_bad_drawings_unembedded_font_and_missing_resolution(monkeypatch):
    def drawings(page):
        if page.number == 1:
            raise RuntimeError("повреждение векторного слоя")
        return []

    monkeypatch.setattr(pymupdf.Page, "get_drawings", drawings)
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 200), "Pump", fontname="helv")
        doc.new_page(width=300, height=400)
        result = pf._preflight(doc, {"preflight_fonts": True}, {})
    assert result["fonts_not_embedded"] == [{"font": "Helvetica", "pages": [1]}]
    assert len(result["page_sizes"]) == 2 and len(result["items"]) == 2
    page = Mock(rect=pymupdf.Rect(0, 0, 500, 500))
    page.cropbox = page.rect
    page.get_images.return_value = [1]
    page.get_image_info.side_effect = ValueError
    assert pf._image_boxes(page) == []
    page.get_image_info.side_effect = None
    page.get_image_info.return_value = [
        {"bbox": (0, 0, 15, 10)}, {"bbox": (0, 0, 100, 100), "width": 600, "height": 600}]
    assert not pf._preflight([page], {"preflight_min_dpi": 120}, {"lines": [
        {"pdf_page": 1, "lines": []}]})["low_dpi"]


def test_ocr_ignores_page_number_but_preserves_line_overlapping_native_bullet():
    assert not pf._body_text([{"text": "100", "y": 700}], 720)
    mark = {"text": "•", "x": 10, "right": 20, "height": 10, "y": 100}
    line = dict(mark, text="Насос включен", right=120)
    result, = pf._new_lines([line], {"lines": [mark]})
    assert result["text"] == line["text"] and result["x"] >= mark["right"]


def test_marker_on_blank_rotated_and_failed_page():
    span = {"bbox": [20, 20, 32, 32]}
    with pymupdf.open() as doc:
        page = doc.new_page()
        assert not pf._solid_marker(page, span)
        page.set_rotation(90)
        assert not pf._solid_marker(page, span)
    page = Mock(rotation=0)
    page.get_pixmap.side_effect = RuntimeError
    assert not pf._solid_marker(page, span)


def test_ocr_empty_input_and_memory_error():
    assert pf.ocr_pages("нет.pdf", [], {}, None) == []
    data = {"lines": [{"pdf_page": 1, "lines": []}]}
    page = Mock(rect=pymupdf.Rect(0, 0, 500, 500))
    page.get_textpage_ocr.side_effect = MemoryError
    with pytest.raises(MemoryError):
        pf._ocr_pages([page], [1], data, None)
    page.get_textpage_ocr.side_effect = None
    page.get_text.return_value = {"height": 500, "blocks": [{"lines": [{"spans": [{"text": " "}]}]}]}
    assert not pf._ocr_pages([page], [1], data, lambda s: None)
    assert data["ocr"]["skipped"] == [1]


def test_empty_and_repeated_anchors_are_not_marked():
    rect = pymupdf.Rect(10, 10, 100, 20)
    page = Mock()
    page.search_for.return_value = [rect, rect]
    cur = {"page": page, "tp": None}
    assert not pf._rects(cur, {"src": "Пункт.", "rule": "list_end"})
    assert not pf._rects(cur, {"src": "Пункт.", "rule": "list_end", "anchor": [0]*4})
    assert not pf._rects(cur, {"src": "Пункт.", "anchor": list(rect)})
    assert not pf._rects(cur, {"break_parts": [{"box": [0]*4}]})
    page.search_for.side_effect = [[], [rect]]
    assert pf._rects(cur, {"src": "а" * 42}) == [rect]
    page.search_for.side_effect = [[rect]]
    assert pf._rects(cur, {"src": "Пункт.", "anchor": list(rect)}) == [rect]
    page.search_for.side_effect = [[]]
    assert not pf._rects(cur, {"src": "нет"})


@pytest.mark.parametrize("raw", ["б", "аа", "а"])
def test_edit_position_requires_distinct_visible_text(raw):
    r = pymupdf.Rect(10, 10, 20, 20)
    chars = [{"c": x, "bbox": [0]*4} for x in raw]
    cur = {"lines": [{"bbox": list(r), "spans": [{"chars": chars}]}]}
    assert not pf._edit_rects(cur, {"src": "а", "bad": "а", "good": "т", "fix": "т"}, r)


def test_edited_occurrences_use_new_fix_and_ignore_unknown_pages(tmp_path):
    items = [{"status": "rejected"}, {"edited": True, "page": 0, "fix": "правка",
                                      "occurrences": [{"fix": "старая", "page": 2}]}]
    assert [(i, f["fix"]) for i, f in pf._locations(items)] == [(2, "правка")] * 2
    with pymupdf.open() as doc:
        doc.new_page()
        assert not pf._annotate(doc, items, tmp_path / "out.pdf")
