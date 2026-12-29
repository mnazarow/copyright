"""Технический контроль PDF (preflight), OCR страниц-сканов, PDF с пометками."""
import re
from collections import Counter

import pymupdf

from . import diagram_ocr, edits
from .common import Cancelled, safe_dpi, yo
from .numbers import UNIT
from .scripts.scan import LIST_MARK, PAGE_LABEL, large_image


def preflight(pdf_path, st, dump):
    with pymupdf.open(pdf_path) as doc:
        return _preflight(doc, st, dump)


def _image_boxes(page):
    """Положение и размер (в пикселях) всех картинок страницы за один проход. page.get_image_rects(xref) на каждую
    картинку распаковывал ее целиком и пересчитывал отпечатки всех картинок страницы — на каталоге с крупными
    фотографиями это сотни мегабайт и минуты на страницу."""
    try:
        return [(pymupdf.Rect(i["bbox"]), i.get("width") or 0, i.get("height") or 0) for i in page.get_image_info()]
    except Exception:  # noqa
        return []


_WORD = re.compile(r"[а-яё]{3,}|[a-z]{3,}", re.IGNORECASE)
_MEASUREMENT = re.compile(rf"[+−-]?\d+(?:[.,]\d+)?\s*{UNIT}\.?")
_TITLE = re.compile(r"(?:\d+(?:\.\d+)*\.?\s+)?[А-ЯЁA-Z][^.!?;\d]{0,90}")


def _body_text(lines, height, scan=False):
    """Колонтитулы уже отделены extract.py. Номер иногда напечатан внутри основной области."""
    parts = []
    for row in lines:
        text = row["text"].strip()
        if PAGE_LABEL.fullmatch(text) or (scan and LIST_MARK.fullmatch(text)):
            continue
        if height and "y" in row:
            y = row["y"] + row.get("height", 0) / 2
            if text.isdecimal() and len(text) <= 4 and (y < .12 * height or y > .88 * height):
                continue
            # Заголовок поверх скана не подтверждает чтение его содержимого.
            # Строки с параметрами оборудования и самостоятельные фразы оставляем.
            if scan and (y < .15 * height or y > .85 * height) and _TITLE.fullmatch(text):
                continue
        parts.append(text)
    return " ".join(parts)


def has_text(page):
    if page.get("ocr"):
        return bool(_body_text(page["lines"], page.get("page_height", 0)))
    image = page.get("big_image") or page.get("has_image")
    text = _body_text(page["lines"], page.get("page_height", 0), scan=image)
    if page.get("big_image"):
        return len(text) >= 5 or bool(_MEASUREMENT.fullmatch(text))
    if image:
        return bool(text)
    return bool(text) or any(s.strip() and not s.strip().isdecimal() and not PAGE_LABEL.fullmatch(s.strip())
                             for key in ("head", "foot") for s in page.get(key, []))


def _new_lines(lines, original):
    """Убираем повторы уже известных строк по месту, даже если OCR исказил буквы."""
    native = [r for key in ("head_rows", "lines", "foot_rows") for r in original.get(key, [])
              if "height" in r and "x" in r and "right" in r]
    if not native:
        return lines
    result = []
    for row in lines:
        center = row["y"] + row["height"] / 2
        overlap = next((r for r in native if r["y"] <= center <= r["y"] + r["height"]
                        and row["x"] < r["right"] and row["right"] > r["x"]), None)
        if not overlap:
            result.append(row)
        elif LIST_MARK.fullmatch(overlap["text"]) and row["right"] > overlap["right"] + row["height"]:
            # В текстовом слое есть только маркер. OCR мог отдать его вместе с текстом пункта.
            parts = row["text"].split(maxsplit=1)
            if len(parts) == 2 and (parts[0] == overlap["text"].strip() or row.get("bullet")):
                result.append(dict(row, text=parts[1], x=overlap["right"], bullet=False, first_box=None))
            else:
                # Если OCR пропустил сам маркер, сохраняем текст пункта целиком.
                result.append(dict(row, x=overlap["right"]))
    return result


