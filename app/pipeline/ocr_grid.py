"""Рамки надписей в мелких ячейках сканированной таблицы."""
import re
from itertools import islice

import pymupdf

# Бинарная маска нужна только для разметки, текст распознается по оригиналу.
_INK = bytes([1] * 174 + [0] * 82)
# У сглаженной линейки край светлее середины. Для длинных непрерывных
# штрихов допускаем светло-серые пиксели, не меняя порог для букв.
_RULE = bytes([1] * 192 + [0] * 64)


def _groups(indices):
    """Непрерывные отрезки, обе границы включены."""
    spans = []
    for i in indices:
        if not spans or i != spans[-1][1] + 1:
            spans.append([i, i])
        else:
            spans[-1][1] = i
    return spans


def _pairs(items):
    # itertools.pairwise доступен только с Python 3.10.
    return zip(items, islice(items, 1, None))


def grid(page) -> list[pymupdf.Rect]:
    """Строки в ячейках таблицы с линейками, в координатах PDF."""
    extent = max(page.rect.width, page.rect.height)
    if extent <= 0:
        return []
    # Ограничиваем длинную сторону, в том числе на широкоформатных чертежах.
    scale = min(2, 2000 / extent)
    pic = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
    w, h = pic.width, pic.height
    mask = pic.samples.translate(_INK)
    line = re.compile(b"\x01{%d,}" % max(30, int(.27 * h)))
    edges = {}
    for x in range(w):
        hits = line.finditer(mask[x::w])
        longest = max(hits, key=lambda m: m.end() - m.start(), default=None)
        if longest:
            edges[x] = longest.span()

    rects = []
    for (x0, left), (right, x1) in _pairs(_groups(edges)):
        # Не принимать фон фотографии за вертикальные линейки.
        if right - left < max(10, .045 * w) or max(left - x0, x1 - right) > .01 * w:
            continue
        # Линии по краям страницы могут уходить в штамп под таблицей.
        # Ищем горизонтальные линии только на участке, общем обеим границам ячейки.
        lo = max(edges[left][0], edges[right][0])
        hi = min(edges[left][1], edges[right][1])
        left += 3
        right -= 2
        rows = [mask[y * w + left:y * w + right] for y in range(lo, hi)]
        borders = _groups(i for i, row in enumerate(rows) if row.count(1) > .9 * len(row))
        if len(borders) < 4:
            continue
        for (_, top), (bottom, _) in _pairs(borders):
            if bottom - top > .15 * h:
                continue
            for a, b in _groups(i for i in range(top + 2, bottom - 1) if 1 in rows[i]):
                height = b - a + 1
                if not 4 <= height <= .033 * h:
                    continue
                band = rows[a:b + 1]
                start = left + min(row.index(1) for row in band)
                end = left + max(row.rindex(1) for row in band) + 1
                # Исключаем значки, длинные штрихи и рамки со сплошными боковыми гранями.
                width = end - start
                if (width > 2.2 * height and b"\x01" * (width // 2) not in b"\x00".join(band)
                        and not all(row[start - left] and row[end - left - 1] for row in band)):
                    rects.append(pymupdf.Rect(start, lo + a, end, lo + b + 1) / scale)
    return sorted(rects, key=lambda r: (r.y0, r.x0))


def margins(page, table) -> list[pymupdf.Rect]:
    """Заголовок, легенда и штамп над и под уже найденной таблицей."""
    extent = max(page.rect.width, page.rect.height)
    if not table or extent <= 0:
        return []
    scale = min(2, 2000 / extent)
    pic = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
    w, h = pic.width, pic.height
    samples = pic.samples
    mask = samples.translate(_RULE)
    ink = bytearray(samples.translate(_INK))
    # Убираем линейки только из маски. Вертикальные границы нужны,
    # чтобы подписи соседних ячеек штампа не сливались в одну строку.
    rule = re.compile(b"\x01{26,}")
    walls = bytearray(len(mask))
    bottom = 0
    for x in range(w):
        for hit in rule.finditer(mask[x::w]):
            first, last = hit.span()
            column = slice(first * w + x, last * w + x, w)
            ink[column] = bytes(last - first)
            walls[column] = b"\x01" * (last - first)
            if last - first > .8 * h:
                bottom = max(bottom, last)
    for hit in rule.finditer(mask):
        ink[hit.start():hit.end()] = bytes(hit.end() - hit.start())

    lo = min(r.y0 for r in table) * scale - 18
    hi = max(r.y1 for r in table) * scale + 18
    rows = _groups(y for y in range(bottom or h) if not lo < y < hi and 1 in ink[y*w:y*w+w])
    rects = []
    for a, b in rows:
        height = b - a + 1
        if not 11 <= height <= .05 * h:
            continue
        bands = _groups(x for x in range(w) if 1 in ink[a*w+x:b*w+w+x:w])
        mid = (a + b) // 2 * w
        start = bands[0][0]
        for (_, prev), (x, _) in _pairs(bands + [[w + height, w + height]]):
            if x - prev <= height * .8 and 1 not in walls[mid+prev:mid+x]:
                continue
            # В соседней колонке штампа одна надпись может быть
            # на уровне двух коротких строк. Разделяем их повторно.
            spans = _groups(y for y in range(a, b + 1) if 1 in ink[y*w+start:y*w+prev+1])
            for top, end in spans:
                if end - top < 10:
                    continue
                band = [ink[y*w+start:y*w+prev+1] for y in range(top, end + 1)]
                left = start + min(row.index(1) for row in band)
                right = start + max(row.rindex(1) for row in band) + 1
                if right - left > 4:
                    rects.append(pymupdf.Rect(left, top, right, end + 1) / scale)
            start = x
    return sorted(rects, key=lambda r: (r.y0, r.x0))


def clear_borders(pix):
    """Убрать из серого фрагмента для OCR боковые линейки, попавшие в отступ."""
    w, h = pix.width, pix.height
    limit = min(h // 6, w // 4)
    if pix.n != 1 or not limit:
        return
    mask = pix.samples.translate(_RULE)
    # Останавливаемся на первом просвете. Штрихи внутри строки и буквы,
    # не доходящие до верхней или нижней кромки, остаются нетронуты.
    for start, step in ((0, 1), (w - 1, -1)):
        for i in range(limit + 1):
            column = start + step * i
            if 0 in mask[column::w]:
                if i:
                    left = pix.x if start == 0 else pix.x + w - i
                    pix.set_rect(pymupdf.IRect(left, pix.y, left + i, pix.y + h), (255,))
                break
