"""Ошибки транспорта, ожидание, очередность ответов и полнота диагностики модели."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_model_responses import TEXT, document, finding, response

from app.pipeline import llm
from app.pipeline.common import Cancelled, PageIndex

ST = {"ai_provider": "openai", "ai_retries": 0}


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)
    monkeypatch.setattr(llm, "master_prompt", lambda: "Проверка")
    monkeypatch.setattr(httpx, "Client", Mock(side_effect=AssertionError("Нет тестового транспорта")))


@pytest.mark.parametrize("exc, kind", [
    (httpx.ReadTimeout("timeout"), "timeout"),
    (httpx.WriteError("write"), "network"),
    (httpx.RemoteProtocolError("socket"), "network"),
    (httpx.InvalidURL("url"), "config"),
    (ValueError("bad packet"), "format"),
    (MemoryError(), "other"),
    (RuntimeError("bug"), "other"),
])
def test_transport_failures(monkeypatch, exc, kind):
    monkeypatch.setattr(httpx, "Client", Mock(side_effect=exc))
    with pytest.raises(llm.AIError) as err:
        llm._request_once(ST, "s", "u", print, None, None, "1", {"compat": {"no_stream"}})
    assert err.value.kind == kind
    assert err.value.retry == (kind != "config")


def test_call_without_provider_and_with_stub(monkeypatch):
    with pytest.raises(llm.AIError, match="не выбран"):
        llm._request_once({}, "", "", print, None, None, "part", {})
    monkeypatch.setenv("KORREKTOR_AI_MOCK", "1")
    assert llm.parse_json(llm.call({}, "s", "u")) == ([], None)
    resp = SimpleNamespace(iter_bytes=lambda: iter([b"123", b"45", b"6"]))
    assert llm._read_capped(resp, 4) == b"1234"


@pytest.mark.parametrize("provider, delay, kind, expected", [
    ("ollama", 12, "waiting", "Ollama читает"),
    ("openai", 12, "waiting", "сервер принял"),
    ("ollama", 300, "waiting", "Локальной модели"),
    ("openai", 12, "stream", "модель пишет ответ"),
    ("openai", 901, "stream", "15 мин"),
])
def test_first_byte_and_hard_timeout(monkeypatch, provider, delay, kind, expected):
    # Первый такт проходит до очередной записи в журнал. На втором проверяем
    # ограничение времени либо промежуточное состояние, после чего отменяем запрос.
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(llm, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(llm, "_ollama_state", lambda *a: "")
    started, resume, done = (llm.threading.Event() for _ in range(3))
    real_thread = llm.threading.Thread
    client = Mock()
    client.stream.return_value.__enter__ = Mock(return_value=SimpleNamespace(status_code=200))
    client.stream.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(httpx, "Client", lambda **kw: nullcontext(client))

    class Tick:
        def set(self):
            done.set()

        def wait(self, timeout):
            assert started.wait(3), "Не подключились к тестовому потоку"
            clock.now += next(steps)
            return False

    def hold(_st, _resp, acc):
        if kind == "stream":
            acc.update(first=clock.now, last=clock.now, chars=12)
        started.set()
        resume.wait(5)

    steps = iter([1, delay - 1, 1])
    monkeypatch.setattr(llm, "_read_stream", hold)
    monkeypatch.setattr(llm, "threading", SimpleNamespace(Thread=real_thread, Event=Tick))
    killed = Mock()
    monkeypatch.setattr(llm, "_kill", killed)
    messages = []
    try:
        with pytest.raises(llm.AIError) as err:
            llm._request_once(dict(ST, ai_provider=provider, ai_heartbeat=2, ai_stall_timeout=1200),
                              "s", "u", messages.append, Mock(side_effect=RuntimeError("нет панели")),
                              lambda: clock.now > 1000 + delay, "1", {})
        assert err.value.kind == ("timeout" if delay > 240 else "cancelled")
        assert expected in " ".join(messages + [str(err.value)])
        killed.assert_called_once_with(client)
    finally:
        resume.set()
        assert done.wait(3)


@pytest.mark.parametrize("text,fragment", [
    (" ```json\n``` ", "пустой"),
    ('{"data":[]}', "нет поля"),
    ('[123, {}, {"oops":', "не удалось"),
    ('[{bad}, {"page":', "не удалось"),
])
def test_malformed_or_truncated(text, fragment):
    items, error = llm.parse_json(text)
    assert not items and fragment in error


def test_reject_invalid_findings():
    drops = []
    assert llm.validate([None, finding(src="  ")], PageIndex(document(TEXT)), {}, print, drops) == []
    assert drops == ["элемент ответа — не объект", "пустая цитата"]


def make_run(stop=None, **settings):
    return llm._Run({**ST, **settings}, print, None, stop, 1, {})


def test_cancel_backoff_and_empty_page():
    r = make_run(lambda: True)
    with pytest.raises(Cancelled):
        r.stop_reason()
    with pytest.raises(Cancelled):
        llm._sleep(r, 10)
    assert not llm._chunk(r, "", document("")["lines"], None, "1")
    assert r.report["skipped"][0]["kind"] == "empty"
    assert r.report["requests"] == 0


@pytest.mark.parametrize("kind", ["auth", "network"])
def test_parallel_failures_keep_first_reason(monkeypatch, kind):
    r = make_run()
    r.net_fail = 2

    def send(*args, **kw):
        # Другая часть уже завершилась с ошибкой в процессе этого запроса.
        assert r.set_fatal("первая", "config")
        raise llm.AIError("вторая", kind)

    monkeypatch.setattr(llm, "request", send)
    assert not llm._chunk(r, "", document(TEXT)["lines"], None, "2")
    assert r.fatal == "первая" and r.report["failed"][0]["kind"] == kind


def test_partial_reply_is_retried_in_smaller_parts(monkeypatch):
    responses = [response(text='{"findings":[{}, {"page":'), response([finding()]), response()]
    send = Mock(side_effect=responses)
    monkeypatch.setattr(llm, "request", send)
    dump = document(TEXT, "Другая страница")
    report = {}
    out = llm.run(dump, PageIndex(dump), ST, "", print, report=report)
    assert len(out) == 1 and out[0]["page"] == 1
    assert (report["requests"], report["splits"], report["ok"]) == (3, 1, 2)


def test_usage_warnings_and_dropped_count(monkeypatch):
    data = dict(response([{}] * 10), first=220, usage={"input_tokens": 995, "output_tokens": 10})
    monkeypatch.setattr(llm, "request", lambda *a, **kw: data)
    messages = []
    r = make_run(ai_retries=-1)
    r.ctx.update(num_ctx=1000)
    r.log = messages.append
    assert not llm._chunk(r, "", document(TEXT)["lines"], None, "1")
    assert r.report["requests"] == 1 and r.report["dropped"] == 10
    assert r.ctx["trunc_warned"] and r.ctx["slow_warned"]
    assert messages[-1].endswith("еще 2")


@pytest.mark.parametrize("context, info, expected", [
    (2048, llm.AIError("неизвестен", "format"), "не удалось узнать"),
    (4096, {"context": 2048, "name": "маленькая"}, "больше предела"),
    (1024, {"context": 4096, "name": "тест"}, "настройка"),
])
def test_ollama_context(monkeypatch, context, info, expected):
    monkeypatch.setattr(llm, "ollama_info", Mock(side_effect=[info]))
    messages, ctx, report = [], {}, {}
    assert llm._ollama_prepare({"ai_context": context}, "", [document(TEXT)["lines"]], ctx, messages.append, report) is None
    assert ctx["num_ctx"] == report["num_ctx"] == context
    assert expected in " ".join(messages)


def test_skip_rules_only_or_empty_input():
    report = {}
    assert not llm.run({}, None, {"mode": "rules"}, "", print, report=report)
    assert not report
    assert not llm.run(document(""), None, ST, "", print, report=report)
    assert report["requests"] == 0 and report["skipped"][0]["kind"] == "empty"


def test_unexpected_worker_error_and_cancel_progress(monkeypatch):
    monkeypatch.setattr(llm, "request", Mock(side_effect=RuntimeError("сломался адаптер")))
    report = {}
    llm.run(document(TEXT), None, ST, "", print, progress=Mock(side_effect=ValueError()), report=report)
    assert report["failed"][0]["kind"] == "other"
    assert "сломался адаптер" in report["failed"][0]["reason"]
    with pytest.raises(Cancelled):
        llm.run(document(TEXT), None, ST, "", print, progress=Mock(side_effect=Cancelled()))


@pytest.mark.parametrize("exc", [llm.AIError("истекло время", "timeout"), RuntimeError("ошибка")])
def test_diagnose_error(monkeypatch, exc):
    monkeypatch.setattr(llm, "request", Mock(side_effect=exc))
    ok, log = llm.diagnose(ST)
    assert not ok and str(exc) in log[-1]


def test_diagnose_non_streaming_and_adaptation(monkeypatch):
    def adapted(st, system, user, *a, ctx, **kw):
        ctx.update(compat={"no_stream"}, max_tokens=100)
        return dict(response(), first=200)

    monkeypatch.setattr(llm, "request", adapted)
    ok, log = llm.diagnose(ST, full=True)
    assert ok and "no_stream" in log[-1]
    assert any("близко" in item for item in log)


def test_diagnose_does_not_accept_partial_json(monkeypatch):
    monkeypatch.setattr(llm, "request", lambda *a, **kw: response(text='{"findings":[{}, {"page":'))
    ok, log = llm.diagnose(ST)
    assert not ok and "обрезан" in log[-1]


@pytest.mark.parametrize("finish", ["length", "max_tokens", "refusal", "content_filter"])
def test_diagnose_needs_a_completed_response(monkeypatch, finish):
    monkeypatch.setattr(llm, "request", lambda *a, **kw: response(finish=finish))
    ok, log = llm.diagnose(ST)
    assert not ok and finish in " ".join(log)
