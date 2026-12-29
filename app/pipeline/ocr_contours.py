"""Проверка неоднозначных начертаний в векторных подписях."""
import re
import subprocess
from collections import defaultdict

import pymupdf as pdf

# В смешанном режиме Tesseract может вернуть часть русских сокращений латиницей.
_LOOKALIKES = str.maketrans("ABCEHKMOPTX", "АВСЕНКМОРТХ")
_LIST = re.compile(r"\([А-ЯЁA-Z]{1,5}[ОO0](?:, [А-ЯЁA-Z]{2,6}){2,}\)")


def _split(ink, gap):
    """Делим по просветам. Наклонные соседние буквы чуть перекрываются по X."""
    parts = []
    for r in ink:
        if not parts or r.x0 - parts[-1][0].x1 > gap:
            parts.append((pdf.Rect(), []))
        parts[-1][0].include_rect(r)
        parts[-1][1].append(r)
    return parts


def _lists(display, groups, tokens, read):
    # Лишь повторяющийся перечень сокращений в скобках, с одинаковым
    # начертанием первого слова и двумя независимыми чтениями без цифр.
    pending = [(i, box, text) for (key, text), members in groups.items()
               if key and len(members) > 1 for i, box in members]
    if not 0 < len(pending) <= 64:
        return
    boxes = [box for _, box, _ in pending]
    rus = read(display, boxes, 24, "rus")
    mixed = read(display, boxes, 28, "rus+eng")
    for k, (i, _, text) in enumerate(pending):
        a, sa = rus.get(k, ("", 0))
        b, sb = mixed.get(k, ("", 0))
        if a == text == b.translate(_LOOKALIKES) and sa >= 50 and sb >= 70:
            words = text.split()
            tokens[i][:len(words)] = words


def _settle(display, found, ink, read, mask):
    """Используем совпадения только с другими словами на этом же чертеже."""
    tokens = [text.split() for _, text in found]
    # Несколько строк с лидирующими числами могут быть нумерацией.
    numbered = sum(bool(re.match(r"\s*\d", text)) for _, text in found) > 1
    # Не переосмысливаем обозначение, которое встречается и вне перечня.
    codes = {w.translate(_LOOKALIKES) for _, text in found
             for w in re.findall(r"\b\w*\d+\b", _LIST.sub("", text))}
    glyphs = defaultdict(lambda: defaultdict(set))
    positions = []
    groups = defaultdict(list)
    remaining = 5000
    for i, (line, text) in enumerate(found):
        parts = _split((r for r in ink if line.contains(r)), .32 * line.height)
        # На перекрывающихся строках один и тот же контур может
        # попасть в несколько рамок. Ограничиваем общее число масок.
        remaining -= sum(len(paths) for _, paths in parts)
        if remaining < 0:
            return found
        if len(parts) != len(tokens[i]):
            continue
        match = _LIST.match(text)
        if match and re.search("[А-ЯЁ]", match[0]):
            phrase = match[0].translate(_LOOKALIKES).replace("0", "О")
            last = len(phrase.split()) - 1
            key = mask(display, *parts[0])
            bounds = parts[0][0] | parts[last][0]
            code = phrase[1:phrase.index(",") - 1] + "0"
            if code not in codes and bounds.width <= 32 * bounds.height:
                groups[key, phrase].append((i, bounds))
        for j, (box, strokes) in enumerate(parts):
            word = tokens[i][j]
            if not re.fullmatch(r"[а-яё]{2,}|\d", word):
                continue
            letters = _split(strokes, -.05 * line.height)
            if len(letters) != len(word):
                continue
            for k, (r, paths) in enumerate(letters):
                key = mask(display, r, paths)
                if key:
                    glyphs[key][word[k]].add(word)
                    positions.append((key, i, j, k, box))

    _lists(display, groups, tokens, read)
    uncertain = []
    for key, i, j, k, box in positions:
        word = tokens[i][j]
        others = glyphs[key].keys() - {word[k]}
        if len(others) != 1:
            continue
        letter = others.pop()
        if not letter.isalpha():
            continue
        if word.isdigit():
            # Отдельное начертание в начале фразы совпало с буквой
            # в соседнем слове и хотя бы ещё в одном другом слове.
            if (not numbered and j == 0 and len(tokens[i]) >= 3
                    and not any(word in code and code != word for code in codes)
                    and tokens[i][1] in glyphs[key][letter]
                    and len(glyphs[key][letter]) >= 2 and all(w.isalpha() for w in tokens[i][1:])):
                tokens[i][j] = letter
        elif len(glyphs[key][word[k]]) == 1 and .5 <= box.width / box.height <= 12:
            uncertain.append((i, j, box, word[:k] + letter + word[k + 1:]))

    if 0 < len(uncertain) <= 64:
        boxes = [b for _, _, b, _ in uncertain]
        reads = [read(display, boxes, size, lang) for size, lang in [(17, "rus"), (28, "rus+eng")]]
        for k, (i, j, _, proposed) in enumerate(uncertain):
            if all(r.get(k, ("", 0))[0] == proposed and r[k][1] >= 85 for r in reads):
                tokens[i][j] = proposed
    return [(box, text if words == text.split() else " ".join(words))
            for (box, text), words in zip(found, tokens)]


def settle(display, found, ink, read, mask):
    """При сбое повторного чтения сохраним все результаты предыдущего прохода."""
    try:
        return _settle(display, found, ink, read, mask)
    except (OSError, subprocess.SubprocessError, RuntimeError, TypeError, ValueError):
        return found
