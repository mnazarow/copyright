"""Быстрый разбор строк содержания PDF."""
import re


class _Toc:
    def __init__(self, title, num):
        self.g = (None, title, num)

    def group(self, i):
        return self.g[i]


def toc_match(text):
    """Строка содержания «Заголовок …… 12» — разбор без регулярного выражения с возвратами
    (на строках с сотнями пробелов прежнее выражение работало секундами)."""
    t = text.rstrip()
    m = re.search(r"(\d{1,3})$", t)
    if not m or (m.start() and t[m.start() - 1].isdigit()):
        return None
    head = t[:m.start()]
    title = head.rstrip(".\u2026\ufffd·_ \t")
    if len(head) - len(title) < 3 or len(title.strip()) < 4:
        return None
    return _Toc(title.strip(), m.group(1))
