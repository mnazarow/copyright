"""Сверка языковых версий документа (например, русский и английский каталоги).

Переводчик и верстальщик чаще всего ошибаются не в словах, а в данных: потерянная строка таблицы, «5,5» вместо «7,5»,
другой артикул. Сверка сравнивает то, что не зависит от языка:
  * значения с единицами измерения — «5,5 кВт» = «5.5 kW», «1 200 мм» = «1,200 mm»;
  * числа без единиц (с учетом десятичной запятой в русском и точки в английском);
  * обозначения изделий (SPL-1010, EVR32, DN50).
При одинаковом числе страниц сравнение идет постранично, иначе — по документу целиком.
"""
import re
from collections import Counter

from . import core
from .compare import page_texts
from .pipeline.common import PairCache
from .pipeline.numbers import NUM_EN, NUM_RU, SPACE, matched_number
from .pipeline.products import TOKEN
from .pipeline.products import norm as anorm

UNITS = [  # (класс, регулярное выражение единицы; русские и английские написания)
    ("кВт", r"кВт|kW"), ("Вт", r"Вт|W"), ("МВт", r"МВт|MW"), ("м3/ч", r"м[3³]\s?/\s?ч|m[3³]\s?/\s?h|cmh"),
    ("л/мин", r"л\s?/\s?мин|l\s?/\s?min|lpm"), ("л/с", r"л\s?/\s?с|l\s?/\s?s"), ("бар", r"бар|bar"),
    ("МПа", r"МПа|MPa"), ("кПа", r"кПа|kPa"), ("Па", r"Па|Pa"), ("мм", r"мм|mm"), ("см", r"см|cm"), ("м", r"м|m"),
    ("кг", r"кг|kg"), ("л", r"л|l|L"), ("°C", r"°\s?[CС]"), ("В", r"В|V"), ("А", r"А|A"),
    ("Гц", r"Гц|Hz"), ("об/мин", r"об\s?/\s?мин|rpm|(?:мин|min)(?:[-−]1|⁻¹)"), ("дБ", r"дБ\(?А?\)?|dB\(?A?\)?"),
    ("%", r"%"), ("ч", r"ч|h"), ("мин", r"мин|min"),
    ("м3/с", r"м[3³]\s?/\s?с|m[3³]\s?/\s?s"), ("м3/мин", r"м[3³]\s?/\s?мин|m[3³]\s?/\s?min"),
    ("м²", r"[мm][²2]"), ("м³", r"[мm][³3]"), ("мм²", r"(?:мм|mm)[²2]"),
    ("мм³", r"(?:мм|mm)[³3]"), ("см²", r"(?:см|cm)[²2]"), ("см³", r"(?:см|cm)[³3]"),
    ("мл", r"мл|m[lL]"), ("кВ", r"кВ|kV"), ("мВ", r"мВ|mV"), ("мА", r"мА|mA"),
    ("мкм", r"мкм|[µμu]m"), ("кГц", r"кГц|kHz"), ("МГц", r"МГц|MHz"), ("Н·м", r"Н[·⋅]м|N[·⋅]m"),
]
UNIT_RX = "|".join(f"(?P<u{i}>{rx})" for i, (_, rx) in enumerate(UNITS))


