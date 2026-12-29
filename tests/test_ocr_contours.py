"""Разрешение неоднозначности в векторных надписях без словаря чертежа."""
import subprocess

import pymupdf as pdf

from app.pipeline.ocr_contours import settle


def page(*samples):
    """Раздельные контуры и их маски. OCR может вернуть иной текст."""
    found, ink, labels = [], [], {}
    for i, (text, shapes) in enumerate(samples):
        x, y = 1, i * 10
        line = pdf.Rect()
        for letter in shapes:
            if letter == " ":
                x += 5
                continue
            glyph = pdf.Rect(x, y, x + 4, y + 8)
            labels[x, y] = letter
            line.include_rect(glyph)
            ink.append(glyph)
            x += 5
        found.append((line, text))

    def mask(display, box, paths):
        key = "".join(labels[p.x0, p.y0] for p in paths)
        return key if "?" not in key else None

    return None, found, sorted(ink, key=lambda r: r.x0), mask


def run(*samples, read=None):
    display, found, ink, mask = page(*samples)

    def unexpected_call(*args):
        raise AssertionError("На однозначных словах вызывать OCR не следует")

    result = settle(display, found, ink, read or unexpected_call, mask)
    assert [b for b, _ in result] == [b for b, _ in found]
    return [s for _, s in result]


def test_standalone_digit_can_be_a_letter_repeated_in_adjacent_words():
    sample = ("8 воду входит", "в воду входит")
    assert run(sample) == ["в воду входит"]
    assert run(sample, ("7 воздух", "7 воздух"))[0] == sample[0]
    assert run(sample, ("Ду8", "Дув"))[0] == sample[0]
    assert run(("8 поток воды", "в поток воды"), ("вода", "вода"))[0] == "8 поток воды"
    assert run(("8 воду", "в воду"), ("вода", "вода"))[0] == "8 воду"
    assert run(("8 воду Ду1", "в воду Ду1"), ("вода", "вода"))[0] == "8 воду Ду1"
    assert run(("8 воду входит", "8 воду входит")) == ["8 воду входит"]
    assert run(("18 воду входит", "1в воду входит")) == ["18 воду входит"]
    assert run(("Г8 воду входит", "Гв воду входит")) == ["Г8 воду входит"]


def test_unaligned_or_missing_marks_require_no_additional_ocr():
    assert run(("1  метр", "1метр"), ("стена", "стн"), ("не", "??"),
               ("9 ток ток", "т ток ток")) == ["1  метр", "стена", "не", "9 ток ток"]


def test_conflicting_masks_require_both_independent_word_readings():
    def read(display, boxes, size, language):
        return {0: ("труба", 96), 1: ("бок", 90 if size == 17 else 89)}

    args = ("труба", "труба"), ("док", "бок")
    assert run(*args, read=read) == ["труба", "бок"]
    assert run(*args, read=lambda *_: {}) == ["труба", "док"]
    assert run(*args, read=lambda *_: {1: ("бок", 70)}) == ["труба", "док"]


def test_repeated_abbreviations_need_matching_ink_and_two_readings():
    words = "(ТО, ТВ, ГВС)"
    literal = "(T0, ТВ, ГВС) А0"
    pair = (literal, words + " А0")

    def read(display, boxes, size, language):
        assert len(boxes) == 2
        text = words if language == "rus" else "(TO, TB, ГВС)"
        return {0: (text, 95), 1: (text, 10)}

    assert run(pair, pair, read=read) == [words + " А0", literal]
    assert run(pair, pair, ("Т0", "ТО"))[:2] == [literal, literal]
    assert run(pair, (literal, literal)) == [literal, literal]
    assert run(("А0", "АО"), ("(А0, В2, В3)", "(АО, В2, В3)")) == ["А0", "(А0, В2, В3)"]


def test_suspiciously_wide_list_and_single_words_skip_ocr():
    long = "(ТО, " + "ГА, " * 35 + "РУ)"
    assert run((long, long), (long, long)) == [long, long]
    wide = "г" * 25
    assert run((wide, wide), ("ва", "га"), ("во", "го")) == [wide, "ва", "во"]
    assert len(run(*[("ва", "га"), ("го", "го")] * 40)) == 80


def test_failed_retry_keeps_initial_readings_even_if_first_scale_succeeded():
    args = ("труба", "труба"), ("док", "бок")

    def timeout(display, boxes, size, language):
        if language == "rus":
            return {1: ("бок", 98)}
        raise subprocess.TimeoutExpired("tesseract", 12)

    assert run(*args, read=timeout) == ["труба", "док"]

    def broken(*args):
        raise OSError()

    pair = ("(T0, ТВ, ГВС) А0", "(ТО, ТВ, ГВС) А0")
    assert run(pair, pair, read=broken) == [pair[0], pair[0]]
    display, found, ink, _ = page(*args)
    assert settle(display, found, ink, None, broken) is found


def test_excessive_overlap_cannot_multiply_the_cost_of_mask_rendering():
    display, found, ink, mask = page(("метр", "метр"))
    duplicated = found * 126
    assert settle(display, duplicated, ink * 10, None, mask) is duplicated
