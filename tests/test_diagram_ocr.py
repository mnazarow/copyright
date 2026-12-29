"""Мелкие подписи и условные обозначения на чертежах."""
import subprocess
from unittest.mock import Mock

import pymupdf as pdf
import pytest

from app.pipeline import diagram_ocr as ocr
from app.pipeline import preflight


def _vector(page):
    for y in [80, 120, 160]:
        for x in range(20, 40, 2):
            page.draw_rect((x, y, x + 1, y + 2), color=None, fill=(0,))
    page.draw_line((10, 80), (145, 82))
    page.draw_circle((70, 81), 1, color=None, fill=(0,))
    page.draw_polyline([(50, 95), (51, 93), (52, 95)], color=None, fill=(0,))


def _row(y, text="Проверить насос", x=20, w=21):
    return {"text": text, "x": x, "right": x + w, "y": y, "height": 3, "block": 0, "line": 1}


def test_contours_removed_from_labels_and_coordinates_retained(monkeypatch):
    def engine(args, *, input, **kw):
        pix = pdf.Pixmap(input)
        assert 0 in pix.samples and pix.height < 250
        assert kw["timeout"] and args[:3] == ["tesseract", "stdin", "stdout"]
        labels = ["TI", "PI"] if "-c" in args else ["Пункт А1", "К системе Ду4", "Циркуляция ГВС Ду5"]
        out = ["level\tpage", "4\tinvalid"]
        for i, text in enumerate(labels):
            y = int((i + .3) * pix.height / len(labels))
            out.append(f"5\t1\t1\t1\t1\t1\t10\t{y}\t50\t10\t85.25\t{text}")
        return Mock(stdout="\n".join(out).encode())

    with pdf.open() as doc:
        p = doc.new_page()
        _vector(p)
        monkeypatch.setattr(subprocess, "run", engine)
        old = [_row(10), _row(80, "шум"), _row(100, "|"), _row(160, "Пункт В1", x=91)]
        data = ocr.refine(p, {"has_image": False}, old)
        assert [r["text"] for r in data] == ["Проверить насос", "Пункт А1", "TI", "PI",
                                               "К системе Ду4", "Циркуляция ГВС Ду5", "Пункт В1"]
        assert data[1]["x"] == 20 and data[1]["y"] == 80 and data[1]["height"] == 2
        assert "шум" == old[1]["text"] and len(p.get_drawings()) == 33


def test_ordinary_ocr_kept_if_no_diagram_or_orientation_unsupported():
    with pdf.open() as doc:
        p = doc.new_page()
        old = [_row(25)]
        assert ocr.refine(p, {"has_image": True}, old) is old
        assert ocr.refine(p, {"has_image": False}, old) is old
        for j in range(22):
            p.draw_rect((20, j * 10, 21, j * 10 + 1), fill=(0,), color=None)
        assert ocr.refine(p, {"has_image": False}, old) is old
        p.set_rotation(90)
        assert ocr.refine(p, {"has_image": False}, old) is old


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("tesseract", 12),
                                    subprocess.CalledProcessError(2, "tesseract"), ValueError()])
def test_missing_or_failing_cli_preserves_first_pass(monkeypatch, error):
    with pdf.open() as doc:
        p = doc.new_page()
        _vector(p)
        monkeypatch.setattr(subprocess, "run", Mock(side_effect=error))
        old = [_row(82)]
        assert ocr.refine(p, {"has_image": False}, old) is old
        assert p.rotation == 0


