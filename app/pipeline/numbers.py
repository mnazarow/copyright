"""Числа в характеристиках изделий, таблицах и языковых версиях каталога."""
import math
import re

SPACE = "[ \u00a0\u202f\u2009]"
# Одинаковые границы единиц для десятичных дробей, пробелов и размеров.
# В «м³/ч» исправление нужно перед м³, дробная часть единицы не изменяется.
UNIT = (r"(?:(?:мм|см|дм|м)[²³]?|мкм|км|МПа|кПа|Па|бар|кг|°[СC]|кВт|МВт|шт|Вт|кГц|МГц|Гц|"
        r"мл|л|кВ|мВ|В|мА|А|об/мин)")
SIGN = rf"(?:[+−-]{SPACE}?)?"
# Перед числом ставится (?<![\w.,]), чтобы дефис внутри «10-20» не означал минус.
NUM_RU = rf"{SIGN}(?:\d{{1,3}}(?:{SPACE}\d{{3}})+|\d+)(?:[.,]\d+)?"
NUM_EN = rf"{SIGN}(?:\d{{1,3}}(?:(?:{SPACE}|,)\d{{3}})+|\d+)(?:\.\d+)?"


def number(raw, lang="ru"):
    """В русском тексте запятая десятичная, в английском разделяет разряды."""
    value = re.sub(SPACE, "", str(raw).strip()).replace("−", "-")
    value = value.replace(",", "" if lang == "en" else ".")
    try:
        n = float(value)
    except ValueError:
        return None
    return n if math.isfinite(n) else None


def matched_number(match, lang="ru"):
    """У правой границы диапазона «10 - 20» учитываем дефис как разделитель."""
    value = match.group(1)
    if value.startswith("-"):
        prev = match.start(1) - 1
        while prev >= 0 and match.string[prev] in " \u00a0\u202f\u2009":
            prev -= 1
        if prev >= 0 and match.string[prev].isdigit():
            # Цифры в конце «SPL-1010 -15 °С» относятся к артикулу, а не к диапазону.
            while prev >= 0 and (match.string[prev].isdigit() or match.string[prev] in ",."):
                prev -= 1
            if prev >= 0 and match.string[prev] in "+−-":
                prev -= 1
            if prev < 0 or not match.string[prev].isalnum():
                value = value[1:]
    return number(value, lang)
