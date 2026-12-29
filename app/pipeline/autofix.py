"""Правила: превращают текст страниц и кандидатов extract.py в готовые замечания.

Каждое правило выдает «попадания» (hit): страница, строка, ошибочный фрагмент и исправление.
Функция build_findings() собирает из попаданий строки отчета: режет цитату 3–15 слов,
объединяет повторы в системные строки (п. 5.4) и следит, чтобы одно место не попало дважды.
"""
import re
from collections import defaultdict

from . import edits
from .common import (
    AUTHOR,
    CYR2LAT,
    LAT2CYR,
    kind,
    norm,
    page_list,
    plural,
    window,
    window_at,
    yo,
)
from .numbers import UNIT as _UNIT

NB = " "
_FACTOR = r"\d+(?:[.,]\d+)?"
_RANGE = re.compile(rf"(?<![\w./\-№])({_FACTOR})-({_FACTOR})(?={_UNIT}(?!\w)|(?![\w./\-]))")
_WITH_UNIT = re.compile(rf"\s*{_UNIT}(?!\w)")
_TIMES = r"\s*[хxХX×*]\s*"
_ARTICLE_LABEL = re.compile(r"\b(?:артикул|арт\.|код)\s*[:№]?\s*[«\"(]?$", re.IGNORECASE)
_ADDRESS_LABEL = re.compile(r"\b(?:д\.|дом|стр\.|строение|корп\.|корпус|вл\.|владение|оф\.|офис|кв\.|квартира)"
                            r"\s*№?\s*$", re.IGNORECASE)
_TOKEN_PREFIX = re.compile(r"(?:[\w./*#‑-]|(?<=\d),(?=\d))*$")
_NUMERIC_RULES = {"unit", "range", "digitword", "decimal", "degree", "thousands"}
_DIMENSIONS = re.compile(
    rf"(?<![\w.*#-])(?<!\d,){_FACTOR}(?:{_TIMES}{_FACTOR})+"
    rf"(?![.,]\d)(?=\s*(?P<unit>{_UNIT}|mm|cm|m)(?!\w)|[^\w*#-]|$)"
)
# Кавычка после величины (например G 1/2") не открывает цитату.
_QUOTED = r'(?<![\d½¼¾])"(?!\s)([^"\n]{1,40})"'
STD = re.compile(r"(?:\b(?:ГОСТ|ОСТ|СТО|СП|СНиП|ТУ|ФЗ|ISO|IEC|МЭК|EN|DIN|ТР)|№)"
                 r"(?:\s+[А-ЯЁA-Z]{1,8}){0,2}\s*[\w.]*$")


class Hit(dict):
    pass


def hit(rule, page, line, bad, good, type_, note, group=None, token=None, zone="body", clause=None,
        start=None, row=None):
    h = Hit(rule=rule, page=page, line=line, bad=bad, good=good, type=type_, note=note,
            group=group if group is not None else rule, token=token or bad, zone=zone, clause=clause)
    if start is not None:
        h["start"] = start
    if row and all(k in row for k in ("x", "y", "right", "height")):
        h["anchor"] = [row["x"], row["y"], row["right"], row["y"] + row["height"]]
    return h


def each_line(idx):
    for page, p in idx.pages.items():
        for zone, _, ln in p["items"]:
            yield page, zone, ln


# ------------------------------------------------------------------ типографика
def _in_code(text, pos):
    """Проверяем начало обозначения, даже если совпала лишь часть числа после точки."""
    before = text[max(0, pos - 96):pos]
    prefix = _TOKEN_PREFIX.search(before)
    if _ARTICLE_LABEL.search(before, 0, prefix.start()):
        return True
    # В AB-2.5мм, НС2.5мм цифры являются частью кода. У знака минус и
    # у второго множителя в 2x3.5мм буквенного префикса нет.
    token = prefix[0].lstrip("-‑")
    return bool(token and token[0].isalpha())


def _is_measurement(m, text):
    # В адресах «д. 35А» и «стр. 1В» буква является частью номера здания.
    return m[2] not in ("А", "В") or not _ADDRESS_LABEL.search(text, max(0, m.start() - 40), m.start())


def rule_regex(idx, rule, rx, repl, type_, note, cond=None, group_by_bad=False, need=None):
    """need — знаки, без которых правило не сработает: строки без них не проверяются (и регулярное выражение
    не перебирает длинные строки впустую)."""
    out = []
    rx = re.compile(rx)
    for page, zone, row in each_line(idx):
        text = row["text"]
        if need and not any(c in text for c in need):
            continue
        for m in rx.finditer(text):
            if rule in _NUMERIC_RULES and _in_code(text, m.start()):
                continue
            if cond and not cond(m, text):
                continue
            bad = m.group(0)
            good = m.expand(repl) if isinstance(repl, str) else repl(m)
            if good == bad:
                continue
            out.append(hit(rule, page, text, bad, good, type_, note, zone=zone, start=m.start(), row=row,
                           group=(rule, bad) if group_by_bad else rule))
    return out


def range_cond(m, text):
    if "." in m[0] and not _WITH_UNIT.match(text, m.end()):
        return False  # Без единицы это может быть номер версии или раздела.
    a, b = (float(x.replace(",", ".")) for x in m.groups())
    before = text[max(0, m.start() - 32):m.start()]
    return a < b and not STD.search(before) and not re.search(r"[A-Za-z]\s*$", before)


