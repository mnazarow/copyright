"""Проверки протокола модели без сети. Каждый ответ и исключение задает сам тест."""
import json
from types import SimpleNamespace

import pytest
from conftest import make_pdf
from test_pipeline_regressions import _process, _rules

from app.pipeline import llm
from app.pipeline.common import AUTHOR, Cancelled, PageIndex

TEXT = "Насосы подаёт воду."
FIX = "Насосы подают воду."


def finding(**overrides):
    return {"page": 1, "type": "Грамматика", "src": TEXT, "fix": FIX,
            "bad": "подаёт", "good": "подают", **overrides}


def document(*texts):
    return {"lines": [{"pdf_page": n, "lines": [{"text": text}] if text else []}
                      for n, text in enumerate(texts, 1)]}


def response(items=(), *, finish="stop", text=None):
    if text is None:
        text = json.dumps({"findings": list(items)}, ensure_ascii=False)
    return {"text": text, "finish": finish, "chars": len(text), "seconds": 0.5}


@pytest.fixture
def model(monkeypatch):
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)
    replies, calls = [], []

    def request(st, system, user, *args, **kw):
        calls.append(user)
        if not replies:
            pytest.fail("Лишний запрос к модели")
        item = replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(llm, "request", request)
    monkeypatch.setattr(llm, "_sleep", lambda *_: None)
    monkeypatch.setattr(llm, "master_prompt", lambda: "Проверить документ")
    return replies, calls


def process(dump, **options):
    report = {}
    st = {"ai_provider": "openai", "ai_parallel": 1, "ai_retries": 0, **options}
    findings = llm.run(dump, PageIndex(dump), st, "", lambda _: None, report=report)
    return findings, report


@pytest.mark.parametrize("value", [True, False, 1.5, 0, -1, "0", None, [], {}, "1/2", "1_0"])
def test_invalid_page_cannot_turn_into_a_real_page(value):
    drops = []
    assert not llm.validate([finding(page=value)], PageIndex(document(TEXT)), {}, print, drops)
    assert len(drops) == 1


@pytest.mark.parametrize("field,value", [
    ("src", ["Насосы"]), ("type", None), ("note", ["Обоснование"]), ("bad", 42), ("good", True),
    ("fix", {"correct": FIX}), ("clause", 2.1), ("note", "\ud800"), ("good", "\x00"),
])
def test_wrong_field_does_not_leak_python_representation_into_report(model, field, value):
    model[0].append(response([finding(), finding(**{field: value})]))
    rows, report = process(document(TEXT))
    assert len(rows) == 1 and report["accepted"] == report["dropped"] == 1
    assert report["failed"][0]["kind"] == "format" and "стр. 1" in llm.not_checked(report)


@pytest.mark.parametrize("value", ["", None, "—", "-", TEXT])
def test_no_proposed_correction_requires_author(value):
    item = finding(fix=value, note=None, clause=None)
    result, = llm.validate([item], PageIndex(document(TEXT)), {}, print)
    assert (result["type"], result["fix"], result["good"]) == (AUTHOR, "—", "—")
    assert result["note"] == "Замечание языковой модели." and result["clause"] == "текст"


@pytest.mark.parametrize("value", [None, "", "иная строка"])
def test_empty_highlights_use_real_text(value):
    item = finding(page="1", bad=value, good=value)
    result, = llm.validate([item], PageIndex(document(TEXT)), {}, print)
    assert result["bad"] == result["src"] == "Насосы подает воду."
    assert result["good"] == result["fix"] == FIX and result["source_quote"] == TEXT


@pytest.mark.parametrize("mode", ["flag", "fix_page", "drop"])
def test_quote_on_another_page(mode):
    idx = PageIndex(document("Введение", TEXT.replace(" ", "\u202f")))
    rows = llm.validate([finding()], idx, {"ai_quote_check": mode}, print)
    if mode == "drop":
        assert not rows
    else:
        row, = rows
        assert row["page"] == 2
        assert row["type"] == (AUTHOR if mode == "flag" else "Грамматика")
    assert not llm.validate([finding(src="Несуществующий текст")], idx, {"ai_quote_check": mode}, print)