def _readable_ocr(lines, height, original):
    """Одиночные знаки на фотографии и распознанный номер страницы не подтверждают чтение скана."""
    margins = {s.casefold().strip() for key in ("head", "foot") for s in original.get(key, [])}
    body = []
    edge = [[], []]
    for row in lines:
        text = row["text"].strip()
        if text.casefold() in margins:
            continue
        center = row["y"] + row["height"] / 2
        if .08 * height <= center <= .92 * height:
            body.append(row)
        elif (row.get("bullet") or LIST_MARK.match(text)) and _WORD.search(text):
            edge[center > .92 * height].append(row)
    # На коротком скане весь список бывает в верхних 8% листа. Одиночную
    # строку колонтитула или номер страницы по-прежнему не засчитываем.
    for group in edge:
        if len(group) >= 2:
            body.extend(group)
    text = _body_text(body, height)
    if _MEASUREMENT.fullmatch(text):
        return True
    # На фотографиях Tesseract возвращает обрывки из 1–2 букв, штрихи и цепочки
    # одинаковых знаков. Учитываем их в объеме страницы, но не как связный текст.
    symbols = sum(not c.isspace() for c in text)
    words = sum(len(w) for w in _WORD.findall(text) if len(set(yo(w).lower())) > 1)
    # В таблице слова и многозначные числа вместе могут составлять основной текст.
    digits = sum(len(group) for group in re.findall(r"\d{2,}", text))
    return (words >= 5 or digits >= 6) and words + digits >= symbols * .45


def _preflight(doc, st, dump):
    res = {"fonts_not_embedded": [], "low_dpi": [], "page_sizes": {}, "scans": [], "empty": dump.get("empty_pages", []),
           "placeholders": sorted({r["page"] for r in dump.get("placeholders", [])}), "items": [], "curves": [],
           "vector_pages": []}
    sizes = Counter()
    fonts = {}
    technical = st.get("preflight_enabled", True)
    min_dpi = int(st.get("preflight_min_dpi") or 0) if technical else 0
    pages = {p["pdf_page"]: p for p in dump.get("lines", [])}
    for pno, page in enumerate(doc, 1):
        w, h = round(page.rect.width / 72 * 25.4), round(page.rect.height / 72 * 25.4)
        sizes[(w, h)] += 1
        if technical and st.get("preflight_fonts"):
            for f in page.get_fonts(full=True):
                name, ext = f[3], f[1]
                if not ext or ext == "n/a":
                    fonts.setdefault(name, []).append(pno)
        # Берём основной текст из того же разбора, который получат правила.
        # В полном текстовом слое даже «Стр. 1» раньше отключало OCR.
        source = pages.get(pno)
        if source is None:
            source = {"lines": [{"y": b[1], "height": b[3] - b[1], "text": b[4]}
                                for b in page.get_text("blocks") if b[6] == 0],
                      "page_height": page.cropbox.height}
        imgs = page.get_images(full=True)
        boxes = _image_boxes(page) if imgs and (min_dpi or "big_image" not in source) else []
        if "big_image" not in source:
            source["big_image"] = large_image((r for r, _, _ in boxes), page.cropbox.width, page.cropbox.height)
        source.setdefault("has_image", bool(imgs))
        if (source["big_image"] or source["has_image"]) and not has_text(source):
            res["scans"].append(pno)
        elif (not source["has_image"] and pno not in res["empty"]
              and not _body_text(source["lines"], page.cropbox.height, scan=True)):
            try:
                drawings = page.get_drawings()
                if drawings:
                    res["vector_pages"].append(pno)
                curves = sum(1 for dr in drawings if "f" in (dr.get("type") or "")
                             for it in dr["items"] if it[0] == "c")
                if curves >= 150:                 # много залитых кривых без текста — буквы переведены в кривые
                    res["curves"].append(pno)
            except Exception:  # noqa
                pass
        if min_dpi:
            for r, iw, ih in boxes:
                if r.width < 30 or r.height < 30 or not iw or not ih:
                    continue
                dpi = min(iw / (r.width / 72), ih / (r.height / 72))
                if dpi < min_dpi:
                    res["low_dpi"].append({"page": pno, "dpi": int(dpi), "px": f"{iw}×{ih}"})
    res["fonts_not_embedded"] = [{"font": k, "pages": sorted(set(v))[:20]} for k, v in fonts.items()]
    res["page_sizes"] = {f"{w}×{h} мм": n for (w, h), n in sizes.most_common()}
    # сводка строками
    it = res["items"]
    if technical and len(sizes) > 1:
        it.append("Размеры страниц различаются: " + ", ".join(f"{k} — {v} стр." for k, v in res["page_sizes"].items()))
    for f in res["fonts_not_embedded"]:
        it.append(f"Шрифт «{f['font']}» не встроен (стр. {', '.join(map(str, f['pages']))})")
    if res["low_dpi"]:
        pages = sorted({x["page"] for x in res["low_dpi"]})
        worst = min(x["dpi"] for x in res["low_dpi"])
        it.append(f"Изображения ниже {min_dpi} dpi: стр. {', '.join(map(str, pages[:20]))} (минимум {worst} dpi)")
    if res["curves"]:
        it.append("Возможен текст в кривых на стр. "
                  + ", ".join(map(str, res["curves"][:30])))
    if res["scans"]:
        it.append("Изображение без основного текстового слоя на стр. " + ", ".join(map(str, res["scans"])))
    return res