def _dimensions(idx, st):
    """Артикулы и сервисные коды не являются размерами. Единица относится ко всей цепочке."""
    out = []
    comma = st.get("decimal_separator", "comma") == "comma"
    for page, zone, row in each_line(idx):
        text = row["text"]
        if not any(c in text for c in "хxХX×*"):
            continue
        for m in _DIMENSIONS.finditer(text):
            # Без единицы измерения «30Х13» может быть маркой стали.
            if _in_code(text, m.start()) or (not m["unit"] and re.search("[ХX]", m[0])):
                continue
            good = m[0]
            notes = []
            if st.get("typo_times"):
                good = re.sub(_TIMES, " × ", good)
                if good != m[0]:
                    notes.append("Знак умножения × отбивается пробелами (п. 5.7, 5.8).")
            rule = "times" if notes else "decimal"
            if m["unit"]:
                decimal = good.replace(".", ",") if comma else good.replace(",", ".")
                if decimal != good:
                    notes.append("Десятичный разделитель во всех размерах должен соответствовать настройке документа.")
                    good = decimal
            if notes:
                out.append(hit(rule, page, text, m[0], good, "Типографика", " ".join(notes),
                               zone=zone, start=m.start(), row=row))
    return out


def typography(idx, st):
    H = []
    if st.get("typo_range_dash"):
        H += rule_regex(idx, "range", _RANGE, r"\1–\2",
                        "Типографика", "В диапазоне чисел ставится короткое тире без пробелов, а не дефис (п. 5.2).",
                        cond=range_cond, need="-")
    if st.get("typo_space_after_dot"):
        # (?<![а-яё]) — поиск только с начала слова: на длинной строке без пробелов прежнее выражение
        # перебирало каждую позицию (секунды на строку, весь процесс стоял)
        H += rule_regex(idx, "dot", r"(?<![а-яё])([а-яё]{3,})\.([А-ЯЁа-яё]{3,})", r"\1. \2", "Типографика",
                        "После точки пропущен пробел.", need=".")
    if st.get("typo_digit_word"):
        H += rule_regex(idx, "digitword", r"(?<!\w)(\d+[A-Z]?)([а-яё]{3,})", r"\1 \2", "Типографика",
                        "Пропущен пробел между обозначением (числом) и следующим словом.",
                        cond=lambda m, _: not (st.get("typo_unit") and re.fullmatch(_UNIT, m[2]) and m[1].isdigit()))
    if st.get("typo_double_space"):
        H += rule_regex(idx, "dspace", r"([^\s=])[  ]{2,}(?=[^\s=])", r"\1 ", "Типографика",
                        "Двойной пробел между словами.")
    if st.get("typo_degree"):
        H += rule_regex(idx, "degree", r"(\d)(\s*)°\s+([СC])(?=$|[.,;:!?)\]])",
                        lambda m: m[1] + (m[2] or NB) + "°" + m[3],
                        "Типографика", "Знак градуса в обозначении °С не отделяется от буквы.", need="°")
        H += rule_regex(idx, "degree", r"(\d)?(\s*)[\u02da\u00ba](?:\s*([CС])(?![\wА-яЁё]))?",
                        lambda m: ((m.group(1) + NB if m.group(1) else m.group(2)) + "\u00b0" + m.group(3)) if m.group(3)
                        else (m.group(1) or "") + m.group(2) + "\u00b0",
                        "Типографика", "Вместо знака градуса ° (U+00B0) стоит кольцо ˚ или индикатор º; "
                                       "между числом и «°С» нужен пробел (п. 5.3).", need="\u02da\u00ba")
    if st.get("typo_quotes"):
        if st.get("quote_style", "ru") == "ru":
            H += rule_regex(idx, "quotes", _QUOTED, r"«\1»", "Типографика",
                            "Прямые кавычки вместо «елочек»; внутренние кавычки — „лапки“.", need='"')
        else:                                          # английские кавычки (для англоязычных документов)
            H += rule_regex(idx, "quotes", _QUOTED + r"|«([^«»\n]{1,40})»",
                            lambda m: "\u201c" + (m.group(1) or m.group(2)) + "\u201d", "Типографика",
                            "В документе приняты английские кавычки “…” (настройка «Кавычки»).")
    if st.get("typo_inch"):
        H += rule_regex(idx, "inch", r"(\d|½|¼|¾)\s*(?:''|’’)", r"\1″", "Типографика",
                        "Знак дюйма — двойной штрих ″ (U+2033), а не два апострофа.", need="'’")
        # Только явно обозначенная трубная резьба. Число в конце настоящей цитаты
        # («Модель 2») само по себе не доказывает, что речь идет о дюймах.
        threads = rule_regex(idx, "inch", r'(?<![\w"])(G\s*(?:\d+\s+)?(?:\d+(?:/\d+)?|[½¼¾]))\s*"',
                             r"\1″", "Типографика", "В обозначении резьбы знак дюйма набирают двойным штрихом ″.",
                             cond=lambda m, t: not re.search(r'(?<![\d½¼¾])"(?!\s)[^"]*$',
                                                             t[max(0, m.start() - 42):m.start()]), need='"')
        # OCR обычно передаёт ″ и " одним и тем же символом, доказательства ошибки нет.
        H.extend(h for h in threads if not idx.pages[h["page"]].get("ocr"))
    if st.get("typo_equals"):
        H += rule_regex(idx, "equals", r"(?<![\wА-яЁё])[\wА-яЁё]+\s?=\s?[\wА-яЁё]+",
                        lambda m: re.sub(r"\s*=\s*", " = ", m.group(0)), "Типографика",
                        "Знак «=» отбивается пробелами с обеих сторон (п. 5.7).",
                        cond=lambda m, t: " = " not in m.group(0), need="=")
    if st.get("typo_unit"):
        # «20x30мм» — последняя величина начинается после буквы, обозначающей умножение.
        H += rule_regex(idx, "unit", rf"(?<!\d,)(?:(?<![\w.])|(?<=\d[xхXХ]))({_FACTOR})({_UNIT})(?!\w)",
                        r"\1" + NB + r"\2", "Типографика",
                        "Между числом и единицей измерения нужен неразрывный пробел (п. 5.3, ГОСТ 8.417).",
                        cond=_is_measurement)
    dimensions = _dimensions(idx, st)
    H += dimensions
    if st.get("typo_mwc"):
        H += rule_regex(idx, "mwc", r"м\.\s?вод\.?\s?ст\.?", "м вод. ст.", "Типографика",
                        "Единица записывается «м вод. ст.»: после «м» точка не ставится.",
                        cond=lambda m, t: m.group(0) != "м вод. ст.")
    # разряды
    th = st.get("thousands", "space5")
    if th == "space5":
        H += rule_regex(idx, "thousands", r"(?<![\d,])(?<!\d[  ])(\d)[  ](\d{3})(?![  ]?\d)(?!,\d)",
                        r"\1\2", "Единообразие",
                        "Четырехзначные числа пишутся слитно, пробелом разбиваются числа от пяти знаков "
                        "(1200, но 12 000).")
    units = rf"(?=\s?(?:{_UNIT}|м3|т|руб|₽|ч)(?!\w))"
    if th == "space4":                                 # «всегда пробел»: 1 200 мм (только числа с единицами — не годы и артикулы)
        H += rule_regex(idx, "thousands", r"(?<![\d,.\w-])(\d)(\d{3})(?![\d,.])" + units, r"\1" + NB + r"\2", "Единообразие",
                        "В документе принято разбивать на разряды и четырехзначные числа (1 200), неразрывным пробелом.")
    if th in ("space4", "space5"):                     # 12000 → 12 000 (числа с единицами)
        H += rule_regex(idx, "thousands", r"(?<![\d,.\w-])(\d{1,3})((?:\d{3}){1,3})(?![\d,.])" + units,
                        lambda m: m.group(1) + "".join(NB + m.group(2)[i:i + 3] for i in range(0, len(m.group(2)), 3)),
                        "Единообразие", "Числа от пяти знаков разбиваются на разряды неразрывным пробелом (12 000).",
                        cond=lambda m, t: len(m.group(1) + m.group(2)) >= 5)
    # десятичный разделитель
    ends = {(h["line"], h["start"] + len(h["bad"])) for h in dimensions}

    def standalone(m, text):
        return (text, m.end()) not in ends

    # В «1.5–3.5 кПа» единица после второй границы относится к обеим величинам.
    decimal_unit = rf"(?=(?:[-–]{_FACTOR})?\s?(?:{_UNIT}(?!\w)|[%°˚º]))"
    if st.get("decimal_separator", "comma") == "comma":
        H += rule_regex(idx, "decimal", r"(?<![\d.])(\d+)\.(\d{1,3})" + decimal_unit,
                        r"\1,\2", "Типографика", "В русском тексте десятичный разделитель — запятая.", cond=standalone)
    else:                                              # точка (англоязычные документы)
        en_unit = r"(?=\s?(?:mm|cm|m|kg|kW|W|bar|MPa|l)(?!\w))"
        H += rule_regex(idx, "decimal", rf"(?<![\d,])(\d+),(\d{{1,3}})(?:{decimal_unit}|{en_unit})",
                        r"\1.\2", "Типографика", "В документе принята точка как десятичный разделитель (настройка).",
                        cond=standalone)
    # стандарты
    if st.get("check_standards"):
        H += rule_regex(idx, "std", r"\b(СП|ГОСТ|СНиП)(-|)(\d)", r"\1 \3", "Типографика",
                        "Между обозначением документа и номером ставится пробел: «СП 30», «ГОСТ 8.417».",
                        cond=lambda m, t: True)
    return H


