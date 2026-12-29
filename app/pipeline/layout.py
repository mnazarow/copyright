"""Пунктуация перечислений и контроль фактических стыков строк в макете."""
import re
from collections import Counter

from .autofix import hit
from .common import norm
from .numbers import UNIT
from .scripts.scan import LIST_MARK as _MARK
from .scripts.scan import PAGE_LABEL

_SECTION = re.compile(r"^\d{1,3}\.\s+(?:Раздел|Глава|Правила|Общие положения|Общие сведения|Содержание|"
                      r"Назначение|Технические характеристики|Требования безопасности|Порядок|Приложение)\b", re.IGNORECASE)
# На сканах квадратный маркер часто превращается в точку, кавычку или плюс.
_OCR_MARK = re.compile(r'^[."„“>+*¢](?=\s|$)\s*')
_INK_MARK = re.compile(r"^.\s*")
_OCR_CODE = re.compile(r"(?<!\w)\d{2,}(?:[.,-]\d+){2,}[-‐‑]$")
_ABBR = re.compile(r"(?:\b(?:мм|см|шт|мл|мин|сек|др|рис|табл|т\.\s*д|т\.\s*п|пр|руб|гг?)|\b[А-ЯЁ])\.$", re.IGNORECASE)
_MEASURE_END = re.compile(rf"\d\s*(?!шт\.){UNIT}\.$")
_WORD = re.compile(r"(?<![\w-])([А-ЯЁа-яё]+)[-\u00ad‐]$")
_SUFFIX = re.compile(r"^([а-яё]+|[А-ЯЁ]+)(?![\w-])")
_STANDARD = r"(?:ГОСТ(?:\s+[РP])?(?:\s+(?:ИСО|МЭК|ISO|IEC))?|ТУ(?:\s+РФ)?|ОСТ|СТО|СП|СНиП|ISO|DIN|EN|IEC|МЭК)"
_CODE = re.compile(rf"(?<!\w)(?:{_STANDARD}\s+(?:[А-ЯA-Z]+\s+)?\d[\d.\-‐‑–]*|\d{{2,}}(?:[.\-‐‑–]\d+){{2,}})[-‐‑–\u00ad]$")
_DATE = re.compile(r"(?:\d{1,2}\.\d{1,2}\.\d{4}|\d{4}-\d{2}-\d{2})")


def _adjacent(left, right, same_row=False):
    """Переход на соседнюю строку той же колонки. OCR может не давать координат."""
    if "x" not in left or "x" not in right:
        if "y" not in left or "y" not in right:
            return not same_row or left.get("block") == right.get("block")
        dy = right["y"] - left["y"]
        return abs(dy) < 3 if same_row else 0 < dy < 32
    h = max(left["height"], right["height"], 1)
    dy = right["y"] - left["y"]
    if same_row:
        return abs(dy) < h * .55 and -h * .2 <= right["x"] - left["right"] < 4 * h
    return .35 * h < dy < 2.2 * h and abs(left["x"] - right["x"]) <= 4 * h


def _tabbed_ending(left, right):
    """Writer иногда выдает последнее слово после табуляции отдельной строкой PDF."""
    return ("x" in left and "x" in right and "block" in left and left["block"] == right.get("block")
            and left["y"] == right["y"] and left["height"] == right["height"]
            and 0 <= right["x"] - left["right"] < left["height"]
            and bool(_MARK.match(left["text"])) and left["text"][-1].isalpha()
            and bool(re.fullmatch(r"[а-яё][а-яё-]*\.", right["text"].strip())))


def _line_order(lines):
    """Маркеры могут быть отрисованы одним слоем до или после всего текста."""
    if not all("x" in r for r in lines):
        yield from lines
        return
    band = []
    for row in sorted(lines, key=lambda r: r["y"]):
        if band and row["y"] - band[0]["y"] >= .55 * max(band[0]["height"], row["height"], 1):
            yield from sorted(band, key=lambda r: r["x"])
            band = []
        band.append(row)
    yield from sorted(band, key=lambda r: r["x"])


