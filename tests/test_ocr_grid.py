"""Поиск мелких подписей на растровой странице до запуска OCR."""
from types import SimpleNamespace

import pymupdf

from app.pipeline.ocr_grid import clear_borders, grid, margins


def table(page):
    # Рамка листа и штамп продолжаются выше и ниже таблицы.
    page.draw_rect((20, 30, 400, 570))
    for y in [55, 80, 450, 480, 510]:
        page.draw_line((20, y), (400, y))
        page.insert_text((80, y - 8), "Outside table", fontsize=9)
    for x in [25, 110, 300, 395]:
        page.draw_line((x, 110), (x, 370))
    for y in [110, 150, 210, 260, 370]:
        page.draw_line((25, y), (395, y))
    for x, y, label in [(40, 128, "Symbol"), (125, 128, "Description"), (314, 128, "Type"),
                        (125, 173, "Regulating valve"), (125, 188, "with drive"), (125, 242, "Sensor")]:
        page.insert_text((x, y), label, fontsize=9)
    # Условные обозначения, рамка регулятора и горизонтальная линия.
    page.draw_circle((65, 182), 10)
    page.draw_rect((35, 225, 90, 235))
    page.draw_rect((312, 169, 377, 174), fill=(0, 0, 0))
    page.draw_line((315, 236), (330, 236), width=.5)
    page.insert_text((125, 340), "Tall merged cell", fontsize=9)


def test_scan_recovers_separate_lines_without_title_stamp_or_graphic_symbols():
    with pymupdf.open() as doc:
        table(doc.new_page(width=420, height=600))
        image = doc[0].get_pixmap(dpi=144)
        scan = doc.new_page(width=420, height=600)
        scan.insert_image(scan.rect, pixmap=image)
        rects = grid(scan)
        assert len(rects) == 6
        for box, (x, y) in zip(rects, [(40, 128), (125, 128), (314, 128), (125, 173), (125, 188), (125, 242)]):
            assert box.contains(pymupdf.Point(x + 5, y - 3))


def test_insufficient_grid_lines_and_dark_areas_are_not_a_table():
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.draw_rect((30, 50, 190, 500))
        page.insert_text((65, 200), "Photo", fontsize=8)
        page.draw_rect((220, 50, 380, 500), fill=(0, 0, 0))
        assert grid(page) == []


def test_grid_bounds_the_detection_bitmap_on_large_formats():
    assert grid(SimpleNamespace(rect=pymupdf.Rect())) == []
    with pymupdf.open() as doc:
        source = doc.new_page(width=4000, height=8000)

        def render(**kwargs):
            pic = source.get_pixmap(**kwargs)
            assert pic.width * pic.height <= 4_000_000
            return pic

        assert grid(SimpleNamespace(rect=source.rect, get_pixmap=render)) == []


def test_margins_recover_titles_and_adjacent_stamp_cells_inside_frame():
    with pymupdf.open() as doc:
        page = doc.new_page(width=420, height=600)
        table(page)
        page.insert_text((50, 590), "Outside frame", fontsize=11)
        page.insert_text((40, 551), "One", fontsize=10)
        page.draw_line((60, 530), (60, 565))
        page.insert_text((62, 551), "Two", fontsize=10)
        page.draw_line((220, 550), (220, 556))
        page.draw_line((255, 551), (263, 551))
        page.draw_line((250, 525), (258, 525))
        scan = page.get_pixmap(dpi=144)
        page = doc.new_page(width=420, height=600)
        page.insert_image(page.rect, pixmap=scan)
        rects = margins(page, grid(page))
        assert len(rects) == 8
        for rect, (x, y) in zip(rects, [(80, 47), (80, 72), (125, 340), (80, 442), (80, 472),
                                       (80, 502), (40, 551), (62, 551)]):
            assert rect.contains(pymupdf.Point(x + 5, y - 3))


def test_margins_without_table_or_frame():
    with pymupdf.open() as doc:
        page = doc.new_page(width=420, height=600)
        page.insert_text((50, 590), "Legend", fontsize=11)
        assert margins(page, []) == []
        assert margins(SimpleNamespace(rect=pymupdf.Rect()), [page.rect]) == []
        boxes = margins(page, [pymupdf.Rect(50, 50, 300, 400)])
        assert len(boxes) == 1
        assert boxes[0].contains(pymupdf.Point(55, 587))


def test_stamp_recovers_two_rows_alongside_a_single_centered_label():
    with pymupdf.open() as doc:
        page = doc.new_page(width=420, height=600)
        for x, y, label in [(40, 480, "First"), (40, 491, "Second"), (180, 486, "Other")]:
            page.insert_text((x, y), label, fontsize=10)
        boxes = margins(page, [pymupdf.Rect(40, 55, 380, 360)])
        assert len(boxes) == 3
        for box, (x, y) in zip(boxes, [(45, 477), (185, 483), (45, 488)]):
            assert box.contains(pymupdf.Point(x, y))


def test_antialiased_vertical_rule_does_not_enlarge_label_in_stamp():
    # Светлая кромка на пару тонов темнеет в пределах ячейки. Если
    # принять её фрагмент за букву, рамка захватит всю высоту ячейки.
    pic = pymupdf.Pixmap(pymupdf.csGRAY, (0, 0, 300, 600), False)
    pic.clear_with(255)
    pic.set_rect((90, 465, 93, 575), (0,))
    pic.set_rect((89, 465, 90, 575), (180,))
    pic.set_rect((89, 495, 90, 515), (170,))
    for x in (45, 54, 63, 72):
        pic.set_rect((x, 498, x + 5, 512), (20,))
    page = SimpleNamespace(rect=pymupdf.Rect(0, 0, 150, 300), get_pixmap=lambda **kwargs: pic)
    assert margins(page, [pymupdf.Rect(20, 50, 130, 200)]) == [pymupdf.Rect(22.5, 249, 38.5, 256)]


def test_clip_cleanup_removes_only_continuous_edges_and_keeps_adjacent_strokes():
    pic = pymupdf.Pixmap(pymupdf.csGRAY, (50, 60, 110, 90), False)
    pic.clear_with(255)
    pic.set_rect((52, 61, 54, 89), (0,))   # буква вплотную к левой рамке
    pic.set_rect((106, 60, 107, 90), (0,))  # штрих за просветом
    original = pic.samples
    pic.set_rect((50, 60, 52, 90), (100,))
    pic.set_rect((109, 60, 110, 90), (0,))
    clear_borders(pic)
    assert pic.samples == original


def test_clip_cleanup_keeps_solid_fill_and_unframed_labels():
    pic = pymupdf.Pixmap(pymupdf.csGRAY, (0, 0, 20, 36), False)
    pic.clear_with(0)
    clear_borders(pic)
    assert pic.samples == b"\0" * (20 * 36)
    pic.set_rect((0, 0, 20, 1), (255,))
    before = pic.samples
    clear_borders(pic)
    assert pic.samples == before


def test_clip_cleanup_skips_tiny_or_color_images():
    for cs, width in ((pymupdf.csGRAY, 3), (pymupdf.csRGB, 20)):
        pic = pymupdf.Pixmap(cs, (0, 0, width, 36), False)
        pic.clear_with(255)
        pic.set_rect((0, 0, 1, 36), (0,) * pic.n)
        before = pic.samples
        clear_borders(pic)
        assert pic.samples == before