def ocr_pages(pdf_path, pages, dump, log, should_stop=None):
    """Распознает страницы-сканы Tesseract и добавляет их строки в dump."""
    if not pages:
        return []
    with pymupdf.open(pdf_path) as doc:
        return _ocr_pages(doc, pages, dump, log, should_stop)


def _solid_marker(page, span):
    """Tesseract иногда принимает черный квадрат в начале пункта за «и» или «Ш».
    Проверяем заполнение самого знака, чтобы не принимать за маркер обычный союз."""
    rect = pymupdf.Rect(span["bbox"])
    if page.rotation or rect.is_empty or rect.width > 35 or rect.height > 60:
        return False
    try:
        icon = page.get_pixmap(clip=rect, dpi=216, colorspace=pymupdf.csGRAY)
    except (RuntimeError, ValueError):
        return False
    points = [divmod(i, icon.stride) for i, v in enumerate(icon.samples) if v < 130]
    if not points:
        return False
    ys, xs = zip(*points)
    h, w = max(ys) - min(ys) + 1, max(xs) - min(xs) + 1
    return min(w, h) >= 4 and .75 <= w / h <= 1.35 and len(points) >= .70 * w * h


def _mark_logo_rows(lines):
    """В ряду разнесённых логотипов OCR часто неверно определяет регистр отдельных букв."""
    groups = {}
    for row in lines:
        groups.setdefault((row["block"], row["y"]), []).append(row)
    for cells in groups.values():
        if len(cells) < 3 or any(len(r["text"].split()) > 2 or re.search(r"\d", r["text"]) for r in cells):
            continue
        cells.sort(key=lambda r: r["x"])
        if all(b["x"] - cells[i - 1]["right"] >= min(cells[i - 1]["height"], b["height"])
               for i, b in enumerate(cells) if i):
            for row in cells:
                row["ocr_logo_row"] = True


