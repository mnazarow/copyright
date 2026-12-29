"""Словари и грамматическая проверка. Ответы процессов и HTTP воспроизводятся локально."""
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from app.pipeline import autofix, edits, spell
from app.pipeline.common import AUTHOR, Cancelled, PageIndex


def index(*pages):
    return PageIndex({"lines": [{"pdf_page": n, "lines": [{"text": line} for line in lines]}
                                for n, lines in enumerate(pages, 1)]})


@pytest.fixture
def dictionary(monkeypatch):
    calls = []

    def run(args, **options):
        calls.append((args, options["input"].splitlines()))
        return SimpleNamespace(returncode=0, stdout=(
            "@ Hunspell\n& апечатка 5 0: опечатка, печатка, печать, осечка, строчка\n# гидроузел 0\n*\n"), stderr="")

    monkeypatch.setattr(spell, "hunspell_available", lambda: True)
    monkeypatch.setattr(spell, "subprocess", SimpleNamespace(run=run))
    return calls


@pytest.mark.parametrize("action", ["fix", "ask"])
def test_dictionary_keeps_occurrences_and_alternatives(dictionary, action):
    idx = index(["Первая апечатка, вторая апечатка", "Здесь гидроузел Москва"])
    hits = spell.hunspell(idx, {"hunspell_enabled": True, "hunspell_action": action, "hunspell_dict": "local"})
    assert [h["start"] for h in hits] == [7, 24]
    assert dictionary[0][0][-2:] == ["local", "-a"]
    assert dictionary[0][1].count("апечатка") == 1 and "Москва" not in dictionary[0][1]
    assert all("осечка" in h["note"] and "строчка" not in h["note"] for h in hits)
    if action == "fix":
        assert {h["good"] for h in hits} == {"опечатка"}
    else:
        assert all(h["type"] == AUTHOR and h["good"] is None for h in hits)


def test_dictionary_excludes_fragments_and_common_terms(dictionary):
    idx = index(["корпуса после пере-", "носа Москва обл.", "Здесь ёмкость, насосами",
                 "Есть апечатка, апечатка, апечатка"])
    assert not spell.hunspell(idx, {"hunspell_enabled": True, "whitelist": "емкость;насос"})
    assert {"корпуса", "пере", "носа", "Москва", "обл", "ёмкость", "насосами"}.isdisjoint(dictionary[0][1])


@pytest.mark.parametrize("mode", ["off", "missing", "timeout", "no_dictionary", "empty"])
def test_dictionary_unavailable(monkeypatch, mode):
    log = []
    monkeypatch.setattr(spell, "hunspell_available", lambda: mode != "missing")

    def run(*args, **kwargs):
        if mode == "timeout":
            raise subprocess.TimeoutExpired("hunspell", 120)
        assert mode in ("no_dictionary", "empty")
        return SimpleNamespace(returncode=int(mode == "no_dictionary"), stdout="", stderr="Нет словаря")

    monkeypatch.setattr(spell, "subprocess", SimpleNamespace(run=run))
    assert spell.hunspell(index(["Ошибка в документе"]), {"hunspell_enabled": mode != "off"}, log.append) == []
    assert bool(log) == (mode != "off")


@pytest.fixture
def language(monkeypatch):
    sent = []
    replies = []

    class Client:
        def __init__(self, timeout):
            assert timeout > 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            sent.append("closed")

        def post(self, url, data):
            sent.append((url, data))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(200, json=reply, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "Client", Client)
    return sent, replies


LT = {"lt_enabled": True, "lt_url": "http://localhost:8010/", "lt_picky": True, "lt_disabled_rules": "R1\n R2"}
TEXT = "Насос согласно паспорта установлен на полу."


def match(text, word="паспорта", replacement="паспорту"):
    def units(value):
        return len(value.encode("utf-16-le")) // 2

    return {"offset": units(text[:text.index(word)]), "length": units(word), "message": "Управление",
            "rule": {"id": "DATIVE", "category": {"id": "GRAMMAR"}},
            "replacements": [{"value": replacement}] if replacement else []}


@pytest.mark.parametrize("prefix", ["", "🔧 ", "⚙️ 🧰🔧 "])
def test_language_tool_character_offsets(language, prefix):
    sent, replies = language
    line = prefix + TEXT
    replies.append({"matches": [match(line)]})
    hit, = spell.languagetool(index(["Пример", "no cyrillic in this very long line", line]), LT)
    assert sent == [("http://localhost:8010/v2/check",
                     {"language": "ru-RU", "level": "picky", "disabledRules": "R1,R2", "text": line}), "closed"]
    assert (hit["bad"], hit["start"]) == ("паспорта", line.index("паспорта"))
    finding, = autofix.build_findings([hit], 5)[0]
    assert edits.apply(line, edits.plan(finding)) == prefix + TEXT.replace("паспорта", "паспорту")


def test_language_tool_preserves_completed_pages(language):
    sent, replies = language
    log = []
    replies.extend([{"matches": [match(TEXT, replacement=None),
                                  dict(match(TEXT), rule={"id": "MORFOLOGIK_RULE_RU_RU"})]},
                    httpx.ReadTimeout("timeout")])
    h, = spell.languagetool(index([TEXT], [TEXT], [TEXT]), LT, log.append)
    assert h["page"] == 1 and h["type"] == AUTHOR and h["good"] is None
    assert "стр. 2" in log[-1] and "ReadTimeout" in log[-1]
    assert len(sent) == 3 and sent[-1] == "closed"


@pytest.mark.parametrize("bad", [None, {}, {"offset": "1", "length": 2}, {"offset": -5, "length": 4},
                                 {"offset": 0, "length": 500}, {"offset": 0, "length": 1, "replacements": [None]},
                                 {"offset": 0, "length": 1, "rule": None}, {"offset": 1, "length": 3}])
def test_language_tool_skips_invalid_spans_without_losing_valid_ones(language, bad):
    _, replies = language
    line = "🔍 " + TEXT
    replies.append({"matches": [bad, match(line)]})
    h, = spell.languagetool(index([line]), LT)
    assert h["bad"] == "паспорта" and h["good"] == "паспорту"


def test_cancel_between_lines_of_a_large_page(language):
    sent, replies = language
    replies.extend([{"matches": []}] * 3)
    with pytest.raises(Cancelled):
        spell.languagetool(index([TEXT] * 3), LT, should_stop=lambda: bool(sent))
    assert len(sent) == 2 and sent[-1] == "closed"


def test_incomplete_dictionary_response(monkeypatch, dictionary):
    response = SimpleNamespace(returncode=0, stdout="&\n#\n& : ?\n& апечатка 1 0: опечатка\n", stderr="")
    monkeypatch.setattr(spell.subprocess, "run", lambda *a, **k: response)
    h, = spell.hunspell(index(["Найдена апечатка в слове"]), {"hunspell_enabled": True, "hunspell_action": "fix"})
    assert h["good"] == "опечатка"


@pytest.mark.parametrize("broken", [None, "error", {}])
def test_language_tool_broken_response_still_returns_first_result(language, broken):
    _, replies = language
    replies.extend([{"matches": [match(TEXT)]}, {"matches": broken}])
    log = []
    h, = spell.languagetool(index([TEXT], [TEXT]), LT, log.append)
    assert h["page"] == 1 and "стр. 2" in log[-1]