def _rows(lines, ocr):
    out = []
    for ln in _line_order(lines):
        t = ln["text"].strip()
        if not t:
            continue
        if (out and _adjacent(out[-1], ln, True) and
                (_MARK.fullmatch(out[-1]["text"]) or (ocr and _OCR_MARK.fullmatch(out[-1]["text"]))
                 or (out[-1].get("bullet") and len(out[-1]["text"]) == 1)
                 or _tabbed_ending(out[-1], ln)
                 or (ocr and "x" in ln and out[-1]["block"] == ln["block"]
                     and ln["x"] - out[-1]["right"] < ln["height"]))):
            out[-1].update(text=out[-1]["text"] + " " + t, right=ln.get("right"))
            if ocr:
                out[-1]["last_box"] = ln.get("last_box")
        else:
            out.append(dict(ln, text=t))
    return out


def _pairs(rows):
    """Соседние строки без копирования среза, в том числе на Python 3.9."""
    for i in range(1, len(rows)):
        yield rows[i - 1], rows[i]


def _columns(rows):
    """В PDF две колонки иногда записаны по горизонтали через строку."""
    if not all("x" in row for row in rows):
        return rows
    ordered = sorted(rows, key=lambda r: (r["y"], r["x"]))
    if not any(abs(a["y"] - b["y"]) < a["height"] and abs(a["x"] - b["x"]) > 4 * a["height"]
               for a, b in _pairs(ordered)):
        return rows
    # Соединяем близкие по вертикали строки с ближайшим подходящим левым краем.
    # Широкий интервал, заголовки и соседние колонки разрывают цепочку.
    chains, active = [], []
    for row in ordered:
        y = row["y"]
        active = [c for c in active if y - c[-1]["y"] < 2.2 * max(c[-1]["height"], row["height"])]
        if len(active) > 32:
            # Таблица или схема с множеством коротких подписей. Не меняем порядок
            # и не сравниваем квадратично все подписи одной горизонтали.
            return rows
        chain = min((c for c in active if _adjacent(c[-1], row)),
                    key=lambda c: abs(c[-1]["x"] - row["x"]), default=None)
        if chain is None:
            chain = []
            chains.append(chain)
            active.append(chain)
        chain.append(row)
    return [row for chain in chains for row in chain]


def _kind(m):
    if not m:
        return None
    return "number" if m[3] and m[3].isdigit() else "letter" if m[3] else m[1] or m[2]


def _ending(page, lines, n, last, marker, continued=False):
    # Выделение с контекстом исключает замену другой точки в том же пункте.
    pg, ocr = page["pdf_page"], page.get("ocr", False)
    text = " ".join(lines)
    if not text.endswith((".", ",") if ocr else ".") or text.endswith(("..", "….")):
        return
    # В «10 см.» точка завершает пункт, а в «см.» или «5 шт.» относится к сокращению.
    if _ABBR.search(text) and not _MEASURE_END.search(text):
        return
    # Сохраняем неразрывные пробелы. При чередовании колонок сквозной цитаты в PDF нет.
    local = len(lines) > 1 and norm(text) not in page["source_text"]
    if local:
        text = lines[-1]
    words = list(re.finditer(r"\S+", text))
    src = text[words[-10].start():] if len(words) >= 10 else text
    bad = text[words[-2].start():] if len(words) >= 2 else text
    good = bad[:-1] + ";"
    item = hit("list_end", pg, src, bad, good, "Пунктуация",
               "По принятому оформлению в конце промежуточного пункта списка нужна точка с запятой. "
               "Точка остается в конце последнего пункта.", group=("list_end", pg, n), clause="список", row=last)
    if ocr:
        item["note"] += " Проверьте знак по изображению. В тексте OCR точка и запятая могут быть перепутаны."
    if continued:
        item["note"] += f" Начало пункта на стр. {pg - 1}."
    if continued or local or ocr:
        item["manual"] = True
    item["marker"] = marker[0].strip()
    item["exact"] = (src, bad, src[:-1] + ";", good)
    return item


