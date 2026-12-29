"""Отчет прямо в исходном документе Word: примечания и исправления в режиме рецензирования.

Для документа, загруженного в формате DOCX, создается копия, в которой:
  * каждое замечание — примечание Word (тип, как правильно, пояснение) на ошибочном фрагменте;
  * ошибки с готовым исправлением — правка в режиме рецензирования (удаление «как было» + вставка «как правильно»),
    автор принимает ее кнопкой «Принять» на вкладке «Рецензирование».
«Требует проверки автором» — только примечание, без правки.
"""
import copy
import datetime as dt
import re
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import count

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from . import edits

W_T = qn("w:t")
W_R = qn("w:r")
FIELD = qn("w:fldSimple")
FIELD_CHAR = qn("w:fldChar")
FIELD_TYPE = qn("w:fldCharType")


def _paragraphs(doc):
    yield from doc.paragraphs
    for t in doc.tables:
        yield from _table_pars(t)


def _table_pars(t):
    for row in t.rows:
        for cell in row.cells:
            yield from cell.paragraphs
            for nt in cell.tables:
                yield from _table_pars(nt)


def _runs(p):
    """Прямые фрагменты абзаца и границы уже внесенных правок."""
    out = []
    for child in p._p:
        if child.tag == qn("w:hyperlink"):
            out.extend(k for k in child if k.tag in TEXT_NODES)
        elif child.tag in TEXT_NODES:
            out.append(child)
    return out


SIMPLE_CHILDREN = {qn("w:rPr"), W_T}
INLINE_CHILDREN = SIMPLE_CHILDREN | {qn("w:br"), qn("w:cr"), qn("w:tab"), qn("w:softHyphen"), qn("w:noBreakHyphen")}
TEXT_NODES = {W_R, FIELD, qn("w:ins"), qn("w:del"), qn("w:moveFrom"), qn("w:moveTo"),
              qn("w:sdt"), qn("w:smartTag"), qn("w:customXml")}


def _field_runs(body):
    """Защищаем и код, и результат поля. Вложенные поля могут продолжаться в другом абзаце."""
    protected = set()
    depth = 0
    # Идем в порядке документа, включая таблицы, без повторов объединенных ячеек.
    for r in body.iter(W_R, FIELD):
        markers = r.findall(FIELD_CHAR)
        if depth or r.tag == FIELD or markers or r.find(qn("w:instrText")) is not None:
            protected.add(r)
        for marker in markers:
            kind = marker.get(FIELD_TYPE)
            if kind == "begin":
                depth += 1
            elif kind == "end" and depth:
                depth -= 1
    return protected


def _simple(r):
    """Фрагмент из одного текста (w:t) и оформления: такой можно безопасно делить и править.
    Табуляции, переносы, рисунки, надписи, сноски и поля не трогаем."""
    kids = list(r)
    return bool(kids) and all(k.tag in SIMPLE_CHILDREN for k in kids) and len(r.findall(W_T)) == 1


def _text(r, line_break=" "):
    """Видимый текст фрагмента; табуляции и переносы — как пробел (для поиска), содержимое надписей не берется."""
    if r.tag == FIELD:
        return "".join(t.text or "" for t in r.iter(W_T))
    if r.tag != W_R:
        # Не склеивать текст по краям правок и вложенных объектов в ложное совпадение.
        return "\uFFFC"
    out = []
    for k in r:
        if k.tag == W_T:
            out.append(k.text or "")
        elif k.tag in (qn("w:br"), qn("w:cr")):
            out.append(line_break)
        elif k.tag == qn("w:tab"):
            out.append(" ")
        elif k.tag == qn("w:noBreakHyphen"):
            out.append("-")
        elif k.tag in (qn("w:drawing"), qn("w:pict"), qn("w:object"), qn("w:footnoteReference"),
                       qn("w:endnoteReference")) or k.tag.endswith("}AlternateContent"):
            out.append("\uFFFC")                      # непрозрачный объект — разрыв для поиска
    return "".join(out)


def _split(r, offset):
    """Делит простой фрагмент r на два по позиции offset; возвращает правую часть."""
    txt = r.find(W_T).text or ""
    right = copy.deepcopy(r)
    lt, rt = r.find(W_T), right.find(W_T)
    lt.text, rt.text = txt[:offset], txt[offset:]
    for t in (lt, rt):
        t.set(qn("xml:space"), "preserve")
    r.addnext(right)
    return right