def _ocr_lines(page, original):
    # TextPage хранит слабую ссылку на Page. Объект должен жить до конца извлечения.
    tp = page.get_textpage_ocr(language="rus+eng", dpi=safe_dpi(page, 300), full=True)
    d = page.get_text("dict", textpage=tp)
    lines = []
    for bi, b in enumerate(d["blocks"]):
        bl = b.get("lines", [])
        for li, ln in enumerate(bl):
            t = "".join(s["text"] for s in ln["spans"]).rstrip()
            if t.strip():
                x, y, right, bottom = ln["bbox"]
                lines.append({"block": bi, "line": li, "y": round(y, 1), "text": t,
                              "x": round(x, 1), "right": round(right, 1), "height": round(bottom - y, 1),
                              "last": li == len(bl) - 1})
                # В скане нет текстового слоя для поиска при пересборке. Для стыков
                # строк сохраняем только два крайних слова, а не весь слой OCR.
                words = [sp for sp in ln["spans"] if sp["text"].strip()]
                for key, word in (("first_box", words[0]), ("last_box", words[-1])):
                    if len(word["text"].split()) == 1:
                        lines[-1][key] = [round(v, 1) for v in word["bbox"]]
                if (len(t) == 1 or t[1].isspace()) and (t[0].isalpha() or t[0] in "|¦"):
                    first = ln["spans"][0]
                    if len(first["text"].strip()) == 1 and _solid_marker(page, first):
                        lines[-1]["bullet"] = True
    refined = diagram_ocr.refine(page, original, lines)
    if refined is not lines:
        extra = _new_lines(refined, original)
        if _readable_ocr(extra, d["height"], original):
            return extra
    lines = _new_lines(lines, original)
    return lines if _readable_ocr(lines, d["height"], original) else []


def _ocr_page(page, original):
    angle = page.rotation
    if angle not in (90, 180, 270):
        return _ocr_lines(page, original)
    # В PDF поворот иногда задан поверх уже прямого скана. MuPDF возвращает
    # координаты до поворота в обоих случаях. В документ ничего не записываем.
    # Один сбой не отменяет другую попытку. Если текста нет в обеих,
    # нужно сохранить ошибку движка для диагностики.
    error = None
    try:
        normal = _ocr_lines(page, original)
    except (RuntimeError, ValueError) as exc:
        normal, error = [], exc
    try:
        page.set_rotation(0)
        straight = _ocr_lines(page, original)
    except (RuntimeError, ValueError):
        if not normal:
            raise
        return normal
    finally:
        page.set_rotation(angle)
    if error and not straight:
        raise error

    def score(rows):
        return sum(len(w) for row in rows for w in _WORD.findall(row["text"]) if len(set(w.lower())) > 1)

    return max((normal, straight), key=lambda rows: (bool(rows), score(rows)))


def _ocr_pages(doc, pages, dump, log, should_stop=None):
    done, skipped, failed = [], [], []
    by_page = {p["pdf_page"]: p for p in dump["lines"]}
    dump["ocr"] = {"done": done, "skipped": skipped, "failed": failed}
    for pno in pages:
        if should_stop and should_stop():
            raise Cancelled()
        p = by_page[pno]
        if p.get("ocr") and has_text(p):
            done.append(pno)
            continue
        try:
            lines = _ocr_page(doc[pno - 1], p)
        except (Cancelled, MemoryError):
            raise
        except Exception as e:  # noqa
            log(f"OCR: стр. {pno} не распознана ({e})")
            failed.append(pno)
            continue
        if not lines:
            log(f"OCR: на стр. {pno} читаемый текст не найден")
            skipped.append(pno)
            continue
        _mark_logo_rows(lines)
        # Сохраняем исходное написание заголовков. Колонтитулы уже есть в head и foot.
        if p["lines"]:
            lines = sorted([*p["lines"], *lines], key=lambda r: r["y"])
        p["lines"] = lines
        p["ocr"] = True
        done.append(pno)
    return done


# флаги текстового слоя, с которыми page.search_for ищет сам (переносы склеиваются, пробелы сохраняются)
SEARCH_FLAGS = (pymupdf.TEXT_DEHYPHENATE | pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES
                | pymupdf.TEXT_MEDIABOX_CLIP)


def annotate(pdf_path, findings, out_path):
    """Копия PDF с желтой подсветкой ошибок и всплывающими примечаниями."""
    with pymupdf.open(pdf_path) as doc:
        return _annotate(doc, findings, out_path)