_VOWELS = set("аеёиоуыэюя")
_CONSONANTS = set("бвгджзклмнпрстфхцчшщ")
# Не делаем категоричного вывода на возможном стыке приставки и корня или двух основ.
_PREFIX = {
    "без", "бес", "воз", "вос", "вз", "вс", "вы", "до", "за", "из", "ис", "меж", "над", "низ", "нис",
    "об", "от", "под", "пред", "перед", "раз", "рас", "роз", "рос", "через", "сверх", "контр", "пост",
    "дез", "транс", "супер", "межъ", "подо", "со", "по", "при", "пере", "про", "пре", "на", "во", "отъ",
    "обо", "изо", "не",
}
_COMPOUND = {
    "двух", "трех", "трёх", "четырех", "четырёх", "спец", "сан", "гос", "дет", "мед", "тех", "пром", "зам",
    "глав", "зав", "ново", "авто", "электро", "водо", "тепло", "гидро", "газ", "пар", "строй", "энерго",
    "насос", "бойлер", "бак", "парк", "бизнес", "пресс", "интернет", "онлайн", "веб", "мини", "микро",
    "макси", "насосно", "северо", "юго", "восточно", "западно",
}
# В сочетаниях с приложением могут склоняться обе части (завода-изготовителя).
_NOUN = re.compile(r"(?:завод|инженер|врач|слесарь?|техник|монтажник|производитель?|поставщик|"
                   r"заказчик|предприяти|организаци|фирм|компани|вагон|кран|шкаф|блок|прибор|"
                   r"датчик|клапан|фильтр|счетчик|счётчик|мотор|сервис|станок|кабель?|проект)"
                   r"(?:а|я|у|ю|е|ы|и|ом|ем|ов|ей|ам|ям|ами|ями|ах|ях|й|ой|ий)?$")
_HYPHENATED = re.compile(r"(?<!\w)[а-яё]+[-‐‑][а-яё]+(?!\w)", re.IGNORECASE)
_MODEL = re.compile(r"(?<![\w-])(?:[A-ZА-ЯЁ]{2,10}[\dA-ZА-ЯЁ.]*|[A-ZА-ЯЁ]+\d+)[-‐‑]$")
_DESIGNATION = re.compile(rf"\b{_STANDARD}(?:\s+[А-ЯA-Z])?$")
_STD_NUMBER = re.compile(r"^(?:(?:Р|P)\s+)?(?:(?:ИСО|МЭК|ISO|IEC)\s+)?\d+(?:[-‐‑.]\d+)*(?!\w)")
_TU_NUMBER = re.compile(r"^(?:РФ\s+)?\d+(?:[-‐‑.]\d+)*(?!\w)")
_ENDING = re.compile(r"(?<!\w)\d+[-‐‑]$")
_NOUN_SUFFIX = re.compile(r"(?:ом|ем|ам|ям|ах|ях|ов|ев|ей|ами|ями|ировк(?:а|и|е|у|ой|ою|ам|ами|ах))")


def _error(left, right):
    """Бесспорные нарушения правил переноса (§§ 211–217 академического справочника)."""
    a, b = left.lower(), right.lower()
    if len(a) == 1 or len(b) == 1:
        return "На одной из строк осталась одна буква."
    if b[0] in "ьъ" or (b[0] == "й" and a[-1] in _VOWELS):
        return "Знак или буква «й» оторваны от предыдущей буквы."
    if not (_VOWELS.intersection(a) and _VOWELS.intersection(b)):
        return "В одной из частей слова нет гласной."
    if a in _PREFIX:
        return None
    # «Насос-агрегат» пишется через дефис. В «насос-ом» и «блок-ировку»
    # на следующую строку вынесли окончание или суффикс того же слова.
    if (a in _COMPOUND or _NOUN.fullmatch(a)) and not _NOUN_SUFFIX.fullmatch(b):
        return None
    if a[-1] in _CONSONANTS and b[0] in _VOWELS:
        return "Гласная оторвана от предшествующей согласной."
    if (a[-1] == a[-2] and a[-1] in _CONSONANTS) or (b[0] == b[1] and b[0] in _CONSONANTS):
        return "Удвоенные согласные внутри слова нужно разделить."
    return None


def _break_location(row, part, end):
    word_box = row.get("last_box" if end else "first_box")
    if word_box:
        return {"break_boxes": [word_box]}
    if "x" in row:
        box = [row["x"], row["y"], row["right"], row["y"] + row["height"]]
        return {"break_parts": [{"box": box, "text": part, "end": end}]}
    return {}