def percent(idx, st):
    pol = st.get("percent_space", "consistent")
    a = rule_regex(idx, "pct", r"(\d)%", r"\1 %", "Единообразие", "")
    b = rule_regex(idx, "pct", r"(\d)[ \u00a0\u202f]%", r"\1%", "Единообразие", "")
    if pol == "nospace":
        flag = b
    elif pol == "space":
        flag = a
    else:
        if not a or not b:
            return []
        flag = a if len(a) < len(b) else b
    note = "Знак % в документе записывается по-разному: слитно и через пробел; нужен один вариант (п. 5.3)."
    for h in flag:
        h["note"] = note
    return flag


# ------------------------------------------------------------------ висячие предлоги
def hanging(idx, dump, st):
    H, rej = [], []
    excl = set((st.get("hanging_exclude_abbr") or "").split())
    for d in dump.get("dangling_prepositions", []):
        page, tail = d["page"], d["tail"]
        last = tail.split()[-1]
        key2 = " ".join(tail.split()[-2:])
        if last in excl:
            rej.append({"text": key2, "reason": f"стр. {page}: «{last}» — сокращение, а не предлог или союз"})
            continue
        line = None
        for ln in idx.pages.get(page, {}).get("lines", []):
            if (ln["block"] == d["block"]
                    and norm(ln["text"].rstrip().strip('.,;:!?»"')).endswith(norm(tail))):
                line = ln
                break
        nxt = idx.next_line(page, line) if line else None
        if not line or not nxt or len(line["text"].split()) == 1:
            rej.append({"text": key2, "reason": f"стр. {page}: артефакт разбиения выключенной строки на спаны, "
                                                f"предлог стоит внутри строки"})
            continue
        words = line["text"].split()
        first = nxt["text"].split()[0] if nxt["text"].split() else ""
        # Выбираем те же четыре слова, сохраняя исходные пробелы внутри цитаты.
        lead = line["text"][list(re.finditer(r"\S+", line["text"]))[-4:][0].start():].rstrip()
        src = lead + " " + first
        fix = lead + NB + first
        H.append(hit("hanging", page, src, lead + " " + first, fix, "Типографика",
                     f"Висячий {'союз' if last.lower() in ('и', 'а', 'но', 'или', 'что', 'чтобы', 'как', 'также') else 'предлог'}: "
                     f"«{last}» стоит в конце строки и оторван от следующего слова «{first.strip('.,;:')}». "
                     "Нужен неразрывный пробел.",
                     group=("hanging", page, src), token=key2))
        H[-1]["exact"] = (src, words[-1] + " " + first, fix, words[-1] + NB + first)
    return H, rej


