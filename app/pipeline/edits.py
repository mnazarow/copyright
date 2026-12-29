"""Замены в исходной цитате. Маркеры подсветки bad/good могут быть короче самой замены."""
from difflib import SequenceMatcher

from .common import AUTHOR, yo


def apply(src, edits):
    """Позиции отсчитываются от начала исходной цитаты, до каких-либо замен."""
    result, cursor = [], 0
    for op in edits:
        if not isinstance(op, dict):
            return None
        i, old, new = op.get("start"), op.get("old"), op.get("new")
        if (not isinstance(i, int) or isinstance(i, bool) or i < cursor or not isinstance(old, str) or not old
                or not isinstance(new, str) or not new or not src.startswith(old, i)):
            return None
        result.extend((src[cursor:i], new))
        cursor = i + len(old)
    return "".join(result) + src[cursor:]


def plan(f):
    """Только однозначные операции, воспроизводящие результат отчета. Иначе — примечание."""
    # Физический перенос PDF может отсутствовать в Word. Сам дефис иногда является частью слова.
    if f.get("ocr") or f.get("manual") or f.get("rule") in ("line_break", "designation_break"):
        return []
    if f.get("type") == AUTHOR or f.get("fix") in (None, "", "—"):
        return []
    src = f.get("src") or f.get("bad") or ""
    target = f["fix"]
    ops = f.get("edits")
    if ops is None:
        # Старые отчеты и вручную измененные строки могут содержать только маркеры.
        bads = (f.get("bad") or "").split(" … ")
        goods = (f.get("good") or "").split(" … ")
        if len(bads) != len(goods):
            return []
        ops = []
        for old, new in zip(bads, goods):
            pos = src.find(old)
            if (not old.strip() or not new.strip() or new == "—" or pos < 0
                    or src.find(old, pos + 1) >= 0):
                return []
            ops.append({"start": pos, "old": old, "new": new})
        ops.sort(key=lambda op: op["start"])
        # Совместимость со старыми вызовами библиотечного API: fix содержал одно слово.
        if not f.get("rule") and len(ops) == 1 and target == goods[0]:
            target = src.replace(bads[0], goods[0], 1)
    return ops if isinstance(ops, list) and target != src and apply(src, ops) == target else []


def for_export(f):
    """Дословная цитата до нормализации отчета и правки в ее координатах."""
    src = f.get("src") or f.get("bad") or ""
    quote = f.get("source_quote", src)
    if yo(quote) != yo(src):
        return src, []
    if f.get("rule") == "list_end" and not f.get("source_quote"):
        # У старого задания нет исходного написания и контекста маркера.
        return src, []
    ops = []
    for op in plan(f):
        i, old, new = op["start"], op["old"], op["new"]
        original = quote[i:i + len(old)]
        if original != old:
            # Например, «в ёмкости»: исправляется пробел, а не буква в слове.
            restored = list(new)
            for a, b, n in SequenceMatcher(None, old, new).get_matching_blocks():
                restored[b:b + n] = original[a:a + n]
            new = "".join(restored)
        if (f.get("rule") == "list_end" and i + len(old) == len(src)
                and original[:-1] == new[:-1] and new.endswith(";")):
            # В том числе после ручного редактирования с двумя словами в маркере.
            i, original, new = len(src) - 1, original[-1], ";"
        ops.append({"start": i, "old": original, "new": new})
    return quote, ops


def scan_layout_hint(f):
    """Для верстки скана достаточно указания на знак или разрыв. OCR может исказить сам номер."""
    return (f.get("ocr") and not f.get("edited")
            and f.get("rule") in ("list_end", "designation_break", "line_break"))


def list_sign(f, quote, ops):
    """Сверка с учетом верстки безопасна только для замены самого последнего знака."""
    return (f.get("rule") == "list_end" and quote.endswith(".") and
            ops == [{"start": len(quote) - 1, "old": ".", "new": ";"}])


def explanation(f):
    """Текст примечания Word и заметки InDesign с пунктуацией самой цитаты."""
    text = f"{(f.get('type') or '').rstrip('.')}. "
    if not scan_layout_hint(f) and f.get("type") != AUTHOR and f.get("fix") not in (None, "", "—"):
        fix = f["fix"].rstrip()
        if f.get("source_quote") and f["source_quote"] != f.get("src"):
            quote, ops = for_export(f)
            if ops:
                fix = apply(quote, ops).rstrip()
        text += "Как правильно: " + fix + (" " if fix.endswith(tuple(".!?;:,…")) else ". ")
    return (text + (f.get("note") or "")).strip()


def _overlap(src, a, b):
    """Совмещаем правила в пределах их общего участка, не ищем замену во всей цитате."""
    start = a["start"]
    end = max(op["start"] + len(op["old"]) for op in (a, b))
    original = src[start:end]
    # Например, в «12000кг» после вставки пробела перед «кг» еще видна исходная строка «12000».
    for first, second in ((a, b), (b, a)):
        i = first["start"] - start
        intermediate = original[:i] + first["new"] + original[i + len(first["old"]):]
        old = second["old"]
        j = intermediate.find(old)
        if (j >= 0 and intermediate.find(old, j + 1) < 0
                and original.find(old) == original.rfind(old)):
            return {"start": start, "old": original, "new": intermediate[:j] + second["new"] + intermediate[j + len(old):]}
    return None


def combine(left, right):
    """Собираем непересекающиеся операции в координатах исходной цитаты."""
    src = left["src"]
    a, b = plan(left), plan(right)
    if not a or not b or src != right["src"]:
        return []
    ops = []
    for op in sorted(a + b, key=lambda op: op["start"]):
        if not ops or op["start"] >= ops[-1]["start"] + len(ops[-1]["old"]):
            ops.append(op)
        elif op != ops[-1]:
            merged = _overlap(src, ops[-1], op)
            if not merged:
                return []
            ops[-1] = merged
    return ops


def markers(src, fix, ops):
    """В таблице отчета маркеры ищутся по порядку. Уточняем контекст при совпадении с более ранним текстом."""
    bad, good = [], []
    cursor = shift = 0
    for op in ops:
        i, old, new = op["start"], op["old"], op["new"]
        if src.find(old, cursor) != i or fix.find(new, cursor + shift) != i + shift:
            # Например, «ГОСТ 10-20 … диаметром 10-20 мм» — выделяем «диаметром 10-20».
            j = max(cursor, src.rfind(" ", cursor, i - 1) + 1)
            prefix = src[j:i]
            if (not prefix or prefix[0].isspace() or src.find(prefix + old, cursor) != j
                    or fix.find(prefix + new, cursor + shift) != j + shift):
                return src, fix
            old, new = prefix + old, prefix + new
        bad.append(old)
        good.append(new)
        cursor = i + len(op["old"])
        shift += len(new) - len(old)
    return " … ".join(bad), " … ".join(good)