def _split(page, a, b, n, compounds, following=None):
    pg = page["pdf_page"]
    ocr = page.get("ocr", False) or (following or {}).get("ocr", False)
    left, right = a["text"], b["text"]
    if not left.endswith(("-", "\u00ad", "‐", "‑", "–")) and not _DESIGNATION.search(left):
        return
    x = _CODE.search(left) or _DESIGNATION.search(left) or _MODEL.search(left)
    if ocr and not x:
        x = _OCR_CODE.search(left)
    if x and x[0].startswith("ГОСТ") and x[0][-1].isalpha():
        y = _STD_NUMBER.match(right)
    elif x and x[0] == "ТУ":
        y = _TU_NUMBER.match(right)
    else:
        y = re.match(r"^\d+(?:[-‐‑.]\d+)*(?!\w)", right)
    rule, typ = "designation_break", "Типографика"
    if x and y:
        before, after = x[0], y[0]
        if _DATE.fullmatch(before[:-1]) and _DATE.fullmatch(after):
            return
        fixed = re.sub(r"\s+", " ", before + " " + after) if before[-1].isalpha() else before.replace("\u00ad", "-") + after
        note = "Обозначение разорвано между строками. Наберите его неразрывно, сохранив знаки и все цифры."
    elif ((x := _WORD.search(left)) and (y := re.match(r"^[А-ЯЁ]+", right))
          and x[1] + y[0] in {"ГОСТ", "МЭК", "ТУ", "СТО", "ОСТ", "ТЭН", "ДН", "ГВС", "ХВС"}):
        before, after = x[0], y[0]
        fixed = x[1] + after
        note = "Аббревиатуру нельзя делить переносом."
    elif _ENDING.search(left) and re.match(r"^(?:[йяхемуюаоыи]|ми|му|ое|ые|го|ый|ий|ая|ть|ти)\b", right):
        x, y = _ENDING.search(left), re.match(r"^\w+", right)
        before, after = x[0], y[0]
        fixed = before + after
        note = "Нельзя отделять буквенное окончание от числа. Сохраните дефис."
    else:
        x, y = _WORD.search(left), _SUFFIX.match(right)
        if not x or not y or (x[1].isupper() != y[1].isupper() and len(x[1]) > 1):
            return
        if (x[1].lower(), y[1].lower()) in compounds:
            return
        if x[1] in {"ГОСТ", "ТУ", "МЭК", "ТЭН", "ОСТ", "СТО", "ГВС", "ХВС", "СНиП", "СНИП"}:
            return
        reason = _error(x[1], y[1])
        if not reason:
            return
        rule, typ = "line_break", "Орфография"
        before, after = x[0], y[0]
        fixed = x[1] + y[1]
        note = f"Неверный перенос. {reason} Поместите слово на одной строке или измените место переноса."
    bad = before + " " + after
    trailing = right[y.end():]
    tail = (" " if trailing[:1].isspace() else "") + " ".join(trailing.split()[:2])
    prefix = left[:x.start()].split()[-2:]
    src = " ".join(prefix + [bad + tail.rstrip()])
    fix = " ".join(prefix + [fixed + tail.rstrip()])
    # Для отчета нужна дословная цитата на одной странице. Вторая часть бывает
    # за границей страницы или отделена фрагментом соседней колонки в слое PDF.
    if following or norm(src) not in page["source_text"]:
        src = " ".join(prefix + [before])
        bad = before
        fix = " ".join(prefix + [fixed])
        where = f"на стр. {following['pdf_page']}" if following else "на следующей строке"
        note += f" Продолжение {where} — «{after}»."
    if ocr:
        note += " Сверьте распознанные символы с изображением оригинала."
    item = hit(rule, pg, src, bad, fixed, typ, note, group=(rule, pg, n))
    if ocr:
        item["manual"] = True
    item.update(_break_location(a, before, True))
    other = _break_location(b, after, False)
    if following:
        item["break_tail"] = {"page": following["pdf_page"], **other}
    else:
        for key, parts in other.items():
            item.setdefault(key, []).extend(parts)
    item["exact"] = (src, bad, fix, fixed)
    return item


def _marker(row, ocr):
    text = row["text"]
    if _SECTION.match(text):
        return None, None
    m = _MARK.match(text)
    kind = _kind(m)
    if ocr and kind not in ("number", "letter"):
        m = _INK_MARK.match(text) if row.get("bullet") else m or _OCR_MARK.match(text)
        if m:
            kind = "bullet"
    return kind, m