def test_grid_limits_fallback_and_cell_boundaries(monkeypatch):
    with pdf.open() as doc:
        p = doc.new_page()
        grid = [pdf.Rect(10, y, 47, y + 6) for y in [40, 60, 80]]
        monkeypatch.setattr(ocr.ocr_grid, "grid", lambda p: grid)
        old = [_row(40, "3х xodo8ou", x=10, w=37), _row(40, "Контур Т2", x=60)]
        read = Mock(return_value={0: ("АН", 90), 1: ("условие", 30)})
        monkeypatch.setattr(ocr, "_read", read)
        src = {"has_image": True}
        assert ocr.refine(p, src, old) is old
        read.return_value = {0: ("3х ходовой", 90), 1: ("Регулятор", 70), 2: ("Термометр", 98)}
        assert [r["text"] for r in ocr.refine(p, src, old)] == [
            "3х ходовой", "Контур Т2", "Регулятор", "Термометр"]
        grid.extend([grid[0]] * 200)
        read.reset_mock()
        assert ocr.refine(p, src, old) is old
        read.assert_not_called()


def test_no_fake_symbols_on_duplicate_or_conflicting_output(monkeypatch):
    a = {0: ("PI", 50), 1: ("TI", 93), 2: ("TE", 3), 3: ("99", 99), 4: ("PS", 83)}
    b = {0: ("PI", 35), 1: ("TE", 72), 2: ("TE", 9), 3: ("99", 99)}
    monkeypatch.setattr(ocr, "_read", Mock(side_effect=[a, b]))
    assert list(ocr._symbols(None, list(range(6)))) == [(0, "PI")]


def test_stamp_keeps_confirmed_short_values_and_rejects_noise(monkeypatch):
    with pdf.open() as doc:
        page = doc.new_page()
        table = [pdf.Rect(10, y, 65, y + 6) for y in (40, 60, 80)]
        stamp = [pdf.Rect(x, 100, x + 4, 106) for x in (10, 20, 30, 40, 50)]
        monkeypatch.setattr(ocr.ocr_grid, "grid", lambda page: table)
        monkeypatch.setattr(ocr.ocr_grid, "margins", lambda page, boxes: stamp)
        labels = {i: ("Наименование", 91) for i in range(3)}
        first = {0: ("П", 72), 1: ("1", 85), 2: ("1", 85), 3: ("O", 83), 4: ("№", 91)}
        second = {0: ("[7", 45), 1: ("1", 85), 2: ("1", 85), 3: ("0", 46)}
        monkeypatch.setattr(ocr, "_read", Mock(side_effect=[labels, labels, first, second, {0: ("П", 88)}, {}, {}]))
        rows = ocr.refine(page, {"has_image": True}, [])
        assert [r["text"] for r in rows] == ["Наименование"] * 3 + ["П", "1", "1"]


def test_stamp_uses_reliable_terms_from_different_cells_and_whole_readings():
    a = {0: ("Обозначения насоса", 90), 1: ("Обозначения клапана", 88), 2: ("Насоса", 57)}
    b = {0: ("Обозначения насоса", 92), 1: ("Обозначения клапана", 65), 2: ("Насоса", 88)}
    terms = ocr._repeated_terms([a, b])
    assert terms == {"обозначения"}
    assert ocr._stamp_choice([("Одозначения", 83), ("Обозначения", 79)], terms) == "Обозначения"
    assert ocr._stamp_choice([("Обозначения А8", 86), ("Обозначения А3", 89)], terms) == "Обозначения А3"
    assert ocr._stamp_choice([("Обозначения", 41)], terms) is None
    assert ocr._stamp_choice([("О", 90), ("0", 72), ("0", 83)], terms) == "0"
    assert ocr._stamp_choice([("О", 90), ("0", 72)] * 2, terms) is None


def test_stamp_uses_clean_copies_and_retains_rows_after_timeout(monkeypatch):
    with pdf.open() as doc:
        page = doc.new_page()
        page.draw_rect((30, 40, 34, 46), fill=(0,))
        stamp = [pdf.Rect(20, 40, 65, 46)]
        original = page.get_pixmap().samples
        output = Mock(stdout="5\t1\t1\t1\t1\t1\t10\t5\t50\t10\t87\tРазраб.".encode())
        engine = Mock(side_effect=[output, output, subprocess.TimeoutExpired("tesseract", 12)])
        monkeypatch.setattr(subprocess, "run", engine)
        assert list(ocr._captions(page.get_displaylist(), stamp)) == [(stamp[0], "Разраб.")]
        assert engine.call_count == 3 and page.get_pixmap().samples == original


