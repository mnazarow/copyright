"""Дополнительное чтение мелких подписей чертежей в координатах исходного PDF."""
import re
import subprocess
from collections import Counter, defaultdict
from contextlib import suppress

import pymupdf as pdf

from . import ocr_contours, ocr_grid

# Ограничиваем работу на сложных чертежах. Повышаем разрешение отдельных
# строк, не создавая многогигабайтное изображение всей страницы.
_MAX_ROWS = 200
_MAX_ASPECT = 55
_OCR_ERRORS = (OSError, subprocess.SubprocessError, RuntimeError, TypeError, ValueError)
_CODE = re.compile(r"(?<!\w)(?:[А-ЯЁA-Za-zа-яё]{1,4}\d+|\d+[xх])\b")
_ORDINAL = re.compile(r"(?<!\S)[/|!\[Il]{1,3}(?=-(?:ю|я|й|е|го|му|ая|ой|ые)\b)")


def _groups(ink):
    """Собираем залитые контуры букв. Зазор меньше кегля отделяет соседние выноски."""
    boxes = []
    for r in sorted(ink, key=lambda a: a.x0):
        for line in reversed(boxes):
            overlap = min(r.y1, line.y1) - max(r.y0, line.y0)
            if r.x0 - line.x1 < .85 * max(line.height, r.height) and overlap > .5 * min(line.height, r.height):
                line.include_rect(r)
                break
        else:
            boxes.append(pdf.Rect(r))
    return sorted(boxes, key=lambda a: (a.y0, a.x0))


def _contours(page, scratch):
    # Штрихи труб, выносок и рамок проходят прямо поверх букв.
    # Собираем только мелкие залитые контуры на отдельной странице.
    ink = []
    for path in page.get_cdrawings():
        box = pdf.Rect(path["rect"])
        if (path["type"] == "f" and max(path["fill"]) < .4 and .1 < box.height <= 6
                and box.width <= 6 and page.rect.contains(box)):
            ink.append((box, path))
    if not 20 <= len(ink) <= 5000:
        return None
    rows = _groups(box for box, _ in ink)
    labels = [r for r in rows if 4 <= r.width / r.height <= _MAX_ASPECT]
    if len(labels) < 3:
        return None
    marks = [r for r in rows if .75 < r.width / r.height < 3 and r.height > 1.25]
    layer = scratch.new_page(width=page.rect.width, height=page.rect.height)
    shape = layer.new_shape()
    for _, path in ink:
        for item in path["items"]:
            if item[0] == "l":
                shape.draw_line(*item[1:])
            elif item[0] == "c":
                shape.draw_bezier(*item[1:])
            elif item[0] == "re":
                shape.draw_rect(item[1])
            else:  # qu
                shape.draw_quad(item[1])
        shape.finish(color=None, fill=(0,), even_odd=path["even_odd"])
    shape.commit()
    return layer.get_displaylist(), labels, marks, sorted((r for r, _ in ink), key=lambda r: r.x0)