# ------------------------------------------------------------------ алфавиты
def convert_run(run, ctx):
    """Решает, в какой алфавит привести слово со смешением. None — не трогать."""
    c = [ch for ch in run if kind(ch) == "c"]
    l_ = [ch for ch in run if kind(ch) == "l"]
    to_cyr = all(ch in LAT2CYR for ch in l_)
    to_lat = all(ch in CYR2LAT for ch in c)
    if not to_cyr and not to_lat:
        return None
    if to_cyr and to_lat:
        if len(c) != len(l_):
            target = "c" if len(c) > len(l_) else "l"
        else:
            target = "l" if re.search(r"[\d\-*_/]", ctx) or run.isupper() else "c"
    else:
        target = "c" if to_cyr else "l"
    if target == "c":
        return "".join(LAT2CYR.get(ch, ch) for ch in run)
    return "".join(CYR2LAT.get(ch, ch) for ch in run)


def alphabets(idx, dump, st):
    H, rej = [], []
    wl = set((st.get("code_whitelist") or "").split())
    for tok, pages in dump.get("mixed_alphabet_tokens", {}).items():
        if tok in wl or any(len(w) > 1 and tok.startswith(w) for w in wl):
            rej.append({"text": tok, "reason": "разрешенный смешанный токен (настройка «Разрешенные смешанные токены»)"})
            continue
        new = tok
        changed = False
        for m in re.finditer(r"[^\W\d_]+", tok):
            run = m.group(0)
            if len({kind(ch) for ch in run} - {"."}) < 2:
                continue
            if re.fullmatch(r"[A-Z][а-яё]+", run):       # Gсет, Hдля — обозначение или слитное слово
                continue
            conv = convert_run(run, tok)
            if conv and conv != run:
                new = new.replace(run, conv, 1)
                changed = True
        if not changed:
            rej.append({"text": tok, "reason": "аббревиатура или обозначение с русской частью — смешение допустимо"})
            continue
        bad_chars = ", ".join(f"«{ch}» U+{ord(ch):04X}" for ch in tok if ch not in new)
        target = "латиницей" if any(kind(ch) == "l" for ch in new if ch not in tok) else "кириллицей"
        for page in sorted(set(pages)):
            zone, ln = idx.locate(page, tok)
            if not ln:
                continue
            H.append(hit("mixed", page, ln["text"], tok, new, "Орфография",
                         f"Смешение алфавитов: в «{tok}» символы {bad_chars} другого алфавита; слово должно быть "
                         f"набрано {target} (п. 5.11).", group=("mixed", tok), zone=zone))
    for d in dump.get("latin_single_letters", []):
        t = d["text"]
        good = re.sub(r"^[aceopxy]", lambda m: LAT2CYR[m.group(0)], t)
        good = re.sub(r"P$", "Р", good)
        zone, ln = idx.locate(d["page"], t)
        if ln and good != t:
            H.append(hit("latin", d["page"], ln["text"], t, good, "Орфография",
                         "Одиночная латинская буква в русском тексте: предлог или буква обозначения набраны латиницей.",
                         group=("latin", t), zone=zone))
    return H, rej


