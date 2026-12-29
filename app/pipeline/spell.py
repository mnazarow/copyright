"""Орфография: словарь Hunspell (офлайн) и LanguageTool (по желанию)."""
import re
import shutil
import subprocess
from collections import Counter

from .autofix import hit
from .common import AUTHOR

WORD = re.compile(r"(?<![\w-])([А-ЯЁа-яё][а-яё]{2,}(?:-[а-яё]{2,})?)(?![\w-])")


def hunspell_available():
    return shutil.which("hunspell") is not None


def _candidates(idx):
    """Слова, целиком лежащие в одной строке (без переносов), с адресами."""
    occ = {}
    freq = Counter()
    for page, p in idx.pages.items():
        lines = p["lines"]
        for i, ln in enumerate(lines):
            text = ln["text"]
            prev_hyph = i > 0 and lines[i - 1]["text"].rstrip().endswith("-")
            words = list(WORD.finditer(text))
            for k, m in enumerate(words):
                w = m.group(1)
                if k == 0 and m.start() <= 3 and w[0].islower() and (prev_hyph or i == 0):
                    continue                      # хвост слова после переноса (в т. ч. из другой колонки)
                if m.end() >= len(text.rstrip()) - 1 and text.rstrip().endswith("-"):
                    continue                      # начало слова перед переносом
                if w[0].isupper() and text[:m.start()].strip():
                    continue                      # имя собственное внутри строки (улица, город, марка)
                if text[m.end():m.end() + 1] == "." and len(w) <= 7:
                    continue                      # сокращение: «отопл.», «нерж.»
                freq[w.lower()] += 1
                occ.setdefault(w, []).append((page, ln, m.start(1)))
    return occ, freq


