"""Пограничные случаи правил, цитат и объединения замечаний."""
from unittest.mock import Mock

import pymupdf
import pytest

from app.pipeline import autofix as rules
from app.pipeline import common, edits, indesign
from app.pipeline.common import AUTHOR, PageIndex


def index(*lines):
    return PageIndex({"lines": [{"pdf_page": 1, "lines": [
        {"text": text, "block": 1} for text in lines]}]})


def finding(text="старый текст", bad="старый", good="новый", **kwargs):
    h = rules.hit("house", 1, text, bad, good, "Стилистика", "Стиль", **kwargs)
    return rules.to_finding(h)


def test_pdf_lock_reentry_and_errors(monkeypatch):
    lock = common.FairLock()
    monkeypatch.setattr(common, "PDF_LOCK", lock)
    monkeypatch.setattr(common, "_pdf_used", {"t": 0})
    with pytest.raises(ValueError), lock, lock:
        assert lock._count == 2
        raise ValueError
    assert not lock._count
    assert not common.release_pdf_memory()
    monkeypatch.setattr(lock, "acquire", lambda timeout: False)
    with pytest.raises(TimeoutError), common.pdf_lock(timeout=0):
        pytest.fail("не удалось получить блокировку")


def test_failed_shrink_releases_lock(monkeypatch):
    monkeypatch.setattr(common, "_pdf_used", {"t": 12})
    lock = common.FairLock()
    monkeypatch.setattr(common, "PDF_LOCK", lock)
    monkeypatch.setattr(pymupdf, "TOOLS", Mock(store_shrink=Mock(side_effect=RuntimeError)))
    common.release_pdf_memory()
    assert lock._owner is None
    assert common._pdf_used["t"] == 12


def test_file_stamp_and_eviction(tmp_path):
    c = common.PairCache(2)
    assert c.stamp(tmp_path) == (None, None)
    assert c.get("a", lambda: None) is None
    for key in "abaс":
        assert c.get(key, lambda value=key: value) == key
    assert list(c.items) == ["a", "с"]


@pytest.mark.parametrize("seconds, expected", [
    (-1, "0,0 с"), (10, "10 с"), (61, "1 мин 01 с"), (3660, "1 ч 01 мин"),
])
def test_elapsed(seconds, expected):
    assert common.dur(seconds) == expected


def test_large_quote_and_page_list():
    words = [f"слово{i}" for i in range(20)]
    text, target = " ".join(words), " ".join(words[6:12])
    src, pos = common.window_at(text, target, text.index(target), 6)
    assert (src, pos) == (target, 0)
    assert common.page_list([4, 1, 2, 1, 7], 2) == "1, 2 и еще 2"
    assert common.kind("π") == "."
    idx = index("Текст", "Ёмкость    бака")
    assert idx.locate(1, "Емкость бака")[1]["text"] == "Ёмкость    бака"
    assert idx.locate(4, "ничего") == idx.locate(1, "прочее") == (None, None)


def test_disabled_and_identity_rules():
    idx = index('10x30 "текст" 20-30 кг 10000 В')
    assert rules.rule_regex(idx, "sample", r"(текст)", r"\1", "Типографика", "") == []
    assert rules.typography(idx, {"thousands": "none"}) == []
    assert rules.phones(idx, {}) == []
    assert rules.figures(idx, {"check_figures": False}) == []
    assert rules.data_checks(idx, {}, {}) == []


@pytest.mark.parametrize("mode, expected", [
    ("space", ["1%"]), ("nospace", ["2 %", "3 %"]), ("consistent", ["1%"]),
])
def test_mixed_percent_spaces(mode, expected):
    hits = rules.percent(index("1% 2 % 3 %"), {"percent_space": mode})
    assert [h["bad"] for h in hits] == expected
    assert all(h["note"] for h in hits)


def test_dangling_without_following_line():
    candidates = [{"page": 1, "tail": tail, "block": 1}
                  for tail in ("данные г", "нет в", "текст в")]
    h, r = rules.hanging(index("текст", "текст в"), {"dangling_prepositions": candidates},
                         {"hanging_exclude_abbr": "г"})
    assert not h and len(r) == 3
    assert "сокращение" in r[0]["reason"]


@pytest.mark.parametrize("word, expected", [
    ("ЖU", None), ("Стабилизaтор", "Стабилизатор"), ("UnitА", "UnitA"),
    ("СAС", "САС"), ("CAС", "CAC"), ("CА", "CA"), ("сa", "са"),
])
def test_alphabet_conversion(word, expected):
    assert rules.convert_run(word, word) == expected


def test_mixed_words_with_exception_and_missing_source():
    idx = index("Стабилизaтор", "UnitА", "Hдля", "ПС1", "ЖU")
    data = {"mixed_alphabet_tokens": {w: [1, 2] for w in ("Стабилизaтор", "UnitА", "Hдля", "ПС1", "ЖU")},
            "latin_single_letters": [{"text": "Т", "page": 1}]}
    hits, rej = rules.alphabets(idx, data, {"code_whitelist": "ПС"})
    assert [h["good"] for h in hits] == ["Стабилизатор", "UnitA"]
    assert {r["text"] for r in rej} == {"Hдля", "ЖU", "ПС1"}


def test_style_empty_and_author_entries():
    st = {"forbidden_words": "  \nСамый: лучший\nпример\n:пусто", "brand_case": "Марка",
          "glossary": "текст: текстик,\nне пара\n:Марка"}
    hits = rules.house(index("Самый       пример, Марка"), st)
    assert [(h["bad"], h["good"]) for h in hits] == [("Самый", "Лучший"), ("пример", None)]
    assert rules.to_finding(hits[-1])["type"] == AUTHOR
    assert rules.parse_pairs(st["glossary"]) == [("текст", "текстик")]