_CYR, _LAT = re.compile(r"[А-Яа-яЁё]"), re.compile(r"[A-Za-z]")
_CODE_SIGNS = str.maketrans("–−,", "--.")
_CODE_WRAP = re.compile(r"(?<![\w./–−-])([A-ZА-ЯЁ][A-ZА-ЯЁ0-9./–−-]{1,37}[–−-])[^\S\n]*\n[^\S\n]*(?=\d)")
# Сначала защищаем обозначения. В «SPL-1010 В комплекте» нет напряжения 1010 В.
_REFERENCE = re.compile(
    r"(?<![\w./–−-])(?:"
    r"(?:(?i:поз|pos|item|no)(?:\.\s*|\s+)|№\s*)(?P<position>\d+(?:\.\d+)*)(?![.,]\d)|"
    # В номерах стандартов сохраняем и ошибочные буквы OCR. Иначе «12.1.03О-81»
    # и «12.1.03I-81» превращаются в одинаковое «12.1» и отдельно стоящий год.
    r"(?P<prefix>DN|PN|(?:ГОСТ|GOST)(?:\s+[РR])?|DIN|ISO|IEC|(?:ТУ|TU)(?:\s+(?:РФ|RF))?)\s*"
    r"(?P<number>\d[а-яА-ЯёЁa-zA-Z0-9]*(?:(?:[./]|(?<=\d),(?=\d)|[–−-](?:\s+(?=\d))?)[а-яА-ЯёЁa-zA-Z0-9]+)*)|"
    r'G\s*(?P<thread>\d+(?:[^\S\n]+\d+/\d+|/\d+|(?=\s*[″"])))|'
    # В диапазоне «10 В–20 В» сочетание «В–20» не является артикулом.
    rf"(?<!°)(?<!°{SPACE})(?!(?<=\d{SPACE})(?:{UNIT_RX})[–−-]\d)"
    r"(?=[\w./–−-]{0,39}[A-ZА-ЯЁ])(?=[\w./–−-]{0,39}\d)"
    r"[A-Za-zА-Яа-яЁё](?:[\w./–−-]|(?<=\d),(?=\d)){0,38}[A-Za-zА-Яа-яЁё0-9]"
    r")(?![\w/–−-])"
)
_DIMENSION_X = re.compile(r"(?<=\d)[xXхХ](?=\d+(?:[.,]\d+)?(?:[xXхХ×]\d+(?:[.,]\d+)?){0,2}\s*(?:мм|см|м|mm|cm|m)\b)")


def lang_of(text):
    """Язык по первым 200 тыс. знаков; буквы считаются без списка всех совпадений (сотни МБ на каталоге)."""
    text = text[:200000]
    cyr = sum(1 for _ in _CYR.finditer(text))
    lat = sum(1 for _ in _LAT.finditer(text))
    return "ru" if cyr >= lat else "en"


def _canon(match, lang):
    v = matched_number(match, lang)
    if v is None:
        return None
    # matched_number определяет знак у диапазонов. Саму запись не округляем до float:
    # иначе сливаются мелкие значения и длинные цифровые артикулы.
    raw = re.sub(SPACE, "", match[1]).lstrip("+−-").replace(",", "" if lang == "en" else ".")
    whole, _, fraction = raw.partition(".")
    magnitude = ((whole.lstrip("0") or "0") + "." + fraction).rstrip("0").rstrip(".")
    return ("-" if v < 0 else "") + magnitude


def _blank(text, spans):
    """Заменяет участки текста пробелами за один проход (без квадратичного копирования строки)."""
    if not spans:
        return text
    out, pos = [], 0
    for a, b in sorted(spans):
        a = max(a, pos)
        if b <= a:
            continue
        out.append(text[pos:a])
        out.append(" " * (b - a))
        pos = b
    out.append(text[pos:])
    return "".join(out)


def extract(text, lang):
    """→ (значения с единицами, числа без единиц, обозначения) — счетчики."""
    text = _CODE_WRAP.sub(r"\1", text.replace("‑", "-").replace("‐", "-"))
    models, plain, refs = Counter(), Counter(), []
    for m in _REFERENCE.finditer(text):
        if m["position"]:
            # Номер подпункта нельзя уравнивать с десятичной дробью.
            # Сохраняем точки и при выводе в русской версии отчёта.
            position = m["position"]
            plain["№ " + position if "." in position else position] += 1
        elif m["prefix"]:
            prefix = m["prefix"].replace("ГОСТ", "GOST").replace("ТУ", "TU").replace("РФ", "RF").replace("Р", "R")
            models[anorm(prefix + m["number"].translate(_CODE_SIGNS))] += 1
        elif m["thread"]:
            models["G" + re.sub(r"\s+", " ", m["thread"])] += 1
        else:
            models[anorm(m[0].translate(_CODE_SIGNS))] += 1
        refs.append(m.span())
    text = _DIMENSION_X.sub("×", _blank(text, refs))
    num = NUM_RU if lang == "ru" else NUM_EN
    rx = re.compile(rf"(?<![\w.,])({num})\s?(?:{UNIT_RX})(?![\w])")
    with_units, spans = Counter(), []
    for m in rx.finditer(text):
        v = _canon(m, lang)
        unit = next((UNITS[i][0] for i in range(len(UNITS)) if m.group(f"u{i}")), "")
        if v is not None and unit:
            with_units[(v, unit)] += 1
            spans.append((m.start(), m.end()))
    rest = _blank(text, spans)
    mspans = []
    for m in TOKEN.finditer(rest):                       # обозначения; числа внутри них не считаются отдельно
        tok = m.group(0)
        mspans.append((m.start(), m.end()))
        if any(c.isupper() for c in tok) and re.search(r"[A-ZА-Я]", tok):
            models[anorm(tok)] += 1
    rest = _blank(rest, mspans)
    for m in re.finditer(rf"(?<![\w.,])({num})(?![\w]|[.,]\d)", rest):
        v = _canon(m, lang)
        if v is not None and v not in ("0", "1"):         # «1», «0» — слишком часто в тексте
            plain[v] += 1
    return with_units, plain, models


