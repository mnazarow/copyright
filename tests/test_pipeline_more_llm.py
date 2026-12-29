"""Протоколы языковых моделей. Работаем только с локально заданными наборами ответов."""
import json
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app import core
from app.pipeline import llm
from app.pipeline.common import Cancelled

OLLAMA = {"ai_provider": "ollama", "ai_model": "demo"}


@pytest.fixture(autouse=True)
def offline_configuration(monkeypatch):
    monkeypatch.delenv("KORREKTOR_AI_KEY", raising=False)
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)


@pytest.mark.parametrize("custom,expected", [
    ("моя инструкция".encode(), "моя инструкция"), (b" \n", "5.10"), (b"\xff", "5.10"), (None, "5.10"),
])
def test_master_prompt_falls_back_to_latest_version(custom, expected, monkeypatch, tmp_path):
    for version in ("5.8", "5.10", "5.9"):
        (tmp_path / f"v{version}.md").write_text(version)
    path = tmp_path / "custom_prompt.md"
    if custom is not None:
        path.write_bytes(custom)
    else:
        path.mkdir()
    monkeypatch.setattr(core, "CUSTOM_PROMPT", str(path))
    monkeypatch.setattr(llm, "PROMPT_DIR", str(tmp_path))
    assert llm.master_prompt() == expected


def test_headers_and_empty_page():
    text = llm.pages_body([{"pdf_page": 1, "lines": []},
                           {"pdf_page": 2, "head": ["Том 2", "Насос"], "lines": [{"text": "Текст"}], "foot": ["2"]}])
    assert text == "=== Страница 2 ===\n[верхний колонтитул] Том 2 / Насос\nТекст\n[нижний колонтитул] 2"


def test_unknown_provider_and_authentication():
    assert llm.endpoint({"ai_provider": "нет"}) == ""
    for provider in ("нет", "anthropic"):
        with pytest.raises(llm.AIError) as fail:
            llm._payload({"ai_provider": provider}, "", "")
        assert fail.value.kind == "config"


@pytest.mark.parametrize("provider", ["anthropic", "openai", "ollama"])
def test_adaptation_flags_change_body_only_once(provider):
    st = {"ai_provider": provider, "ai_api_key": "demo", "ai_context": 16384,
          "ai_max_tokens": 2000, "ai_keep_alive": 0}
    ctx = {}
    flags = ["temperature", "stream"] + (["cache_control"] if provider == "anthropic" else [])
    for field in flags:
        error = llm.AIError(f"unsupported: {field}", "badrequest")
        assert llm._adapt(error, st, ctx)
        assert not llm._adapt(error, st, ctx)
    _, body = llm._payload(st, "Правила", "Текст", ctx)
    assert body["stream"] is False and "temperature" not in body
    if provider == "anthropic":
        assert "cache_control" not in body["system"][0]
    if provider == "ollama":
        assert body["options"] == {"num_ctx": 16384, "num_predict": 2000}
        assert body["keep_alive"] == 0


@pytest.mark.parametrize("status,provider,kind", [
    (404, "ollama", "notfound"), (404, "openai", "notfound"), (405, "ollama", "config"),
    (503, "anthropic", "server"), (429, "openai", "ratelimit"),
])
def test_status_hint_and_bad_retry_header(status, provider, kind):
    e = llm._http_error(status, b'{"detail":"reason"}', {"retry-after": "none"}, {"ai_provider": provider})
    assert e.kind == kind and e.status == status and e.wait is None
    assert ("ollama pull" in str(e)) == (status == 404 and provider == "ollama")
    assert llm._limit("no limit") is None


def read(provider, data, ctype="application/json", abort=False):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    response = httpx.Response(200, content=raw, headers={"Content-Type": ctype})
    acc = {"first": None, "usage": {}, "parts": [], "chars": 0, "abort": abort}
    llm._read_stream({"ai_provider": provider}, response, acc)
    return acc