# ------------------------------------------------------------------ стиль компании
def parse_pairs(text):
    out = []
    for line in (text or "").splitlines():
        if ":" in line:
            right, wrong = line.split(":", 1)
            for w in wrong.split(","):
                if right.strip() and w.strip():
                    out.append((right.strip(), w.strip()))
    return out


def keep_case(src, good):
    if src[:1].isupper():
        return good[:1].upper() + good[1:]
    return good


def house(idx, st):
    H = []
    for right, wrong in parse_pairs(st.get("glossary")):
        rx = re.compile(r"(?<![\wА-яЁё-])" + re.escape(wrong) + r"(?![\wА-яЁё])", re.IGNORECASE)
        for page, zone, row in each_line(idx):
            text = row["text"]
            for m in rx.finditer(text):
                H.append(hit("glossary", page, text, m.group(0), keep_case(m.group(0), right), "Единообразие",
                             f"По глоссарию компании пишется «{right}», вариант «{wrong}» не используется.",
                             group=("glossary", wrong.lower()), zone=zone, start=m.start(), row=row))
    for line in (st.get("forbidden_words") or "").splitlines():
        if not line.strip():
            continue
        word, _, repl = line.partition(":")
        word, repl = word.strip(), repl.strip()
        if not word:
            continue
        rx = re.compile(r"(?<![\wА-яЁё])" + re.escape(word) + r"(?![\wА-яЁё])", re.IGNORECASE)
        for page, zone, row in each_line(idx):
            text = row["text"]
            for m in rx.finditer(text):
                if repl:
                    H.append(hit("forbidden", page, text, m.group(0), keep_case(m.group(0), repl), "Стилистика",
                                 f"«{word}» — запрещенное в документах компании слово; принято «{repl}».",
                                 group=("forbidden", word.lower()), zone=zone, start=m.start(), row=row))
                else:
                    H.append(hit("forbidden", page, text, m.group(0), None, AUTHOR,
                                 f"«{word}» — запрещенное в документах компании слово.",
                                 group=("forbidden", word.lower()), zone=zone, start=m.start(), row=row))
    for brand in (st.get("brand_case") or "").split():
        rx = re.compile(r"(?<![\wА-яЁё])" + re.escape(brand) + r"(?![\wА-яЁё])", re.IGNORECASE)
        for page, zone, row in each_line(idx):
            text = row["text"]
            if text.upper() == text and len(text) > 12:       # заголовок прописными — не отмечаем
                continue
            if row.get("ocr_logo_row") and rx.fullmatch(text.strip()):
                continue
            for m in rx.finditer(text):
                if m.group(0) != brand:
                    H.append(hit("brand", page, text, m.group(0), brand, "Единообразие",
                                 f"Название пишется «{brand}» (эталон написания брендов и серий).",
                                 group=("brand", m.group(0)), zone=zone, start=m.start(), row=row))
    return H


def nearest_address(lines, i):
    """Ближайший адрес выше строки с телефоном; поиск останавливается на другом контакте."""
    for j in range(i, max(-1, i - 5), -1):
        if j != i and (PHONE.search(lines[j]) or "@" in lines[j]):
            return None
        if ADDR.search(lines[j]):
            return lines[j]
    return None


PHONE = re.compile(r"\+7[\s ]*\(?\d{3}\)?[\s ]*\d{3}[\s -]?\d{2}[\s -]?\d{2}")
ADDR = re.compile(r"(ул\.|пр-т|пр-кт|проспект|пер\.|ш\.|наб\.|мкр|вл\.|д\.\s*\d)")


def phones(idx, st):
    if not st.get("check_phone_format"):
        return []
    found = []
    for page, zone, row in each_line(idx):
        text = row["text"]
        for m in PHONE.finditer(text):
            found.append((page, zone, row, m.group(0), m.start()))
    br = [f for f in found if "(" in f[3]]
    nb = [f for f in found if "(" not in f[3]]
    if not br or not nb:
        return []
    minority = br if len(br) < len(nb) else nb
    H = []
    for page, zone, row, ph, start in minority:
        digits = re.sub(r"\D", "", ph)
        good = (f"+7 {digits[1:4]} {digits[4:7]} {digits[7:9]} {digits[9:11]}" if minority is br
                else f"+7 ({digits[1:4]}) {digits[4:7]} {digits[7:9]} {digits[9:11]}")
        H.append(hit("phone", page, row["text"], ph, good, "Единообразие",
                     "Телефоны в документе записаны по-разному: с кодом в скобках и без; нужен один формат.",
                     group=("phone", ph), zone=zone, start=start, row=row))
    return H


def requisites(idx, st):
    """Эталонные реквизиты: телефон или e-mail рядом с другим адресом."""
    ref = []
    for line in (st.get("requisites") or "").splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        parts = [p.strip() for p in rest.split("|")]
        if len(parts) >= 2:
            ref.append((name.strip(), parts[0], [p for p in parts[1:] if p]))
    H = []
    for name, addr, keys in ref:
        for page, p in idx.pages.items():
            lines = [ln["text"] for ln in p["lines"]]
            for i, t in enumerate(lines):
                contact = next((k for k in keys if norm(k) and norm(k) in norm(t)), None)
                if not contact or "доб." in t:
                    continue                      # добавочный номер — другое подразделение (склад)
                near = nearest_address(lines, i)
                if near and norm(addr) not in norm(near) and norm(near) not in norm(addr):
                    H.append(hit("requisites", page, near, near, None, AUTHOR,
                                 f"Эталонные реквизиты ({name}): рядом с «{contact}» должен стоять адрес «{addr}», "
                                 f"в документе — «{near.strip()}» (п. 5.12).", group=("req", page, near)))
    return H


