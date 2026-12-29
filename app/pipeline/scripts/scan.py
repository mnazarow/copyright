"""Признаки скана для извлечения текста и технического контроля PDF."""
import re

# Простое число без подписи может оказаться значением в таблице.
_COUNT = r"\s*(?:из|/|of)\s*\d+"
PAGE_LABEL = re.compile(rf"(?:[-–—]\s*)?(?:(?:стр\.?|страница|page)\s*\d+(?:{_COUNT})?|"
                        rf"\d+{_COUNT})(?:\s*[-–—])?", re.IGNORECASE)
# В PDF маркер бывает отдельным текстовым фрагментом, в том числе из символьного шрифта.
LIST_MARK = re.compile(r"^\s*(?:([•‣∙·▪▫■□●◦◆►⁃\uf0a7\uf0b7])|([-–—])(?=\s|$)|(\d{1,3}|[А-ЯЁа-яё])[.)](?=\s|$))\s*")


def large_image(boxes, width, height):
    """Занимают ли изображения более 60% страницы, в том числе скан из полос."""
    if width <= 0 or height <= 0:
        return False
    limit = .6 * width * height
    parts = set()
    for x0, y0, x1, y1 in boxes:
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
        if x1 <= x0 or y1 <= y0:
            continue
        if (x1 - x0) * (y1 - y0) > limit:
            return True
        parts.add((x0, y0, x1, y1))
    if sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in parts) <= limit:
        return False
    # Пересечения, маски и повторное размещение считаем один раз. Ограниченная
    # сетка вместо растеризации страницы и попарного сравнения всех фрагментов.
    size = 200
    rows = [bytearray(size) for _ in range(size)]
    for x0, y0, x1, y1 in parts:
        start, end = round(size * x0 / width), round(size * x1 / width)
        mask = bytes([1]) * (end - start)
        for y in range(round(size * y0 / height), round(size * y1 / height)):
            rows[y][start:end] = mask
    return sum(map(sum, rows)) > .6 * size * size