@pytest.mark.parametrize("mode", ["flag", "fix_page", "drop"])
def test_no_finding_can_be_assigned_to_an_omitted_page(model, mode):
    model[0].append(response([finding(page=2)]))
    rows, report = process(document("Титул", TEXT), ai_max_pages=1, ai_quote_check=mode)
    assert not rows and report["dropped"] == 1 and report["ok"] == 0
    assert report["skipped"][0]["kind"] == "pages_limit"


def test_same_quote_in_two_requests_maps_to_the_right_chunk(model):
    model[0].extend([response([finding()]), response([finding()])])
    rows, report = process(document(TEXT, "", TEXT), ai_pages_per_request=3, ai_quote_check="fix_page")
    assert [r["page"] for r in rows] == [1, 3]
    assert report["ok"] == 2 and "стр. 2 (нет текста)" in llm.not_checked(report)


def test_empty_scan_headers_and_limit_not_sent(model):
    dump = document("", "", TEXT, "За пределами лимита")
    dump["lines"][0].update(big_image=True, foot=["Страница 1 из 4"])
    dump["lines"][1].update(head=["  "])
    model[0].append(response())
    _, report = process(dump, ai_max_pages=3)
    assert len(model[1]) == 1 and "=== Страница 3" in model[1][0]
    assert {(s["pages"], s["kind"]) for s in report["skipped"]} == {
        ("стр. 1–2", "empty"), ("стр. 4", "pages_limit")}


@pytest.mark.parametrize("as_list", [True, False])
def test_truncated_response_preserves_complete_escaped_unicode_and_punctuation(as_list):
    row = finding(note='Сохранить ,] и ,} и "кавычки" \\ 📏')
    text = ("[" if as_list else '{"findings":[') + json.dumps(row) + ', {"page": 2, "note": "…'
    rows, error = llm.parse_json(text)
    assert rows == [row] and "обрезан" in error


def test_json_repair_only_removes_trailing_commas_outside_strings():
    row = finding(note='Убрать ,} после "текста" и , ] перед скобкой.')
    raw = '{"findings":[' + json.dumps(row, ensure_ascii=False)[:-1] + ",},],}"
    assert llm.parse_json(raw) == ([row], None)
    assert llm.parse("Пример\n```json\n" + raw + "\n```") == [row]


def test_truncated_result_keeps_partial_findings_but_never_claims_success(model):
    model[0].append(response(text='{"findings":[' + json.dumps(finding()) + ', {"page":', finish="length"))
    rows, report = process(document(TEXT))
    assert len(rows) == 1 and report["ok"] == 0 and report["failed"][0]["kind"] == "maxtokens"


def test_format_retry_and_context_split(model):
    model[0].extend([llm.AIError("Не помещается", "context"), response(text="не JSON"),
                     response([finding()]), response([finding(page=2)])])
    rows, report = process(document(TEXT, TEXT), ai_retries=1)
    assert len(rows) == 2 and report["requests"] == 4 and report["splits"] == report["retries"] == 1
    assert report["chunks"] == report["ok"] == 2 and not llm.not_checked(report)


@pytest.mark.parametrize("kind,attempts", [("auth", 1), ("network", 3), ("timeout", 2)])
def test_fatal_or_repeated_failure_marks_every_remaining_page(model, kind, attempts):
    model[0].extend([llm.AIError("Сбой", kind)] * attempts)
    rows, report = process(document(*[TEXT] * 5), ai_pages_per_request=1)
    assert not rows and report["requests"] == len(report["failed"]) == attempts
    assert len(report["skipped"]) == 5 - attempts
    assert all(f"стр. {i} " in llm.not_checked(report) for i in range(1, 6))