@pytest.mark.parametrize("tail, old, new", [
    ([], "+7 123 456 78 90", "+7 (123) 456 78 90"),
    (["+7 999 123 45 67"], "+7 (777) 123 45 00", "+7 777 123 45 00"),
])
def test_phone_majority(tail, old, new):
    hits = rules.phones(index("+7 123 456 78 90", "+7 (777) 123 45 00", *tail), {"check_phone_format": True})
    assert [(h["bad"], h["good"]) for h in hits] == [(old, new)]


def test_requisites_match_only_nearest_address_and_actual_contact():
    idx = index("отдел", "mail@sample", "ул. Полевая", "info@sample")
    settings = {"requisites": "пропуск\nадрес: ул. Садовая\nофис: ул. Лесная|mail@sample|info@sample"}
    hit, = rules.requisites(idx, settings)
    assert hit["line"] == "ул. Полевая"
    assert "info@sample" in hit["note"]


def test_document_data_requires_evidence():
    idx = index("Высота", "3 ряд", "Начало", "Конец")
    dump = {"table_issues": [
        {"page": 1, "kind": "параметр", "text": "Высота"},
        {"page": 1, "kind": "ряды", "text": "ряд 1: 10 → ряд 3"},
        {"page": 2, "kind": "ряды", "text": "иной"}],
        "toc_issues": [{"page": 1, "text": t, "found": found, "printed": 3}
                       for t, found in [("Начало", [1]), ("Конец", []), ("Нет", [])]],
        "page_refs": [{"page": 1, "text": "стр. 3", "exists": exists} for exists in (True, False)]}
    hits = rules.data_checks(idx, dump, {"check_tables": True, "check_toc": True, "check_refs": True})
    assert [h["rule"] for h in hits] == ["table", "table", "toc", "toc", "ref"]
    assert hits[1]["line"] == "3 ряд"
    assert "1 стр." in hits[-1]["note"]


def test_reversed_figure_order():
    hit, = rules.figures(index("Рис. 2.3", "Рис. 2.2"), {})
    assert "Нарушен порядок" in hit["note"]


def test_conversion_with_positions_and_unsafe_markers():
    assert finding(start=1) is None
    assert finding(good="старый") is None
    assert finding(bad="нет")["edits"] == []
    assert finding("10 - 20", "-", "–")["bad"] == "10 - 20"
    assert finding("два два", "два", "три")["edits"] == []
    h = rules.hit("list_end", 1, "Текст.", "Текст.", "Текст;", "Типографика", "")
    h["exact"] = ("Текст.", ".", "Другой;", ";")
    assert "edits" not in rules.to_finding(h)


def test_systemic_hits_outside_quote_and_other_brands():
    def defect(rule, line, start, good="а"):
        return rules.hit(rule, 1, line, "x", good, "Типографика", "", start=start)
    line = "x x " + "слово " * 20 + "x"
    hs = [defect("a", line, 0), defect("a", line, len(line) - 1),
          defect("b", "x", 0), defect("b", line, 2), defect("a", line, 2, "x")]
    findings, rejected = rules.build_findings(hs, 2)
    assert len(findings) == 2 and len(rejected) == 3
    assert findings[0]["fix"].startswith("а x ")
    for threshold in (1, 5):
        assert rules.build_findings([defect("a", "x", 0, "x")], threshold) == ([], [])
    h = rules.hit("a", 1, "x", "x", "a", "Типографика", "")
    assert len(rules.build_findings([h, h], 2)[1]) == 1


def test_merge_notes_author_and_ambiguous_manual_edits():
    left = finding()
    right = finding(good=None)
    right["note"] = "Спросить автора"
    assert rules.merge_same_place(left, right)
    assert rules.merge_same_place(left, right)
    assert left["note"].count(right["note"]) == 1
    manual = finding(bad="текст", good="макет")
    manual.update(manual=True)
    assert rules.merge_same_place(left, manual)
    assert left["fix"] == "новый макет" and left["edits"] == []
    assert not rules.merge_same_place(left, finding(good="другой"))


def test_page_deduplication_respects_numbers_and_anchors():
    base = dict(finding("Проверить.", ".", ";"), rule="list_end", anchor=[1, 2, 3, 4])
    one, = rules.dedupe([base] + [dict(base, page=p) for p in (20, 2, 3, 3)])
    assert one["clause"] == "текст (также стр. 20, 2, 3)"
    assert len(one["occurrences"]) == 3
    author = finding(good=None)
    other = dict(author, page=2, rule="table", note="Таблица")
    assert rules.dedupe([author, other])[0]["note"].endswith("Таблица")


@pytest.mark.parametrize("op", [None, {}, {"old": "а", "new": "б", "start": True}])
def test_invalid_edit_never_applied(op):
    assert edits.apply("аа", [op]) is None


def test_inconsistent_markers_and_source():
    f = dict(finding(), good="новый … длинный")
    assert edits.plan(f) == []
    f.update(source_quote="несовпадающий текст")
    assert edits.for_export(f) == (f["src"], [])
    assert f["fix"] in edits.explanation(f)
    f.update(bad="нет такого")
    item, = indesign.items([f, dict(f, bad="—")])
    assert not item["fix"] and not item["pre"] and not item["post"]


def test_overlapping_edits_require_unambiguous_merge():
    left = finding()
    right = finding(good="другой")
    assert edits.combine(left, left) == edits.plan(left)
    assert edits.combine(left, right) == []