def _parts(r):
    """Для w:t + w:br + w:t выделяем текстовые части, оставляя разрыв и оформление в документе."""
    props = r.find(qn("w:rPr"))
    parts = [k for k in r if k is not props]
    if (r.tag == W_R and len(parts) > 1 and any(k.tag == W_T for k in parts)
            and all(k.tag in INLINE_CHILDREN for k in parts)):
        for k in parts[:-1]:
            piece = OxmlElement("w:r")
            piece.attrib.update(r.attrib)
            if props is not None:
                piece.append(copy.deepcopy(props))
            piece.append(k)
            r.addprevious(piece)
            yield piece
    yield r


def _isolate(p, start, end, protected, comment=False):
    """Фрагменты абзаца, точно покрывающие символы [start, end). None — если текст разбит неудобно (поля и т. п.)."""
    pos = 0
    runs = _runs(p)
    out = []
    for r in runs:
        txt = _text(r)
        n = len(txt)
        a, b = pos, pos + n
        pos = b
        if b <= start or a >= end:
            continue
        if r in protected:                              # в т. ч. пустое поле между частями слова
            if not comment:
                return None
            out.append(r)
            continue
        if not n:
            continue
        for part in _parts(r):
            left, a = a, a + len(_text(part))
            if a <= start or left >= end:
                continue
            if not _simple(part):
                if comment and part.tag == W_R:
                    out.append(part)
                    continue
                return None
            if left < start:
                part = _split(part, start - left)
                left = start
            if a > end:
                _split(part, end - left)
            out.append(part)
    if comment and out:
        # Маркеры примечания оставляем снаружи поля, не вмешиваясь в его инструкцию и результат.
        first, last = out[0], out[-1]
        while first in protected and first.getprevious() in protected:
            first = first.getprevious()
        while last in protected and last.getnext() in protected:
            last = last.getnext()
        return [first, last]
    return out or None


def _ptext(p):
    return "".join(_text(r) for r in _runs(p))


def _find(texts, quote, marker=""):
    """Ищем в исходном тексте. У повторяющейся цитаты учитываем явный маркер списка."""
    if not quote.strip():
        return None
    first = marked = None
    unique = True
    for p, text in texts:
        i = text.find(quote)
        if marker and i >= 0:
            # После ручной замены слов в пункте по-прежнему важна его нумерация.
            lines = "".join(_text(r, "\n") for r in _runs(p))
        while i >= 0:
            # Цитата «20мм» могла остаться только внутри «120мм» или «20ммоль».
            end = i + len(quote)
            if (re.fullmatch(r"\w\w", text[max(0, i - 1):i + 1])
                    or re.fullmatch(r"\w\w", text[end - 1:end + 1])
                    or (marker and end < len(text) and not text[end].isspace())):
                i = text.find(quote, i + 1)
                continue
            if first is None:
                first = p, i
            else:
                unique = False
                if not marker:
                    break
            if marker:
                before = lines[:i].rsplit("\n", 1)[-1].strip()
                explicit = before == marker or (len(marker) == 1 and before.endswith(" " + marker))
                if not explicit and (before or not _numbered(p)):
                    i = text.find(quote, i + 1)
                    continue
                if marked is not None:
                    return marked[0], marked[1], False
                marked = p, i
            i = text.find(quote, i + 1)
        if not marker and not unique:
            break
    if marked:
        return marked[0], marked[1], True
    return (*first, unique and not marker) if first else None


_INVISIBLE = str.maketrans("", "", "\u00ad\u200b\u2060\ufeff")


def _list_text(text):
    return " ".join(text.translate(_INVISIBLE).split())


def _numbered(p):
    """У автоматического списка Word маркер задан в абзаце или унаследован от стиля."""
    el = p._p
    style = None
    seen = set()
    while el is not None and el not in seen:
        seen.add(el)
        num = el.find(qn("w:pPr") + "/" + qn("w:numPr") + "/" + qn("w:numId"))
        if num is not None:
            return num.get(qn("w:val")) not in (None, "0")
        style = p.style if style is None else style.base_style
        el = style.element if style is not None else None
    return False