@pytest.mark.parametrize("failed", [26, 24, 32, None])
def test_late_vector_failure_or_missing_symbols_preserves_legible_rows(monkeypatch, failed):
    boxes = [pdf.Rect(10, y, 56, y + 6) for y in (40, 60, 80)]
    symbols = [pdf.Rect(10, 100, 14, 106)] if failed else []
    monkeypatch.setattr(ocr, "_contours", lambda *_: (None, boxes, symbols, []))
    calls = []

    def read(display, boxes, size, language, symbols=False):
        calls.append(size)
        if size == failed:
            raise subprocess.TimeoutExpired("tesseract", 12)
        return {i: ("PI" if symbols else f"Насос {i}", 70) for i in range(len(boxes))}

    monkeypatch.setattr(ocr, "_read", read)
    rows = ocr.refine(Mock(rotation=0), {"has_image": False}, [_row(5)])
    expected = ["Проверить насос", "Насос 0", "Насос 1", "Насос 2"]
    if failed == 26:  # отдельная проверка условного знака всё ещё доступна
        expected.append("PI")
    assert [r["text"] for r in rows] == expected
    assert not failed or failed in calls


def test_disputed_case_and_punctuation_require_a_better_whole_reading(monkeypatch):
    best = ["‘Насос А1", "Фильтр,", "Из (Сети)", "‘Насос А3", "Грязевик,", "‘Бак’", "Клапан,"]
    second = ["Насос А!", "Фильтр.", "Из (сети)", "Насос А8", "Грязевик", "Бак", "Клапан,"]
    close = ["Насос А1", "Фильтр", "Из (сети)", "Насос А8", "Грязевик", "Бак", "Клапан"]
    attempts = [{i: (s, score) for i, s in enumerate(items)}
                for items, score in [(best, 84), (second, 67), (close, 90)]]
    attempts[-1][4] = ("Грязевик", 85)
    read = Mock(side_effect=attempts)
    monkeypatch.setattr(ocr, "_read", read)
    assert [t for _, t in ocr._labels(None, range(len(best)), False)] == [
        "Насос А1", "Фильтр", "Из (сети)", "‘Насос А3", "Грязевик,", "‘Бак’", "Клапан,"]
    assert read.call_count == 3
    read.side_effect = [*attempts[:2], OSError()]
    assert [t for _, t in ocr._labels(None, range(len(best)), False)] == best


def test_same_ink_only_confirms_unambiguous_repeated_code(monkeypatch):
    monkeypatch.setattr(ocr, "_last_ink", lambda d, box, paths: box)
    rows = [(1, "Ввод Ду1"), (1, "Вывод Ду1"), (1, "Узел Ду!"), (2, "Узел Ду!"),
            (1, "Текст слишкомдлинный"), (1, "Ду4?")]
    assert [text for _, text in ocr._confirm_codes(None, rows, [])] == [
        "Ввод Ду1", "Вывод Ду1", "Узел Ду1", "Узел Ду!", "Текст слишкомдлинный", "Ду4?"]
    rows.append((1, "Ввод Ду4"))
    assert list(ocr._confirm_codes(None, rows, [])) == rows


def test_mask_starts_at_last_word_and_ignores_page_coordinates():
    with pdf.open() as doc:
        p = doc.new_page()
        a, b, c = [pdf.Rect(x, 20, x + 2, 22) for x in (1, 9, 17)]
        for box in (a, b, c):
            p.draw_rect(box, color=None, fill=(0,))
        dl = p.get_displaylist()
        assert ocr._last_ink(dl, a | b, [a, b]) is None
        tail = b + (0, 0, .5, 0)
        other = c + (0, 0, .5, 0)
        mask = ocr._last_ink(dl, a | tail, [a, b, tail])
        assert mask and mask == ocr._last_ink(dl, other, [other])
        assert ocr._last_ink(dl, a, [c]) is None