def _in_line(rect, line):
    # Соседние строки могут иметь пересекающиеся рамки шрифта.
    return line.contains(pymupdf.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2))


def _edge_distance(quad, line, end):
    """Расстояние в высотах строки до конца (начала) текста с учётом направления надписи."""
    direction = quad.ur - quad.ul if end else quad.ul - quad.ur
    rect = quad.rect
    if abs(direction.y) > abs(direction.x):
        return abs(line.y1 - rect.y1 if direction.y > 0 else rect.y0 - line.y0) / line.width
    return abs(line.x1 - rect.x1 if direction.x > 0 else rect.x0 - line.x0) / line.height


def _list_rects(page, tp, f):
    anchors = f.get("anchors") or [f["anchor"]]
    # В многострочном пункте слова из bad могут попасть на разные строки.
    marks = page.search_for(f["src"][-1], textpage=tp, quads=True)
    result = []
    for anchor in anchors:
        line = pymupdf.Rect(anchor)
        if line.is_empty:
            continue
        best = min((q for q in marks if _in_line(q.rect, line)), key=lambda q: _edge_distance(q, line, True), default=None)
        if best and _edge_distance(best, line, True) < .6:
            result.append(best.rect)
        else:
            # OCR сохраняет координаты до поворота. Если строка направлена вдоль
            # оси Y, находим правый край на экране и возвращаем его в координаты PDF.
            vertical = line.height > line.width and page.rotation in (90, 270)
            view = line * page.rotation_matrix if vertical else line
            sign = pymupdf.Rect(max(view.x0, view.x1 - .55 * view.height), view.y0, view.x1, view.y1)
            result.append(sign * page.derotation_matrix if vertical else sign)
    return result


def _edit_rects(cur, f, anchor):
    """Возвращаем координаты из исходной цитаты даже при повторе одного значения в строке."""
    ops = edits.plan(f)
    if not ops:
        return []
    if "lines" not in cur:
        raw = cur["tp"].extractRAWDICT()
        cur["lines"] = [ln for block in raw["blocks"] for ln in block.get("lines", [])]
    src = f["src"].replace(" ", " ")
    result = []
    for line in cur["lines"]:
        if not _in_line(pymupdf.Rect(line["bbox"]), anchor):
            continue
        chars = [c for span in line["spans"] for c in span["chars"]]
        text = yo("".join(c["c"] for c in chars)).replace(" ", " ")
        pos = text.find(src)
        if pos < 0 or len(text) != len(chars):
            continue
        if result or text.find(src, pos + 1) >= 0:
            return []
        for op in ops:
            a = pos + op["start"]
            rect = pymupdf.Rect()
            for c in chars[a:a + len(op["old"])]:
                rect.include_rect(c["bbox"])
            if not rect.is_empty:
                result.append(rect)
    return result


def _break_rects(cur, f):
    """Обе части переноса ищем у соответствующих краёв строк, включая повторные ссылки."""
    rects = [pymupdf.Rect(box) for box in f.get("break_boxes") or [] if not pymupdf.Rect(box).is_empty]
    for part in f.get("break_parts") or []:
        line = pymupdf.Rect(part["box"])
        if line.is_empty:
            continue
        # Стандартный поиск склеит слово на стыке строк и потеряет сам дефис.
        if "physical" not in cur:
            cur["physical"] = cur["page"].get_textpage(flags=SEARCH_FLAGS & ~pymupdf.TEXT_DEHYPHENATE)
        hits = cur["page"].search_for(part["text"].replace(" ", " "), textpage=cur["physical"], quads=True)
        within = (q for q in hits if _in_line(q.rect, line))
        best = min(within, key=lambda q: _edge_distance(q, line, part["end"]), default=None)
        if best:
            rects.append(best.rect)
    return rects