def _signs(texts):
    """Сохраняем позиции точек исходника. PDF может склеить пробелы и удалить мягкий перенос."""
    for p, text in texts:
        if "." not in text and ";" not in text:
            continue
        if p._p.find(".//" + qn("w:br")) is not None or p._p.find(".//" + qn("w:cr")) is not None:
            text = "".join(_text(r, "\n") for r in _runs(p))
        variants = [text]
        if "\u202f" in text:
            variants.append(text.replace("\u202f", ""))
        positions = [m.start() for m in re.finditer("[.;]", text)]
        for variant in variants:
            # Различаем начало нумерованного пункта и ссылку «См. раздел 1. ...».
            normalized = _list_text(re.sub(r"\n(?=\s*(?:\d{1,3}|[А-Яа-яЁё])[.)]\s)", " | ", variant))
            for pos, m in zip(positions, re.finditer("[.;]", normalized)):
                yield p, pos, normalized, m.start()


def _point_target(signs, quote, marker):
    stem = _list_text(quote)[:-1]
    if not stem:
        return None
    marked, plain, completed = {}, {}, False
    truncated = len(stem.split()) >= 10  # layout._ending оставляет последние десять слов.
    compact = (marker or "") + stem.replace(" ", "")
    for p, pos, text, end in signs:
        # При повторном запуске «5л.» уже могло стать «5 л;». Совпадение без
        # пробелов только запрещает замену, но не определяет место для записи.
        if marker and text[end] == ";" and not text.endswith(stem, 0, end):
            head = text[max(0, end - 2 * len(compact)):end].rsplit("| ", 1)[-1]
            if (len(marker) == 1 or head.startswith(marker + " ")) and head.replace(" ", "").endswith(compact):
                return None
        # В новой редакции исходника «Код 5.» мог стать «Код 5.6.».
        if text[end + 1:end + 2] not in ("", " ") or not text.endswith(stem, 0, end):
            continue
        prefix = text[:end - len(stem)]
        before = prefix.rstrip()
        explicit = marker and (before == marker or before.endswith((" " if len(marker) == 1 else "| ") + marker))
        if not explicit and prefix and not prefix.endswith(" "):
            continue  # цитата оказалась концом другого слова
        if truncated and marker and before.rsplit("| ", 1)[-1].startswith(marker + " "):
            explicit = True
        if not explicit and marker and (not before or truncated) and _numbered(p):
            explicit = True
        if text[end] == ";":
            if explicit:
                # Совпадающая точка может завершать последний пункт того же списка.
                return None
            completed = True
            continue
        target = marked if explicit else plain
        target[p._p, pos] = p, pos
    # Если в PDF есть маркер, в Word ищем его или нумерацию. Одна совпавшая фраза
    # из обычного абзаца не подтверждает адрес даже после ручной правки пункта.
    if not marked and (marker or completed):
        return None
    choices = marked or plain
    if choices:
        return (*next(iter(choices.values())), len(choices) == 1)
    return None


def _targets(texts, protected, f, signs):
    """Проверяем все фрагменты одной строки до записи. Сохраняем исходные координаты."""
    src, ops = edits.for_export(f)
    bad = (f.get("bad") or "").split(" … ")[0]
    if edits.list_sign(f, src, ops):
        found = _point_target(signs, src, f.get("marker", ""))
        if not found:
            return []
        ops = [dict(ops[0], start=0)]
    else:
        found = _find(texts, src, f.get("marker", ""))
    if found:
        p, pos, unique = found
        if unique and ops:
            targets = []
            for op in ops:
                start = pos + op["start"]
                end = start + len(op["old"])
                runs = _isolate(p, start, end, protected)
                if (not runs or "".join(_text(r) for r in runs) != op["old"]
                        or any(r.getparent() is not runs[0].getparent() for r in runs)):
                    break
                targets.append((p, start, end, op["new"]))
            else:
                return targets
        if ops:
            bad, offset = ops[0]["old"], ops[0]["start"]
        else:
            offset = (f.get("src") or src).find(bad) if bad.strip() else -1
        if offset < 0:
            bad, offset = src, 0
        pos += offset
    else:
        # У пункта списка без его цитаты нельзя привязываться к чужим последним словам.
        if f.get("rule") == "list_end" or len(bad.strip()) < 3:
            return []
        found = _find(texts, bad)
        if not found:
            return []
        p, pos, _ = found
    return [(p, pos, pos + len(bad), None)]