# ------------------------------------------------------------------ данные
def data_checks(idx, dump, st):
    H = []
    if st.get("check_tables"):
        for r in dump.get("table_issues", []):
            if r["kind"].startswith("параметр"):
                q = r["text"]
                note = (f"Параметр «{q}» приведен в таблице дважды с разными значениями; одна из строк, "
                        "вероятно, должна называться иначе или значения перепутаны.")
            else:
                m = re.search(r"ряд (\d+):.*→ ряд (\d+)", r["text"])
                q = f"{m.group(2)} ряд" if m else r["text"]
                note = (f"Диапазоны соседних рядов не стыкуются: {r['text']}. Конец одного ряда должен "
                        "совпадать с началом следующего; ряды повторяются или между ними пропуск.")
            if idx.has(r["page"], q):
                H.append(hit("table", r["page"], q, q, None, AUTHOR, note, group=("table", r["page"], q),
                             clause="таблица"))
    if st.get("check_toc"):
        for r in dump.get("toc_issues", []):
            q = r["text"]
            if idx.has(r["page"], q):
                where = page_list(r.get("found") or [])
                note = (f"В содержании «{q}» указано на стр. {r['printed']}, " +
                        (f"а заголовок стоит на стр. {where}." if where else "такой страницы в файле нет."))
                H.append(hit("toc", r["page"], q, q, None, AUTHOR, note, group=("toc", q), clause="содержание"))
    if st.get("check_refs"):
        for r in dump.get("page_refs", []):
            if not r.get("exists"):
                H.append(hit("ref", r["page"], r["text"], r["text"], None, "Логика",
                             f"Ссылка «{r['text']}» ведет на страницу, которой нет в документе "
                             f"(всего {idx.count()} стр.).", group=("ref", r["page"], r["text"])))
    return H


# ------------------------------------------------------------------ рисунки и таблицы
CAPTION = re.compile(r"^\s*(Рис(?:\.|унок)|Табл(?:\.|ица))\s*(\d{1,3}(?:\.\d{1,3})?)(?=$|[\s.:—–-])")
FIGREF = re.compile(r"(?<![\w])(рис(?:\.|ун(?:ок|ке|ка|ку|ком))|табл(?:\.|иц(?:а|е|у|ы|ей)))\s*(\d{1,3}(?:\.\d{1,3})?)(?![\d]|\.\d)",
                    re.IGNORECASE)
FIG_KIND = {"р": ("fig", "рисунок", "рисунка"), "т": ("tab", "таблица", "таблицы")}


def _num_key(n):
    a, _, b = n.partition(".")
    return (int(a), int(b)) if b else (0, int(a))


def figures(idx, st):
    """Нумерация рисунков и таблиц: повторы, пропуски, нарушенный порядок, ссылки на несуществующие номера."""
    if not st.get("check_figures", True):
        return []
    caps = {"fig": [], "tab": []}
    refs = []
    for page in sorted(idx.pages):
        for zone, _, ln in idx.pages[page]["items"]:
            if zone != "body":
                continue
            text = ln["text"]
            m = CAPTION.match(text)
            cap_end = -1
            if m and not re.search(r"(?i)продолж|окончан", text):
                k = FIG_KIND[m.group(1)[0].lower()][0]
                caps[k].append({"num": m.group(2), "page": page, "line": text, "label": m.group(0).strip()})
                cap_end = m.end()
            for r in FIGREF.finditer(text):
                if r.start() < cap_end or (r.start() == 0 and m):
                    continue
                refs.append({"kind": FIG_KIND[r.group(1)[0].lower()][0], "num": r.group(2), "page": page, "line": text,
                             "label": r.group(0)})
    H = []
    for k, items in caps.items():
        if not items:
            continue
        name, gen = {"fig": ("рисунок", "рисунка"), "tab": ("таблица", "таблицы")}[k]
        seen = {}
        for c in items:                               # повторы номера
            if c["num"] in seen:
                p0 = seen[c["num"]]["page"]
                H.append(hit("figures", c["page"], c["line"], c["label"], None, AUTHOR,
                             f"Номер {gen} {c['num']} уже использован на стр. {p0}: у каждого {gen} должен быть свой номер.",
                             group=("figures", k, "dup", c["num"], c["page"]), clause="нумерация"))
            else:
                seen[c["num"]] = c
        groups = defaultdict(list)                    # пропуски и порядок — внутри раздела (2.1, 2.2 …)
        for c in seen.values():
            groups[c["num"].partition(".")[0] if "." in c["num"] else ""].append(c)
        for g, lst in groups.items():
            present = {_num_key(c["num"])[1] for c in lst}
            prev = None
            for c in lst:                             # в порядке появления в документе
                key = _num_key(c["num"])
                if prev is not None and key < _num_key(prev["num"]):
                    H.append(hit("figures", c["page"], c["line"], c["label"], None, AUTHOR,
                                 f"Нарушен порядок нумерации: {name} {c['num']} стоит после {gen} {prev['num']} "
                                 f"(стр. {prev['page']}).", group=("figures", k, "ord", c["num"]), clause="нумерация"))
                elif prev is not None and key[1] - _num_key(prev["num"])[1] > 1 and key[0] == _num_key(prev["num"])[0] \
                        and [x for x in range(_num_key(prev["num"])[1] + 1, key[1]) if x not in present]:
                    miss = [x for x in range(_num_key(prev["num"])[1] + 1, key[1]) if x not in present]
                    nums = ", ".join((f"{g}." if g else "") + str(x) for x in miss[:5])
                    H.append(hit("figures", c["page"], c["line"], c["label"], None, AUTHOR,
                                 f"После {gen} {prev['num']} (стр. {prev['page']}) идет {name} {c['num']} — "
                                 f"пропущен номер {nums}.", group=("figures", k, "gap", c["num"]), clause="нумерация"))
                prev = c
        have = set(seen)
        nums = sorted(have, key=_num_key)
        for r in refs:                                # ссылки на несуществующие номера
            if r["kind"] != k or r["num"] in have:
                continue
            H.append(hit("figures", r["page"], r["line"], r["label"], None, AUTHOR,
                         f"Ссылка «{r['label']}», а {gen} с таким номером в документе нет "
                         f"(есть: {', '.join(nums[:8])}{' …' if len(nums) > 8 else ''}).",
                         group=("figures", k, "ref", r["num"], r["page"]), clause="ссылка"))
    return H