@pytest.mark.parametrize("provider,packet", [
    ("openai", {"choices": [{"message": {"content": "слово"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4}}),
    ("anthropic", {"content": [{"text": "сло"}, {"text": "во"}], "stop_reason": "stop",
                   "usage": {"input_tokens": 8, "output_tokens": 4}}),
])
def test_non_stream_answer(provider, packet):
    acc = read(provider, packet)
    assert acc["parts"] == ["слово"] and acc["finish"] == "stop"
    assert acc["usage"] == {"input_tokens": 8, "output_tokens": 4}


@pytest.mark.parametrize("provider,packet,ctype,kind", [
    ("openai", b"{", "application/json", "format"),
    ("openai", {"error": {"message": "model not found"}}, "application/json", "notfound"),
    ("openai", {"error": {"message": "internal error"}}, "application/json", "server"),
    ("ollama", b'{"error":"out of memory"}', "application/x-ndjson", "memory"),
    ("anthropic", b'data: {"type":"error","error":"overload"}', "text/event-stream", "server"),
    ("anthropic", {"content": [{"text": "test"}], "usage": "oops"}, "application/json", "format"),
    ("openai", {"choices": [{"text": "test"}], "usage": {"prompt_tokens": -1}}, "application/json", "format"),
])
def test_error_packets(provider, packet, ctype, kind):
    with pytest.raises(llm.AIError) as fail:
        read(provider, packet, ctype)
    assert fail.value.kind == kind


@pytest.mark.parametrize("wire,provider,ctype", [
    (b'data: {garbage\ndata: {"choices":[{"text":"[]"}]}\n', "openai", "text/event-stream"),
    (b'data: []\ndata: {"choices":[{"text":"[]"}]}\n', "openai", "text/event-stream"),
    (b'broken\n{"response":"[]","done":true}\n', "ollama", "application/x-ndjson"),
])
def test_invalid_data_packet_cannot_silently_become_a_clean_report(wire, provider, ctype):
    with pytest.raises(llm.AIError) as fail:
        read(provider, wire, ctype)
    assert fail.value.kind == "format" and fail.value.retry


def test_sse_metadata_usage_and_heartbeats():
    wire = (b': ping\nevent: message\ndata: \ndata: {"choices":[{"text":"ok"}]}\n\n'
            b'data: {"usage":{"prompt_tokens":90, "completion_tokens":1}}\ndata: [DONE]\n')
    acc = read("openai", wire, "text/event-stream")
    assert acc["parts"] == ["ok"]
    assert acc["usage"] == {"input_tokens": 90, "output_tokens": 1}
    acc = read("anthropic", b'data: {"type":"ping"}\n', "text/event-stream")
    assert not acc["parts"]


def test_cancelled_and_oversized_answers(monkeypatch):
    with pytest.raises(llm.AIError) as fail:
        read("openai", b'data: [DONE]', "text/event-stream", abort=True)
    assert fail.value.kind == "cancelled"
    monkeypatch.setattr(llm, "MAX_BODY", 4)
    with pytest.raises(llm.AIError, match="больше"):
        read("openai", b"12345")


def test_cleanup_closed_cyclic_and_incompatible_connections(monkeypatch):
    a, b = socket.socketpair()
    try:
        a.close()
        transport = SimpleNamespace(_connections=[a, a, b])
        transport._connection = transport
        assert llm._socks(transport) == [a, b]
        llm._kill(transport)
        monkeypatch.setattr(llm, "_socks", Mock(side_effect=RuntimeError))
        llm._kill(transport)
    finally:
        a.close()
        b.close()


def test_model_list_unavailable_and_incomplete(monkeypatch):
    monkeypatch.setattr(httpx, "get", Mock(side_effect=httpx.ConnectError("нет сети")))
    assert not llm.ollama_models(OLLAMA)
    tags = {"models": [{"name": None}, {"model": "demo:small"}, {"name": 123}, "unknown"]}
    monkeypatch.setattr(httpx, "get", Mock(return_value=httpx.Response(200, json=tags)))
    assert llm.ollama_models(OLLAMA) == ["demo:small"]
    monkeypatch.setattr(httpx, "post", Mock(return_value=httpx.Response(404)))
    with pytest.raises(llm.AIError, match="есть похожие: demo:small"):
        llm.ollama_info(OLLAMA)


@pytest.mark.parametrize("reply,kind", [
    (httpx.ConnectError("сеть"), "network"),
    (httpx.Response(500, text="не готов"), "server"),
    (httpx.Response(200, text="html"), "config"),
    (httpx.Response(200, json=[]), "config"),
    (httpx.Response(200, json={"details": "неверно"}), "config"),
    (httpx.Response(200, json={"model_info": [1]}), "config"),
    (httpx.Response(200, json={"parameters": {1: "строка"}}), "config"),
])
def test_invalid_ollama_info(reply, kind, monkeypatch):
    post = Mock(side_effect=[reply])
    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(llm.AIError, match="Модель"):
        llm.ollama_info({})
    post.assert_not_called()
    with pytest.raises(llm.AIError) as fail:
        llm.ollama_info(OLLAMA)
    assert fail.value.kind == kind


def test_ollama_context_ignores_boolean_and_negative_values(monkeypatch):
    reply = {"model_info": {"fake.context_length": True, "wrong.context_length": -1, "real.context_length": 8192},
             "parameters": "num_ctx 4096"}
    monkeypatch.setattr(httpx, "post", Mock(return_value=httpx.Response(200, json=reply)))
    info = llm.ollama_info(OLLAMA)
    assert (info["context"], info["modelfile_ctx"]) == (8192, 4096)


def test_ollama_memory_state(monkeypatch):
    ps = {"models": [{"name": "other"}, {"model": "demo:latest", "size": 1024, "size_vram": 512}]}
    reply = httpx.Response(200, json=ps, request=httpx.Request("GET", "https://example.invalid"))
    monkeypatch.setattr(httpx, "get", Mock(return_value=reply))
    stats = llm.ollama_ps(OLLAMA)
    assert stats["share"] == .5 and "50%" in llm._vram_text(stats)
    assert llm._vram_text({"size": 2**30}) == " (1,0 ГБ)"
    assert not llm._vram_text(None)
    ctx = {}
    assert "в памяти" in llm._ollama_state(OLLAMA, ctx)
    assert "загружается" in llm._ollama_state({"ai_model": "нет"}, ctx)
    fail = Mock(side_effect=RuntimeError)
    monkeypatch.setattr(httpx, "get", fail)
    assert llm._ollama_state(OLLAMA, ctx) == llm._ollama_state(OLLAMA, ctx) == ""
    fail.assert_called_once()


@pytest.mark.parametrize("result,kind,text", [
    (httpx.ConnectError("сеть"), "network", ""),
    (httpx.ReadTimeout("медленно"), None, "не удалась"),
    (httpx.Response(503), None, "предварительная загрузка"),
    (httpx.Response(200), None, "загружена"),
])
def test_model_preload_without_ps(monkeypatch, result, kind, text):
    client = Mock(post=Mock(side_effect=[result]))
    from contextlib import nullcontext
    monkeypatch.setattr(httpx, "Client", lambda **kw: nullcontext(client))
    monkeypatch.setattr(llm, "ollama_ps", Mock(side_effect=OSError))
    logs = []
    error = llm._ollama_load(OLLAMA, {}, logs.append)
    assert (error.kind if error else None) == kind
    assert text in logs[-1]


@pytest.mark.parametrize("stop,callback", [(True, False), (False, False), (False, True)])
def test_preload_cancellation_heartbeat_and_timeout(monkeypatch, stop, callback):
    # Зависшая загрузка. Время проходит скачками, обработчик не обращается к сети.
    progress = Mock(side_effect=OSError)
    worker = Mock()
    event = Mock(wait=Mock(return_value=False))
    monkeypatch.setattr(llm, "threading", SimpleNamespace(Thread=Mock(return_value=worker), Event=lambda: event))
    monkeypatch.setattr(llm, "time", Mock(time=Mock(side_effect=[0, 1, 16, 1000])))
    monkeypatch.setattr(llm, "ollama_ps", Mock(return_value=None))
    close = Mock()
    monkeypatch.setattr(llm, "_kill", close)
    logs = []
    if stop:
        with pytest.raises(Cancelled):
            llm._ollama_load(OLLAMA, {}, logs.append, should_stop=lambda: True)
        assert event.wait.call_count == 1
    else:
        assert llm._ollama_load(OLLAMA, {}, logs.append, status=progress if callback else None) is None
        assert "не загрузилась" in logs[-1] and "16 с" in logs[-2]
        assert progress.called == callback
    worker.start.assert_called_once()
    close.assert_called_once()


def test_offline_mode_counts_real_characters(monkeypatch):
    monkeypatch.setenv("KORREKTOR_AI_MOCK", "1")
    result = llm.request({}, "", "Текст")
    assert json.loads(result["text"]) == {"findings": []}
    assert result["chars"] == len(result["text"])


def test_request_can_use_fourth_parameter_change(monkeypatch):
    trial = Mock(side_effect=[
        llm.AIError("temperature", "badrequest"), llm.AIError("stream", "badrequest"),
        llm.AIError("cache_control", "badrequest"), llm.AIError("лимит", "maxtokens", limit=1200),
        {"text": "готово"}])
    monkeypatch.setattr(llm, "_request_once", trial)
    ctx = {}
    assert llm.request({"ai_provider": "anthropic"}, "", "", ctx=ctx)["text"] == "готово"
    assert ctx["max_tokens"] == 1200 and ctx["compat"] == {"no_stream", "no_temperature", "no_cache"}


def test_request_does_not_loop_on_repeated_reductions(monkeypatch):
    trial = Mock(side_effect=[llm.AIError("лимит", "maxtokens", limit=n) for n in range(1000, 0, -100)])
    monkeypatch.setattr(llm, "_request_once", trial)
    with pytest.raises(llm.AIError, match="после подстройки"):
        llm.request({"ai_provider": "openai"}, "", "")
    assert trial.call_count <= 5