def test_ordinal_requires_vertical_strokes_next_to_a_single_dash():
    line = pdf.Rect(0, 0, 30, 3)
    sticks = [pdf.Rect(x, 0, x + .5, 2.5) for x in [2, 3]]
    dash = pdf.Rect(4, 1, 6, 1.3)
    ink = [pdf.Rect(2, 50, 3, 51), pdf.Rect(0, 0, 1, 1), *sticks, dash]
    assert ocr._ordinal(line, "во /-ю ступень", ink) == "во II-ю ступень"
    for text in ["во 2-ю ступень", "II-В", "во /-ю ступень А-Б", "А-1"]:
        assert ocr._ordinal(line, text, ink) == text
    assert ocr._ordinal(line, "/-й", [dash]) == "/-й"
    assert ocr._ordinal(line, "/-й", sticks) == "/-й"


def test_choose_readable_text_and_prefer_matching_readings():
    assert ocr._choose([("управление xodu", 95), ("управление", 92)])[0] == "управление"
    assert ocr._choose([("Ду?", 94), ("Ду2", 91)])[0] == "Ду2"


def test_uncertain_vector_codes_share_one_retry_and_keep_confident_labels(monkeypatch):
    initial = {0: ("ХВС fy4", 69), 1: ("Контур Ду!", 68), 2: ("Линия А1", 92)}
    retry = {0: ("ХВС Ду4", 81), 1: ("Контур Ду1", 89), 2: ("Линия А7", 99)}
    read = Mock(side_effect=[initial, initial, initial, retry])
    monkeypatch.setattr(ocr, "_read", read)
    result = list(ocr._labels(None, range(3), True))
    assert result == [(0, "ХВС Ду4"), (1, "Контур Ду1"), (2, "Линия А1")]
    assert read.call_count == 4


def test_quad_contour_and_unreadable_refinement(monkeypatch):
    with pdf.open() as doc, pdf.open() as scratch:
        page = doc.new_page()
        _vector(page)
        existing = page.get_cdrawings()
        quad = ((55, 55), (57, 56), (55, 57), (57, 58))
        monkeypatch.setattr(page, "get_cdrawings", lambda: existing + [
            {"rect": (55, 55, 57, 58), "type": "f", "fill": (0,), "even_odd": False, "items": [("qu", quad)]}])
        assert ocr._contours(page, scratch)
        page.insert_text((36, 200), "Valve 100")
        monkeypatch.setattr(pdf.Page, "get_textpage_ocr", lambda p, **kw: p.get_textpage())
        monkeypatch.setattr(ocr, "refine", lambda *a: [_row(100, "PI")])
        assert preflight._ocr_lines(page, {})[0]["text"] == "Valve 100"


def test_ocr_preserves_manual_review_and_native_text(monkeypatch):
    with pdf.open() as doc:
        page = doc.new_page()
        _vector(page)
        native = dict(_row(80, "Существующая подпись"), y=79)
        data = {"lines": [{"pdf_page": 1, "has_image": False, "lines": [native]}]}
        monkeypatch.setattr(pdf.Page, "get_textpage_ocr", lambda p, **kw: p.get_textpage())
        monkeypatch.setattr(ocr, "_read", lambda *a: {0: ("Из тепловой сети", 89), 1: ("Клапан Ду1", 91),
                                                      2: ("Насос 2х", 70)})
        assert preflight._ocr_pages(doc, [1], data, pytest.fail) == [1]
        result = data["lines"][0]
        assert result["ocr"] and result["lines"][0] == native
        assert {r["text"] for r in result["lines"]} == {"Существующая подпись", "Клапан Ду1", "Насос 2х"}