def _successive(kind, first, second):
    if kind == "number":
        return int(second[3]) == int(first[3]) + 1
    if kind == "letter":
        # В перечислениях после «е» обычно идет «ж», после «и» — «к».
        a, b = first[3].lower(), second[3].lower()
        return ord(b) == ord(a) + 1 or a + b in {"её", "ёж", "ик"}
    return True


def _page_edge(prev, current):
    """Стык нижней и верхней строк соседних страниц одной колонки."""
    p, rows, _ = prev
    q, following, _ = current
    if not (rows and following and p.get("page_height") and q.get("page_height")
            and q["pdf_page"] == p["pdf_page"] + 1):
        return False
    a, b = rows[-1], following[0]
    if "x" not in a or "x" not in b:
        return False
    h = max(a["height"], b["height"], 1)
    return (a["y"] > .70 * p["page_height"] and b["y"] < .30 * q["page_height"]
            and abs(a["height"] - b["height"]) < .3 * h and abs(a["x"] - b["x"]) <= 4 * h)


def _continues(prev, current, kind, start, at=0):
    """За границей страницы требуем совпадения маркера, отступа и размера текста."""
    p, rows, markers = prev
    q, following, next_markers = current
    if q["pdf_page"] != p["pdf_page"] + 1 or not following or next_markers[at][0] != kind:
        return False
    left, right = rows[start], following[at]
    if "x" in left and "x" in right:
        h = max(left["height"], right["height"], 1)
        if abs(left["x"] - right["x"]) > .75 * h or abs(left["height"] - right["height"]) > .25 * h:
            return False
    if kind in ("number", "letter"):
        return True  # последовательность номеров проверяется отдельно
    left_mark, right_mark = markers[start][1][0], next_markers[at][1][0]
    if left_mark.strip() != right_mark.strip():
        return False
    if at:
        return True  # граница страниц и отступ продолжения проверены в _continued_ending
    # Повтор одного и того же перечня на соседних листах не превращает
    # заключительный пункт первой копии в промежуточный.
    if len(rows) >= 2 and [norm(r["text"]) for r in rows] == [norm(r["text"]) for r in following]:
        return False
    if ("y" in rows[-1] and "y" in right and p.get("page_height") and q.get("page_height") and
            rows[-1]["y"] > .70 * p["page_height"] and right["y"] < .30 * q["page_height"]):
        return True
    # На коротких страницах без заголовков продолжение должно быть однородным с обеих сторон.
    return (left_mark == right_mark and len(rows) >= 2 and len(following) >= 2 and
            all(k == kind for k, _ in markers) and all(k == kind for k, _ in next_markers))


def _continued_ending(prev, current, start):
    """Пункт начат внизу предыдущей страницы, а знак стоит уже на следующей."""
    _, rows, markers = prev
    q, following, next_markers = current
    if (not _page_edge(prev, current) or next_markers[0][1] or
            rows[-1]["text"].endswith((".", ";", "?", "!", ":"))):
        return
    kind, first = markers[start]
    for i, (_, marker) in enumerate(next_markers[:26]):
        if _SECTION.match(following[i]["text"]) or (i and not _adjacent(following[i - 1], following[i])):
            return
        if marker:
            if _continues(prev, current, kind, start, i) and _successive(kind, first, marker):
                return _ending(q, [r["text"] for r in following[:i]], i - 1, following[i - 1], first, continued=True)
            return
        if following[i]["text"].endswith((";", ":")):
            return


def _new_paragraph(first, previous, row):
    """Короткая самостоятельная строка между завершенным пунктом и новым перечнем."""
    if not previous["text"].endswith((".", "!", "?")) or not row["text"][0].isupper():
        return False
    if "x" in first and row["x"] > first["x"] + .3 * first["height"]:
        return False  # отступ висячей строки
    if "block" in previous and previous["block"] == row.get("block") and not re.match(
            r"^(?:Проверка|Требования|Порядок|Условия|Осмотр|Монтаж|Подготовка)\b", row["text"]):
        return False
    # В инструкциях второе предложение часто начинается с «Установить», «Подключить» и т. п.
    return not re.match(r"^[А-ЯЁа-яё]+(?:ть|ти|чь)(?:ся|сь)?\b", row["text"], re.IGNORECASE)