# ------------------------------------------------------------------ сборка замечаний
_BREAK_LOCATION = ("break_boxes", "break_parts", "break_tail")


def to_finding(h):
    """Попадание → строка отчета (цитата дословно из строки, исправление — та же цитата)."""
    result = {"page": h["page"], "clause": h.get("clause") or ("колонтитул" if h["zone"] != "body" else "текст"),
                  "type": h["type"], "note": yo(h["note"]), "rule": h["rule"]}
    for key in ("anchor", "manual", "marker", *_BREAK_LOCATION):
        if h.get(key):
            result[key] = h[key]
    if h.get("exact"):
        src, bad, fix, good = (yo(x) for x in h["exact"])
        result.update(src=src, bad=bad, fix=fix, good=good, source_quote=h["exact"][0])
        if h["rule"] in ("list_end", "hanging") and src.endswith(bad):
            # В отчете видны последние слова пункта. В самом макете меняется только знак.
            if h["rule"] == "list_end":
                ops = [{"start": len(src) - 1, "old": src[-1], "new": fix[-1]}]
            else:
                ops = [{"start": len(src) - len(bad), "old": bad, "new": good}]
            if edits.apply(src, ops) == fix:
                result["edits"] = ops
                if h["rule"] != "list_end":
                    result["bad"], result["good"] = edits.markers(src, fix, ops)
        return result
    line = yo(h["line"])
    bad = yo(h["bad"])
    if "start" in h:
        src, offset = window_at(line, bad, h["start"])
        if offset < 0:
            return None
    else:
        src = window(line, bad)
        if bad not in src:
            src = bad
        offset = src.find(bad)
    # В отчете по правилу № 25 «ё» заменяется на «е». Для Word и макета нужен оригинал.
    start = h.get("start", line.find(bad)) - offset
    quote = h["line"][start:start + len(src)]
    if start >= 0 and yo(quote) == src:
        result["source_quote"] = quote
    if h["good"] is None or h["type"] == AUTHOR:
        result.update(type=AUTHOR, src=src, bad=bad, fix="—", good="—")
        return result
    good = yo(h["good"])
    fix = src[:offset] + good + src[offset + len(bad):]
    if fix == src:
        return None
    if "start" in h:
        ops = [{"start": offset, "old": bad, "new": good}]
        result["edits"] = ops
        bad, good = edits.markers(src, fix, ops)
    elif line.find(bad) < 0 or line.find(bad) != line.rfind(bad):
        # Без позиции нельзя подтвердить, что выбрана нужная часть строки.
        result["edits"] = []
    # маркеры не должны состоять только из тире (build.py считает их пустыми)
    if bad.strip() in {"-", "–", "—"} or good.strip() in {"-", "–", "—"}:
        bad, good = src, fix
    result.update(src=src, bad=bad, fix=fix, good=good)
    return result