def test_stop_is_not_reported_as_success_or_as_retry(model):
    model[0].append(llm.AIError("Остановка", "cancelled"))
    with pytest.raises(Cancelled):
        process(document(TEXT), ai_retries=2)
    assert len(model[1]) == 1


@pytest.mark.parametrize("chunks", [["12345\n"], ["abc", "de\r\n"], ["ok\n12345"]])
def test_line_limit_applies_even_with_newline(monkeypatch, chunks):
    monkeypatch.setattr(llm, "MAX_LINE", 4)
    with pytest.raises(llm.AIError):
        list(llm._lines(SimpleNamespace(iter_text=lambda: iter(chunks))))


@pytest.mark.parametrize("provider,packet", [
    ("openai", {"choices": [{"message": {"content": ["текст"]}}]}),
    ("anthropic", {"content": [{"text": None}]}),
    ("openai", []), ("openai", {"choices": [7]}),
])
def test_provider_data_format_error(provider, packet):
    body = json.dumps(packet).encode()
    resp = SimpleNamespace(headers={"content-type": "application/json"}, iter_bytes=lambda: iter([body]))
    acc = {"first": None, "parts": [], "chars": 0}
    with pytest.raises(llm.AIError) as exc:
        llm._read_stream({"ai_provider": provider}, resp, acc)
    assert exc.value.kind == "format" and exc.value.retry


def test_corrupt_unicode_cannot_break_real_report(tmp_path, model):
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=[TEXT])
    model[0].append(response([finding(note="\udfff"), finding()]))
    state = _process(tmp_path, _rules(mode="rules_ai", ai_provider="openai", ai_retries=0))
    assert state["verify"]["ok"] and state["coverage"]["partial"]
    assert state["ai"]["dropped"] == 1 and state["ai"]["accepted"] == 1
    assert len([f for f in state["findings"] if f["rule"] == "ai"]) == 1


@pytest.mark.parametrize("finish", ["content_filter", "refusal"])
def test_refusal_with_empty_findings_is_incomplete(model, finish):
    model[0].append(response(finish=finish))
    rows, report = process(document(TEXT))
    assert not rows and not report["ok"]
    assert report["failed"][0]["kind"] == "refused" and "стр. 1" in llm.not_checked(report)


@pytest.mark.parametrize("finish", ["length", "max_tokens"])
def test_unsalvageable_truncation_reports_the_token_limit(model, finish):
    model[0].append(response(text='{"findings":[{"page":', finish=finish))
    rows, report = process(document(TEXT))
    assert not rows and not report["ok"]
    assert report["failed"][0]["kind"] == "maxtokens" and "лимит ответа" in llm.not_checked(report)


def test_missing_bad_fragment_and_null_fix_are_safe_for_docx(model):
    model[0].append(response([finding(fix=None, bad=None, good=None)]))
    rows, _ = process(document(TEXT))
    row, = rows
    assert row["type"] == AUTHOR and row["bad"] == row["fix"] == row["good"] == "—"


def test_cutoff_inside_braces_in_an_unfinished_string():
    row = finding(note='Кавычка " и слеш \\')
    text = '{"findings":[' + json.dumps(row) + ', {"page":2, "note":"ошибка в }'
    rows, error = llm.parse_json(text)
    assert rows == [row] and "обрезан" in error


@pytest.mark.parametrize("provider,wire", [
    ("ollama", b'{"response":"abc","done":true}\n'),
    ("openai", b'data: {"choices":[{"delta":{"content":"abc"}}]}\n\ndata: [DONE]\n'),
    ("anthropic", b'data: {"type":"content_block_delta","delta":{"text":"abc"}}\n'),
])
def test_stream_across_arbitrary_packet_boundaries(provider, wire):
    resp = SimpleNamespace(headers={}, iter_text=lambda: iter(wire.decode()))
    acc = {"first": None, "parts": [], "chars": 0}
    llm._read_stream({"ai_provider": provider}, resp, acc)
    assert acc["chars"] == 3 and acc["parts"] == ["abc"]