def _rects(cur, f):
    page, tp = cur["page"], cur["tp"]
    if f.get("break_boxes") or f.get("break_parts"):
        return _break_rects(cur, f)
    if f.get("rule") == "list_end" and (f.get("anchor") or f.get("anchors")):
        return _list_rects(page, tp, f)
    anchor = pymupdf.Rect(f["anchor"]) if f.get("anchor") else None
    if anchor:
        rects = _edit_rects(cur, f, anchor)
        if rects:
            return rects
    parts = [p.strip() for p in str(f.get("bad", "")).split(" … ")]
    needles = [p for p in parts if p and p not in {"—", "-", "–"}]
    needles.append(f["src"])
    for nd in needles:
        rects = page.search_for(nd.replace(" ", " "), textpage=tp)
        if not rects and len(nd) > 40 and not anchor:
            rects = page.search_for(nd[:40], textpage=tp)
        if anchor:
            rects = [r for r in rects if _in_line(r, anchor)]
            if len(rects) != 1:
                continue
        if f.get("rule") == "list_end" and len(rects) > 1:
            # Старые задания без координат. При неоднозначности оставляем примечание.
            continue
        # У старых проверок нет координат стыка. Не отмечаем одно целое
        # обозначение или сразу несколько его вхождений по всей странице.
        if (f.get("rule") in ("line_break", "designation_break") and
                (len(rects) != 2 or abs(rects[0].y0 - rects[1].y0) < .35 * rects[0].height)):
            continue
        if rects:
            return rects[:4]
    # Обозначение на схеме может целиком занимать строку скана. Для части
    # длинной строки координаты каждого символа по рамке восстановить нельзя.
    if anchor and f.get("ocr") and f.get("bad") == f["src"]:
        return [anchor]
    return []


def _locations(findings):
    # Одна строка отчета может описывать несколько страниц. Номер примечания общий.
    for i, f in enumerate(findings, 1):
        if f.get("status") == "rejected":
            continue
        for other in [f, *f.get("occurrences", [])]:
            item = {**f, "anchors": None, "break_boxes": None, "break_parts": None, "break_tail": None, **other}
            if f.get("edited"):
                item["fix"] = f["fix"]
            yield i, item
            if item.get("break_tail"):
                yield i, {**item, "break_boxes": None, "break_parts": None, **item["break_tail"]}


def _annotate(doc, findings, out_path):
    placed = set()
    cur = {"no": None}
    for i, f in sorted(_locations(findings), key=lambda pair: pair[1]["page"]):
        if not 0 < f["page"] <= doc.page_count:
            continue
        if cur["no"] != f["page"]:
            pg = doc[f["page"] - 1]
            cur = {"no": f["page"], "page": pg, "tp": pg.get_textpage(flags=SEARCH_FLAGS),
                   "bounds": pg.rect * pg.derotation_matrix, "notes": 0}
        page = cur["page"]
        rects = [r for r in (rect & cur["bounds"] for rect in _rects(cur, f)) if not r.is_empty]
        hint = "" if edits.scan_layout_hint(f) else f"Как правильно: {f['fix']}\n"
        text = (f"№ {i}. {f['type']}\n{hint}{f['note']}").replace(" ", " ")
        if rects:
            an = page.add_highlight_annot(rects)
            an.set_colors(stroke=(1, 0.85, 0) if f["type"] != "Требует проверки автором" else (0.55, 0.8, 1))
            an.set_info(title=f"Корректор, № {i}", content=text)
            an.update()
            placed.add(i)
        else:
            # Значок примечания занимает 16 × 16 пт. Раскладываем по видимой
            # области листа, независимо от нумерации на предыдущих страницах.
            rows = max(1, int(page.rect.height // 18))
            cols = max(1, int(page.rect.width // 18))
            column, row = divmod(cur["notes"], rows)
            point = pymupdf.Point(1 + 18 * (column % cols), 1 + 18 * row)
            an = page.add_text_annot(point * page.derotation_matrix, text)
            cur["notes"] += 1
            an.set_info(title=f"Корректор, № {i}")
            an.update()
    doc.save(out_path, garbage=3, deflate=True)
    return len(placed)