def _fmt(item, lang):
    if isinstance(item, tuple):
        v, u = item
        v = v.replace(".", ",") if lang == "ru" else v
        return f"{v} {u}" if u != "%" else f"{v}%"
    return item.replace(".", ",") if lang == "ru" and re.fullmatch(r"-?[\d.]+", item) else item


def diff(ca, cb):
    only_a, only_b = ca - cb, cb - ca
    return sorted(only_a.elements(), key=str), sorted(only_b.elements(), key=str)


_cache = PairCache()


def compare(a, b):
    ja, jb = core.get_job(a), core.get_job(b)
    if not (ja and jb and ja["status"] == jb["status"] == "done"):
        return None
    key = ("lang", a, b, PairCache.stamp(core.job_dir(a)), PairCache.stamp(core.job_dir(b)),
           ja.get("name"), jb.get("name"), core.edit_generation(ja), core.edit_generation(jb))
    return _cache.get(key, lambda: _compare(a, b, ja, jb))


def _compare(a, b, ja, jb):
    pa, pb = page_texts(a, headers=False), page_texts(b, headers=False)
    if not pa or not pb:
        return None
    la, lb = lang_of(" ".join(pa)), lang_of(" ".join(pb))
    by_page = len(pa) == len(pb)
    blocks = list(zip(range(1, len(pa) + 1), pa, pb)) if by_page else [(0, "\n".join(pa), "\n".join(pb))]
    rows, totals = [], Counter()
    for page, ta, tb in blocks:
        ea, eb = extract(ta, la), extract(tb, lb)
        for kind, i in (("units", 0), ("models", 2), ("numbers", 1)):
            oa, ob = diff(ea[i], eb[i])
            totals[kind + "_a"] += sum(ea[i].values())
            if oa or ob:
                # Ограничиваем ширину одной строки, сохраняя все позиции в отчёте и CSV.
                for start in range(0, max(len(oa), len(ob)), 40):
                    rows.append({"page": page, "kind": kind, "only_a": [_fmt(x, la) for x in oa[start:start + 40]],
                                 "only_b": [_fmt(x, lb) for x in ob[start:start + 40]]})
                totals[kind] += len(oa) + len(ob)
    labels = {"units": "значения с единицами", "models": "обозначения изделий", "numbers": "числа"}
    for r in rows:
        r["label"] = labels[r["kind"]]
    unread_a = [n for n, text in enumerate(pa, 1) if not text.strip()]
    unread_b = [n for n, text in enumerate(pb, 1) if not text.strip()]
    return {"a": {"id": a, "name": ja["name"], "pages": len(pa), "lang": la, "unread_pages": unread_a},
            "b": {"id": b, "name": jb["name"], "pages": len(pb), "lang": lb, "unread_pages": unread_b},
            "by_page": by_page, "rows": rows, "totals": dict(totals),
            "ok": not (rows or unread_a or unread_b), "same_lang": la == lb}


def rows_csv(res):
    yield ["Страница", "Что", f"Только в № {res['a']['id']}", f"Только в № {res['b']['id']}"]
    for doc in (res["a"], res["b"]):
        for page in doc["unread_pages"]:
            yield [page, f"№ {doc['id']}, страница не прочитана", "", ""]
    for r in res["rows"]:
        yield [r["page"] or "весь документ", r["label"], "; ".join(r["only_a"]), "; ".join(r["only_b"])]