def _lists(prev, current):
    p, rows, markers = prev
    start = None
    for n, ((kind, marker), row) in enumerate(zip(markers, rows)):
        if n and not _adjacent(rows[n - 1], row):
            start = None
        if marker:
            start = n
        elif start is not None and (n - start > 25 or rows[n - 1]["text"].endswith((";", ":"))
                                    or _SECTION.match(row["text"]) or _new_paragraph(rows[start], rows[n - 1], row)):
            start = None
        if start is None:
            continue
        kind, first = markers[start]
        if n + 1 < len(rows):
            next_kind, second = markers[n + 1]
            if next_kind != kind or not _adjacent(row, rows[n + 1]):
                continue
        elif current and _continues(prev, current, kind, start):
            _, second = current[2][0]
        else:
            if current:
                end = _continued_ending(prev, current, start)
                if end:
                    yield end
            continue
        if not _successive(kind, first, second):
            continue
        lines = [rows[start]["text"][first.end():]] + [r["text"] for r in rows[start + 1:n + 1]]
        end = _ending(p, lines, n, row, first)
        if end:
            yield end


def _compounds(idx, st):
    """Дефис, подтвержденный в тексте документа или в белом списке, сохраняется."""
    words = set()
    def add(s):
        for m in _HYPHENATED.finditer(s):
            words.add(tuple(re.split("[-‐‑]", m[0].lower())))
    add(st.get("whitelist") or "")
    for page in idx.pages.values():
        for _, _, ln in page["items"]:
            if any(ch in ln["text"] for ch in "-‐‑"):
                add(ln["text"])
    return words


def _layout_pages(idx):
    pages = idx.dump.get("lines", [])
    repeated = Counter((key, t.strip()) for p in pages for key in ("head", "foot") for t in set(p.get(key, [])))

    def margin(p, key):
        if p.get("ocr"):
            return []
        return [r for r in p.get(key + "_rows", []) if repeated[key, r["text"].strip()] < 2
                and not r["text"].strip().isdecimal() and not PAGE_LABEL.fullmatch(r["text"].strip())]

    prev = None
    for p in pages:
        ocr = p.get("ocr", False)
        body = [r for r in p["lines"] if not PAGE_LABEL.fullmatch(r["text"].strip())]
        rows = _columns(_rows(margin(p, "head") + body + margin(p, "foot"), ocr))
        source = norm(" ".join([ln["text"] for ln in p["lines"]] + p.get("head", []) + p.get("foot", [])))
        markers = [_marker(r, ocr) for r in rows]
        current = dict(p, source_text=source), rows, markers
        # «ГОСТ 12.1.030- / 81. Монтаж...» заканчивается годом, который похож на номер пункта.
        for i, row in enumerate(rows):
            if not re.match(r"\d{2}\.\s", row["text"]):
                continue
            if i and _adjacent(rows[i - 1], row):
                left = rows[i - 1]
            elif not i and prev and _page_edge(prev, current):
                left = prev[1][-1]
            else:
                continue
            if _CODE.search(left["text"]):
                markers[i] = None, None
        yield current
        prev = current


def check(idx, st, passes):
    punctuation = "text" in passes and st.get("list_punctuation", True)
    breaks = "layout" in passes and st.get("line_breaks", True)
    if not punctuation and not breaks:
        return []
    out = []
    compounds = _compounds(idx, st) if breaks else set()
    prev = None
    for current in _layout_pages(idx):
        if punctuation and prev:
            out.extend(_lists(prev, current))
        if breaks:
            p, rows, markers = current
            if prev and _page_edge(prev, current) and not markers[0][1]:
                split = _split(prev[0], prev[1][-1], rows[0], len(prev[1]) - 1, compounds, following=p)
                if split:
                    out.append(split)
            for n, (row, nxt) in enumerate(_pairs(rows)):
                if _adjacent(row, nxt) and (not markers[n + 1][1] or _MARK.fullmatch(nxt["text"])):
                    split = _split(p, row, nxt, n, compounds)
                    if split:
                        out.append(split)
        prev = current
    if punctuation and prev:
        out.extend(_lists(prev, None))
    return out