def build_findings(hits, threshold):
    groups = defaultdict(list)
    for h in hits:
        groups[h["group"]].append(h)
    # правило с одной группой на весь документ (типографика) группируется по правилу
    findings, rejected = [], []
    hidden = defaultdict(list)
    visible = []

    def location(h):
        return h["page"], h["line"], tuple(h.get("anchor") or ())

    for hs in groups.values():
        pages = sorted({h["page"] for h in hs})
        if len(hs) >= threshold and hs[0]["rule"] not in ("hanging", "table", "toc", "ref", "requisites"):
            f = to_finding(hs[0])
            if not f:
                continue
            examples = sorted({yo(h["bad"]) for h in hs})[:4]
            f["clause"] = f"системно: стр. {page_list(pages)} ({len(hs)} {plural(len(hs), 'раз', 'раза', 'раз')})"
            f["note"] = (f["note"] + f" Системно: {len(hs)} {plural(len(hs), 'место', 'места', 'мест')}" +
                         (f", например {', '.join('«' + e + '»' for e in examples)}." if len(examples) > 1 else "."))
            f["systemic"] = len(hs)
            findings.append(f)
            visible.append((hs[0], f))
            for h in hs[1:]:
                if "start" in h:
                    hidden[location(h)].append(h)
                rejected.append({"text": h["token"], "reason": f"учтено системной строкой, стр. {f['page']}"})
        else:
            for h in hs:
                f = to_finding(h)
                if f:
                    findings.append(f)
                    visible.append((h, f))
    # Системная строка заменяет повторы в отчете. Если то же место видно
    # по другому правилу, его правка должна включать и скрытые повторы.
    for h, f in visible:
        related = hidden.get(location(h))
        if not related or "start" not in h or not f.get("edits"):
            continue
        offset = h["start"] - f["edits"][0]["start"]
        for other in related:
            # Чужое системное правило добавляем только к той же величине.
            # Иначе, например, правка единицы начнет менять стоящий рядом бренд.
            if other["group"] != h["group"] and (other["start"] >= h["start"] + len(h["bad"])
                                                 or h["start"] >= other["start"] + len(other["bad"])):
                continue
            pos = other["start"] - offset
            if 0 <= pos and pos + len(other["bad"]) <= len(f["src"]):
                extra = to_finding(dict(other, line=f.get("source_quote", f["src"]), start=pos))
                if extra:
                    merge_same_place(f, extra)
    return findings, rejected


def merge_same_place(g, f):
    """Два разных дефекта в одной цитате → одна строка с двумя исправлениями (п. 0.7)."""
    if g["type"] == AUTHOR or f["type"] == AUTHOR or f["fix"] == "—":
        if f["note"] not in g["note"]:
            g["note"] += " " + f["note"]
        return True
    ops = edits.combine(g, f)
    if ops:
        fix = edits.apply(g["src"], ops)
        g["bad"], g["good"] = edits.markers(g["src"], fix, ops)
    elif (f["bad"] and f["bad"] != f["good"] and f["bad"] in g["fix"]
          and g["fix"].find(f["bad"]) == g["fix"].rfind(f["bad"]) and g["src"] == f["src"]
          and g["src"].find(f["bad"]) == g["src"].rfind(f["bad"])):
        # Для ручных замечаний сохраняем совместимую рекомендацию без автозамены.
        fix = g["fix"].replace(f["bad"], f["good"], 1)
        g["bad"], g["good"] = g["src"], fix
    else:
        return False
    g.update(fix=fix, edits=ops)
    if f["note"] not in g["note"]:
        g["note"] += " " + f["note"]
    return True


def dedupe(findings):
    """Одна строка на одно место: по тексту цитаты и по адресу (п. 0.7, 0.14)."""
    seen, out = {}, []
    for f in findings:
        k = norm(f["src"]).lower()
        if k in seen and f.get("manual"):
            # Одинаковая строка может встретиться и в текстовом слое, и на скане.
            seen[k].update(manual=True, edits=[])
        if k in seen and seen[k]["page"] == f["page"]:
            g = seen[k]
            if (g.get("rule") == f.get("rule") == "list_end" and f.get("anchor") and g.get("anchor")
                    and g["anchor"] != f["anchor"] and f["anchor"] not in g.get("anchors", [])):
                g.setdefault("anchors", [g["anchor"]]).append(f["anchor"])
            if (g.get("rule") != f.get("rule") or g["fix"] != f["fix"]) and merge_same_place(g, f):
                continue
        if k in seen:
            g = seen[k]
            repeated_break = (f.get("rule") in ("line_break", "designation_break")
                              and any(f.get(key) != g.get(key) for key in _BREAK_LOCATION))
            if (g.get("rule") == f.get("rule") and (f["page"] != g["page"] or repeated_break)
                    and f.get("rule") in ("list_end", "line_break", "designation_break")):
                occurrences = g.setdefault("occurrences", [])
                for anchor in f.get("anchors") or [f.get("anchor")]:
                    occurrence = {"page": f["page"], "anchor": anchor, "bad": f["bad"], "src": f["src"], "fix": f["fix"]}
                    for key in _BREAK_LOCATION:
                        if f.get(key):
                            occurrence[key] = f[key]
                    if occurrence not in occurrences:
                        occurrences.append(occurrence)
            if f["page"] != g["page"] and "также стр." not in g["clause"] and "системно" not in g["clause"]:
                g["clause"] += f" (также стр. {f['page']})"
            elif ("также стр." in g["clause"] and f["page"] != g["page"]
                  and str(f["page"]) not in re.findall(r"\d+", g["clause"].split("также стр.")[-1])):
                g["clause"] = g["clause"].rstrip(")") + f", {f['page']})"
            if f["note"] not in g["note"] and f.get("rule") != g.get("rule"):
                g["note"] += " " + f["note"]
            continue
        if f.get("type") != AUTHOR:
            f["edits"] = edits.plan(f)
        seen[k] = f
        out.append(f)
    return out