def _prepare(doc, findings):
    # Объединенная ячейка может встретиться в нескольких строках таблицы.
    pars = {p._p: p for p in _paragraphs(doc)}
    texts = [(p, _ptext(p)) for p in pars.values()]
    protected = _field_runs(doc.element.body)
    by_paragraph = defaultdict(list)
    signs = list(_signs(texts)) if any(f.get("rule") == "list_end" for f in findings) else []
    for i, f in enumerate(findings, 1):
        for p, start, end, good in _targets(texts, protected, f, signs):
            by_paragraph[p._p].append((start, end, i, good))
    # Пересекаться могут цитаты, но не сами замены. При конфликте оставляем примечания.
    blocked = set()
    for places in by_paragraph.values():
        right, owner = -1, None
        places.sort(key=lambda x: x[0])
        for start, end, i, good in places:
            if start < right:
                blocked.update((owner, i))
            if end > right:
                right, owner = end, i
    # Изменение конца абзаца не сдвигает позиции слева от него.
    for key, places in by_paragraph.items():
        for start, end, i, good in reversed(places):
            if i in blocked:
                good = None
            runs = _isolate(pars[key], start, end, protected, comment=good is None)
            if runs:
                yield i, runs, good


def _insert_text(ins, runs, good):
    """Сохраняем оформление неизменившихся частей, включая индексы в единицах."""
    sources = [runs[0]] * len(good)
    if len(runs) > 1:
        old = "".join(_text(r) for r in runs)
        styles = [r for r in runs for _ in _text(r)]
        for tag, a, b, c, d in SequenceMatcher(None, old, good).get_opcodes():
            if tag == "equal":
                sources[c:d] = styles[a:b]
            elif c < d:
                sources[c:d] = [styles[min(a, len(styles) - 1)]] * (d - c)
    start = 0
    while start < len(good):
        end = start + 1
        while end < len(good) and sources[end] is sources[start]:
            end += 1
        nr = OxmlElement("w:r")
        rpr = sources[start].find(qn("w:rPr"))
        if rpr is not None:
            nr.append(copy.deepcopy(rpr))
        t = OxmlElement("w:t")
        t.text = good[start:end]
        t.set(qn("xml:space"), "preserve")
        nr.append(t)
        ins.append(nr)
        start = end


def _rev(tag, rid, author, date):
    e = OxmlElement(tag)
    e.set(qn("w:id"), str(rid))
    e.set(qn("w:author"), author)
    e.set(qn("w:date"), date)
    return e


def review(src_path, findings, out_path, author="Корректор"):
    """→ (примечаний, исправлений, не найдено)."""
    doc = Document(src_path)
    date = dt.datetime.now().replace(microsecond=0).isoformat() + "Z"
    # В исходнике уже могут находиться правки других рецензентов.
    used = {int(rid) for el in doc.element.iter() if (rid := el.get(qn("w:id"))) and rid.isdecimal()}
    revision_ids = (i for i in count(1) if i not in used)
    n_comments = n_changes = 0
    findings = sorted(findings, key=lambda f: f.get("page", 0))
    placed = set()
    for i, runs, good in _prepare(doc, findings):
        text = edits.explanation(findings[i - 1])
        placed.add(i)
        first, last = runs[0], runs[-1]
        if good is not None:
            # правка: <w:del>как было</w:del><w:ins>как правильно</w:ins>
            d = _rev("w:del", next(revision_ids), author, date)
            ins = _rev("w:ins", next(revision_ids), author, date)
            _insert_text(ins, runs, good)
            first.addprevious(d)
            for r in runs:
                d.append(r)
                for t in r.findall(W_T):
                    t.tag = qn("w:delText")
            d.addnext(ins)
            first_el, last_el = d, ins
            n_changes += 1
        else:
            first_el, last_el = first, last
        c = doc.comments.add_comment(text=f"№ {i}. {text}".strip(), author=author, initials="К")
        cs = OxmlElement("w:commentRangeStart")
        cs.set(qn("w:id"), str(c.comment_id))
        first_el.addprevious(cs)
        ce = OxmlElement("w:commentRangeEnd")
        ce.set(qn("w:id"), str(c.comment_id))
        last_el.addnext(ce)
        ref = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        st = OxmlElement("w:rStyle")
        st.set(qn("w:val"), "CommentReference")
        rpr.append(st)
        ref.append(rpr)
        cr = OxmlElement("w:commentReference")
        cr.set(qn("w:id"), str(c.comment_id))
        ref.append(cr)
        ce.addnext(ref)
        n_comments += 1
    doc.save(out_path)
    return n_comments, n_changes, len(findings) - len(placed)