def hunspell(idx, st, log=print):
    if not st.get("hunspell_enabled") or not hunspell_available():
        if st.get("hunspell_enabled"):
            log("Hunspell не установлен — словарная проверка пропущена")
        return []
    occ, freq = _candidates(idx)
    wl = {w.lower() for w in re.split(r"[\s,;]+", st.get("whitelist") or "") if w}
    stems = [w for w in wl if len(w) >= 5]
    words = [w for w in occ if w.lower() not in wl and w.lower().replace("ё", "е") not in wl
             and not any(w.lower().startswith(s) for s in stems)]
    if not words:
        return []
    d = st.get("hunspell_dict") or "ru_RU"
    try:
        r = subprocess.run(["hunspell", "-i", "utf-8", "-d", d, "-a"], check=False, input="\n".join(words), capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
    except Exception as e:  # noqa
        log(f"Hunspell: ошибка запуска: {e}")
        return []
    if r.returncode != 0 or (not r.stdout.strip() and r.stderr.strip()):
        log(f"Hunspell: словарь «{d}» недоступен или ошибка: {(r.stderr or '').strip()[:200]}")
        return []
    bad = {}
    for line in r.stdout.splitlines():
        if line.startswith("& "):
            head, _, sug = line.partition(":")
            parts = head.split()
            if len(parts) < 2:
                continue
            w = parts[1]
            bad[w] = [s.strip() for s in sug.split(",") if s.strip()][:4]
    maxf = int(st.get("hunspell_max_freq", 2) or 0)
    H = []
    for w, sug in bad.items():
        if maxf and freq[w.lower()] > maxf:
            continue
        if not sug:
            continue                      # совсем неизвестное слово без вариантов — скорее термин
        for page, ln, start in occ.get(w, [])[:3]:
            text = ln["text"]
            if st.get("hunspell_action") == "fix":
                good = sug[0]
                H.append(hit("spell", page, text, w, good, "Орфография",
                             f"Слова «{w}» нет в словаре; исправлено по первому варианту словаря Hunspell "
                             f"(другие варианты: {', '.join(sug[1:]) or 'нет'}).", group=("spell", w),
                             start=start, row=ln))
            else:
                H.append(hit("spell", page, text, w, None, AUTHOR,
                             f"Слова «{w}» нет в словаре русского языка. Возможные варианты: {', '.join(sug)}. "
                             "Если это термин или марка, его можно добавить в белый список.",
                             group=("spell", w, page), start=start, row=ln))
    return H


def _lt_positions(text):
    """Позиции Java в единицах UTF-16. Внутри суррогатной пары границы символа нет."""
    if not re.search(r"[\U00010000-\U0010ffff]", text):
        return None
    units, positions = 0, {0: 0}
    for i, char in enumerate(text, 1):
        units += 2 if ord(char) > 0xffff else 1
        positions[units] = i
    return positions


def _lt_match(match, text, positions):
    if not isinstance(match, dict):
        return None
    start, size = match.get("offset"), match.get("length")
    if type(start) is not int or type(size) is not int or start < 0 or size <= 0:
        return None
    end = start + size
    if positions:
        start, end = positions.get(start), positions.get(end)
    if start is None or end is None or end > len(text):
        return None
    rule, replacements = match.get("rule", {}), match.get("replacements", [])
    if (not isinstance(rule, dict) or not isinstance(rule.get("category", {}), dict)
            or not isinstance(replacements, list) or not all(
                isinstance(r, dict) and isinstance(r.get("value"), str) for r in replacements[:3])):
        return None
    return start, text[start:end], [x["value"] for x in replacements[:3]], rule


def languagetool(idx, st, log=print, should_stop=None):
    if not st.get("lt_enabled"):
        return []
    import time

    import httpx

    from .common import Cancelled
    url = (st.get("lt_url") or "").rstrip("/") + "/v2/check"
    disabled = ",".join((st.get("lt_disabled_rules") or "").split())
    level = "picky" if st.get("lt_picky") else "default"
    H = []
    total, t0 = len(idx.pages), time.time()
    last = t0
    with httpx.Client(timeout=30) as client:             # одно соединение на весь документ
        for n, (page, p) in enumerate(idx.pages.items(), 1):
            if should_stop and should_stop():
                raise Cancelled()
            if time.time() - last >= 30:
                last = time.time()
                log(f"  … LanguageTool: проверено {n - 1} из {total} страниц, находок {len(H)}, {int(last - t0)} с")
            for ln in p["lines"]:
                text = ln["text"].strip()
                if len(text) < 25 or not re.search(r"[а-яё]{3,}", text):
                    continue
                if should_stop and should_stop():
                    raise Cancelled()
                try:
                    r = client.post(url, data={"text": text, "language": "ru-RU", "disabledRules": disabled,
                                               "level": level})
                    r.raise_for_status()
                    matches = r.json().get("matches", [])
                    if not isinstance(matches, list):
                        raise TypeError("поле matches должно быть списком")
                except Exception as e:  # noqa
                    log(f"⚠ LanguageTool недоступен ({e.__class__.__name__}: {str(e)[:200]}); грамматическая проверка "
                        f"остановлена на стр. {page} — остальные проверки продолжаются")
                    return H
                positions = _lt_positions(text) if matches else None
                for m in matches:
                    parsed = _lt_match(m, text, positions)
                    if parsed is None:
                        log(f"LanguageTool: пропущено некорректное замечание на стр. {page}")
                        continue
                    start, bad, rep, rule = parsed
                    rid = rule.get("id", "")
                    cat = str(rule.get("category", {}).get("id", ""))
                    if not bad.strip() or rid == "MORFOLOGIK_RULE_RU_RU":
                        continue                      # орфографию делает Hunspell
                    type_ = {"PUNCTUATION": "Пунктуация", "GRAMMAR": "Грамматика", "STYLE": "Стилистика",
                             "TYPOGRAPHY": "Типографика", "CASING": "Орфография"}.get(cat, "Грамматика")
                    note = f"{m.get('message', '')} (LanguageTool, правило {rid})."
                    H.append(hit("lt", page, text, bad, rep[0] if rep else None, type_ if rep else AUTHOR,
                                 note, group=("lt", page, text, bad), start=start, row=ln))
    return H