def _strip(display, boxes, size, clean=False):
    """Один лист для одного вызова Tesseract. Каждая строка в своей полосе."""
    width = int(size * (2 + max(r.width / r.height for r in boxes))) + 4
    stride = size * 2
    sheet = pdf.Pixmap(pdf.csGRAY, (0, 0, width, stride * len(boxes)), False)
    sheet.clear_with(255)
    for i, r in enumerate(boxes):
        pad = .13 * r.height
        scale = size / r.height
        pix = display.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY,
                                 clip=r + (-pad, -pad, pad, pad))
        if clean:
            ocr_grid.clear_borders(pix)
        pix.set_origin(size, i * stride + size // 3)
        sheet.copy(pix, pix.irect)
    return sheet.tobytes()


def _read(display, boxes, size, lang, symbols=False, clean=False):
    args = ["tesseract", "stdin", "stdout", "-l", lang, "--psm", "6"]
    if symbols:
        args.extend(["-c", "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"])
    result = subprocess.run([*args, "tsv"], input=_strip(display, boxes, size, clean),
                            capture_output=True, timeout=12, check=True)
    rows = defaultdict(list)
    for row in result.stdout.decode().splitlines():
        cols = row.split("\t")
        if len(cols) == 12 and cols[0] == "5" and cols[11].strip():
            i = (int(cols[7]) + int(cols[9]) // 2) // (2 * size)
            rows[i].append((cols[11], float(cols[10])))
    return {i: (" ".join(t for t, _ in words), sum(c for _, c in words) / len(words))
            for i, words in rows.items()}


def _choose(options, terms=None):
    # Код с явно распознанными цифрами предпочтительнее нечитаемой
    # пунктуации. Никогда не достраиваем недостающие знаки по догадке.
    def quality(pair):
        text, score = pair
        if _CODE.search(text):
            score += 10
        if terms is not None:
            # Сравниваем целые чтения, не составляем новую строку по словам.
            # Поддержка слов из других ячеек разрешает близкие оценки OCR.
            words = _words(text)
            if words and words <= terms:
                score += 7
        elif sum(candidate == text for candidate, _ in options) > 1:
            score += 2
        if re.search(r"[а-яё]", text) and re.search(r"[a-z]|\d[а-яё]{2,}", text):
            score -= 12
        return score

    return max(options, key=quality)


def _words(text):
    return set(re.findall(r"\b[а-яё]{5,}\b", text.lower()))


def _repeated_terms(attempts):
    """Слово надёжно прочитано хотя бы в двух разных строках листа."""
    by_line = defaultdict(Counter)
    for attempt in attempts:
        for i, (text, score) in attempt.items():
            if score >= 60:
                by_line[i].update(_words(text))
    counts = Counter(word for row in by_line.values() for word, hits in row.items() if hits >= 2)
    return {word for word, count in counts.items() if count >= 2}


def _stamp_choice(readings, terms):
    # Одна буква, даже с высокой оценкой, легко оказывается фрагментом
    # рамки. Сначала сверяем независимые чтения коротких значений.
    short = Counter(text for text, score in readings if score >= 60 and re.fullmatch("[А-ЯЁA-Z0-9]{1,2}", text))
    text, score = _choose(readings, terms)
    if len(re.findall(r"\w", text)) < 3:
        confirmed = [value for value, votes in short.items() if votes >= 2]
        if len(confirmed) == 1:
            return confirmed[0]
        return None
    return text if score >= 45 else None


def _captions(display, boxes):
    # Штамп и легенда: оставляем проход по оригиналу. Дополнительно
    # убираем сплошные боковые линейки только на временных изображениях.
    attempts = [_read(display, boxes, 20, "rus")]
    with suppress(*_OCR_ERRORS):
        for size, lang in [(17, "rus+eng"), (18, "rus"), (23, "rus"), (26, "rus")]:
            attempts.append(_read(display, boxes, size, lang, clean=True))
    terms = _repeated_terms(attempts)
    for i, box in enumerate(boxes):
        text = _stamp_choice([a.get(i, ("", -1)) for a in attempts], terms)
        if text:
            yield box, text


def _last_ink(display, line, ink):
    """Маска последнего слова без привязки к его координатам на странице."""
    box = pdf.Rect()
    for r in ink:
        if line.contains(r):
            if r.x0 - box.x1 > .32 * line.height:
                box = pdf.Rect()
            box.include_rect(r)
    if not .5 * box.height < box.width < 6 * box.height:
        return None
    scale = 32 / box.height
    matrix = pdf.Matrix(scale, 0, 0, scale, -scale * box.x0, -scale * box.y0)
    pix = display.get_pixmap(matrix=matrix, clip=box, colorspace=pdf.csGRAY)
    samples = pix.samples
    width = int(box.width * scale)
    start = -pix.y * pix.stride - pix.x
    mask = b"".join(samples[i:i + width] for i in range(start, start + 32 * pix.stride, pix.stride))
    bits = mask.translate(bytes([1] * 138 + [0] * 118))
    return bits if 0 in bits and 1 in bits else None


def _confirm_codes(display, found, ink):
    # Одинаковая надпись в разных узлах схемы распознаётся по-разному.
    # Уточняем только по совпадающим маскам, при единственном варианте
    # кода, подтверждённом хотя бы в двух местах. Разные числа не заменяем.
    masks = [_last_ink(display, box, ink) for box, _ in found]
    votes = defaultdict(list)
    for key, (_, text) in zip(masks, found):
        word = text.split()[-1]
        if key and _CODE.fullmatch(word):
            votes[key].append(word)
    for key, (box, text) in zip(masks, found):
        words = votes.get(key, [])
        if len(words) >= 2 and len(set(words)) == 1 and not text[-1].isdigit():
            prefix, space, last = text.rpartition(" ")
            if len(last) <= len(words[0]) + 1 and not re.search(r"\d", last):
                text = prefix + space + words[0]
        yield box, _ordinal(box, text, ink)


def _ordinal(box, text, ink):
    # Наклонные римские I в «II-й» сливаются в один слеш. Число штрихов
    # берём с чертежа, только у отдельного слова с единственным дефисом.
    token = _ORDINAL.search(text)
    if not token or text.count("-") != 1:
        return text
    sticks = 0
    for r in ink:
        if not box.contains(r):
            continue
        if r.width > 3.5 * r.height and r.width > .25 * box.height:
            if 1 <= sticks <= 3:
                return text[:token.start()] + "I" * sticks + text[token.end():]
            break
        if r.height > .65 * box.height and r.width < .36 * r.height:
            sticks += 1
        else:
            sticks = 0
    return text


def _disputed_variant(text, readings):
    # Есть разногласие о знаке на краю подписи или о регистре. Предполагаемый
    # вариант не выдаём без независимого распознавания всей строки.
    if (text.startswith("‘") and "’" not in text
            and any(s and not s.startswith("‘") for s, _ in readings)):
        return text[1:]
    if text.endswith(",") and any(s.rstrip(".") == text[:-1] for s, _ in readings):
        return text[:-1]
    for s, _ in readings:
        if s != text and s.lower() == text.lower():
            return s
    return None


def _labels(display, boxes, vector):
    attempts = [_read(display, boxes, 17 if vector else 19, "rus+eng"), _read(display, boxes, 20, "rus")]
    retry = None
    if vector:
        try:
            attempts.append(_read(display, boxes, 26, "rus"))
        except _OCR_ERRORS:
            retry = {}
    details = None
    for i, box in enumerate(boxes):
        readings = [a.get(i, ("", -1)) for a in attempts]
        text, score = _choose(readings)
        # На мелких контурах при одном масштабе «Ду» может стать «fy».
        # Дополнительный проход делаем один раз и используем только
        # для сомнительных строк. Уверенные результаты сохраняем.
        if vector and score < 80:
            if retry is None:
                retry = {}
                with suppress(*_OCR_ERRORS):
                    retry = _read(display, boxes, 24, "rus")
            readings.append(retry.get(i, ("", -1)))
            text, score = _choose(readings)
        if score >= 45 and len(re.findall(r"\w", text)) >= 3:
            variant = _disputed_variant(text, readings)
            if variant:
                if details is None:
                    details = {}
                    with suppress(*_OCR_ERRORS):
                        details = _read(display, boxes, 28, "rus+eng")
                confirmed, confidence = details.get(i, ("", -1))
                if confirmed == variant and confidence >= max(80, score + 2):
                    text = confirmed
            yield box, text


def _symbols(display, boxes):
    # Короткие обозначения внутри окружностей легко спутать с самими
    # знаками арматуры. Оставляем совпадения на двух масштабах.
    first, second = (_read(display, boxes, size, "eng", True) for size in (24, 32))
    for i, box in enumerate(boxes):
        a, score = first.get(i, ("", -1))
        b, other = second.get(i, ("", -1))
        if a == b and max(score, other) >= 15 and re.fullmatch(r"[A-Z]{2,4}", a):
            yield box, a


def _merge(lines, found):
    # Общий проход остаётся источником подписей вне уточнённых областей.
    result = []
    area = pdf.Rect()
    for box, _ in found:
        area.include_rect(box)
    for row in lines:
        r = pdf.Rect(row["x"], row["y"], row["right"], row["y"] + row["height"])
        # Крупная рамка первого прохода часто охватывает две соседние
        # строки либо захватывает часть самого рисунка.
        if any((r & box).get_area() > .35 * min(r.get_area(), box.get_area())
               and r.width < box.width * 2 for box, _ in found):
            continue
        if (area.contains(r.tl + (r.br - r.tl) / 2)
                and not re.search(r"\w{3,}|\d|[A-ZА-Я]{2}", row["text"])):
            continue
        result.append(row)
    for i, (r, text) in enumerate(found):
        result.append({"block": -i - 1, "line": 0, "last": True, "text": text,
                       "x": round(r.x0, 2), "right": round(r.x1, 2),
                       "y": round(r.y0, 2), "height": round(r.height, 2)})
    return sorted(result, key=lambda row: (row["y"], row["x"]))


def refine(page, original, lines):
    """Не терять общий OCR при недоступности CLI или неполном результате."""
    if page.rotation or "has_image" not in original:
        return lines
    try:
        with pdf.open() as scratch:
            vector = not original["has_image"]
            if vector:
                parts = _contours(page, scratch)
                if not parts:
                    return lines
                display, boxes, symbols, ink = parts
            else:
                boxes = [r for r in ocr_grid.grid(page) if 0 < r.width <= r.height * _MAX_ASPECT]
                if len(boxes) < 3:
                    return lines
                display, symbols = page.get_displaylist(), []
            if len(boxes) > _MAX_ROWS:
                return lines
            found = list(_labels(display, boxes, vector))
            if len(found) < max(3, len(boxes) * .6):
                return lines
            if vector:
                found = list(_confirm_codes(display, found, ink))
                found = ocr_contours.settle(display, found, ink, _read, _last_ink)
            # Отказ дополнительной проверки не отменяет успешно прочитанные строки.
            with suppress(*_OCR_ERRORS):
                if not vector:
                    extra = [r for r in ocr_grid.margins(page, boxes) if 0 < r.width <= r.height * _MAX_ASPECT]
                    if 0 < len(extra) <= _MAX_ROWS - len(boxes):
                        found.extend(_captions(display, extra))
                elif 0 < len(symbols) <= _MAX_ROWS:
                    found.extend(_symbols(display, symbols))
            return _merge(lines, found)
    except _OCR_ERRORS:
        return lines
