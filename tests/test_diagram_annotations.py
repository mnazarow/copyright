"""Пометки на малых схемах, в узких полях и на повернутых страницах."""
import pymupdf
import pytest

from app.pipeline import preflight


def finding(**overrides):
    return dict({"page": 1, "type": "Типографика", "src": "20mm", "bad": "20mm",
                 "fix": "20 mm", "note": "Уточнить единицы.", "rule": "unit"}, **overrides)


def review(tmp_path, doc, findings):
    src, result = tmp_path / "source.pdf", tmp_path / "annotated.pdf"
    doc.save(src)
    original = src.read_bytes()
    count = preflight.annotate(src, findings, result)
    assert src.read_bytes() == original
    with pymupdf.open(result) as marked:
        page = marked[0]
        assert page.rotation == doc[0].rotation and page.cropbox == doc[0].cropbox
        assert page.read_contents() == doc[0].read_contents()
        assert page.get_text("words") == doc[0].get_text("words")
        if page.get_images():
            assert page.get_pixmap(annots=False).samples == doc[0].get_pixmap(annots=False).samples
        return count, [(a.type[1], a.rect * page.rotation_matrix, a.vertices) for a in page.annots()]


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_small_ocr_label_is_highlighted_even_without_a_text_layer(tmp_path, angle):
    with pymupdf.open() as scan, pymupdf.open() as doc:
        tile = scan.new_page(width=30, height=10)
        tile.insert_text((2, 7), "20mm", fontsize=6)
        page = doc.new_page(width=300, height=140)
        page.insert_image((125, 62, 155, 72), pixmap=tile.get_pixmap(dpi=300))
        page.set_rotation(angle)
        at = [127, 64, 144, 70]
        f = finding(anchor=at, manual=True, ocr=True)
        count, notes = review(tmp_path, doc, [f])
    assert count == 1
    kind, _, vertices = notes[0]
    assert kind == "Highlight"
    assert vertices[0] == (127, 64) and vertices[-1] == (144, 70)


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_notes_on_a_small_crop_stay_visible_and_separate(tmp_path, angle):
    with pymupdf.open() as doc:
        page = doc.new_page(width=360, height=240)
        page.set_cropbox((32, 20, 256, 116))
        page.set_rotation(angle)
        count, notes = review(tmp_path, doc, [finding() for _ in range(14)])
        assert count == 0 and len(notes) == 14
        boxes = []
        for kind, rect, _ in notes:
            assert kind == "Text" and page.rect.contains(rect)
            assert not any(rect.intersects(other) for other in boxes)
            boxes.append(rect)


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_final_dot_is_the_one_at_the_end_of_the_writing_direction(tmp_path, angle):
    with pymupdf.open() as doc:
        page = doc.new_page(width=350, height=280)
        text = "1. Check 5.6. Pump."
        page.insert_text((130, 135), text, rotate=angle, fontsize=6)
        page.set_rotation(angle)
        anchor = page.get_text("dict")["blocks"][0]["lines"][0]["bbox"]
        dot = page.search_for(".")[-1]
        count, notes = review(tmp_path, doc, [finding(rule="list_end", src=text, anchor=anchor)])
        assert count == 1 and len(notes) == 1
        _, _, vertices = notes[0]
        assert vertices[0] == pytest.approx(dot.tl, abs=.001)
        assert vertices[-1] == pytest.approx(dot.br, abs=.001)


@pytest.mark.parametrize("angle", [90, 270])
def test_scanned_vertical_anchor_only_highlights_the_terminal_sign(tmp_path, angle):
    with pymupdf.open() as doc:
        page = doc.new_page(width=350, height=280)
        page.set_rotation(angle)
        line = pymupdf.Rect(30, 80, 160, 88)
        anchor = list(line * page.derotation_matrix)
        count, notes = review(tmp_path, doc, [finding(rule="list_end", src="Pump.", anchor=anchor, ocr=True)])
        assert count == 1
        vertices = notes[0][2]
        rect = pymupdf.Rect(*vertices[0], *vertices[-1]) * page.rotation_matrix
        assert rect.x1 == pytest.approx(line.x1) and rect.y0 == pytest.approx(line.y0)
        assert 0 < rect.width <= line.height


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_same_word_on_a_rotated_line_is_located_near_the_correct_edge(tmp_path, angle):
    with pymupdf.open() as doc:
        page = doc.new_page(width=350, height=280)
        page.insert_text((130, 135), "ABC space ABC", rotate=angle, fontsize=7)
        page.set_rotation(angle)
        first, last = page.search_for("ABC")
        anchor = page.get_text("dict")["blocks"][0]["lines"][0]["bbox"]
        parts = [{"box": anchor, "text": "ABC", "end": x} for x in (True, False)]
        count, notes = review(tmp_path, doc, [finding(rule="designation_break", break_parts=parts)])
        assert count == 1 and len(notes) == 1
        vertices = notes[0][2]
        assert vertices[0] == pytest.approx(last.tl, abs=.001)
        assert vertices[4] == pytest.approx(first.tl, abs=.001)


def test_clipped_and_invisible_annotation_bounds(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=310, height=180)
        page.set_cropbox((10, 10, 250, 150))
        page.set_rotation(90)
        items = [finding(break_boxes=[[-2, 45, 7, 55]]), finding(break_boxes=[[250, 145, 270, 160]])]
        count, notes = review(tmp_path, doc, items)
        assert count == 1
        assert notes[0][2][0] == (0, 45)
        assert notes[1][0] == "Text" and page.rect.contains(notes[1][1])
