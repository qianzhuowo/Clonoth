"""How a provider turns the end of a reply into ok / failure (providers/gemini.py, providers/openai.py).

Streams and JSON bodies are canned on an httpx.MockTransport; no network.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from providers.failure import classify
from providers.gemini import GeminiProvider
from providers.gemini_malformed import calls_from_finish_message
from providers.openai import OpenAIProvider

TOOLS = [{"type": "function", "function": {"name": "lookup", "description": "d",
                                            "parameters": {"type": "object", "properties": {}}}}]
MSGS = [{"role": "user", "content": "hi"}]


def _sse(*events: dict) -> bytes:
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


class _BrokenStream(httpx.AsyncByteStream):
    def __init__(self, head: bytes):
        self.head = head

    async def __aiter__(self):
        yield self.head
        raise httpx.ReadError("connection reset")


def _gemini(body, *, stream=True, tools=None):
    async def main():
        def handler(request: httpx.Request) -> httpx.Response:
            if isinstance(body, httpx.AsyncByteStream):
                return httpx.Response(200, stream=body)
            if isinstance(body, bytes):
                return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            p = GeminiProvider(http=http, api_key="k", base_url="http://gem.invalid", model="m")
            if stream:
                return await p.chat_stream(messages=MSGS, tools=tools)
            return await p.chat(messages=MSGS, tools=tools)
    return asyncio.run(main())


def _cand(text=None, reason=None, message=None, parts=None):
    cand: dict = {"content": {"role": "model", "parts": parts if parts is not None else
                              ([{"text": text}] if text else [])}}
    if reason:
        cand["finishReason"] = reason
    if message:
        cand["finishMessage"] = message
    return {"candidates": [cand]}


# ── Gemini finishReason ─────────────────────────────────────────────


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("reason", ["SAFETY", "PROHIBITED_CONTENT", "RECITATION"])
def test_gemini_filtered_reply_fails_as_content_policy(stream, reason):
    body = _sse(_cand("par", None), _cand(None, reason)) if stream else _cand("par", reason)
    resp = _gemini(body, stream=stream)
    assert not resp.ok
    assert resp.provider_meta["failure_kind"] == "content_policy"
    assert classify(resp).try_next and not classify(resp).retry_same


def test_gemini_stream_prompt_block_fails_as_content_policy():
    resp = _gemini(_sse({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}))
    assert not resp.ok and classify(resp).kind == "content_policy"


@pytest.mark.parametrize("stream", [True, False])
def test_gemini_native_malformed_call_fails_as_upstream(stream):
    msg = "Malformed function call: call:lookup{q:1"
    body = _sse(_cand(None, "MALFORMED_FUNCTION_CALL", msg)) if stream else _cand(None, "MALFORMED_FUNCTION_CALL", msg)
    resp = _gemini(body, stream=stream, tools=TOOLS)
    assert not resp.ok
    assert classify(resp).kind == "upstream" and classify(resp).retry_same


@pytest.mark.parametrize("stream", [True, False])
def test_gemini_max_tokens_with_content_is_ok_and_recorded(stream):
    body = _sse(_cand("half a"), _cand(" reply", "MAX_TOKENS")) if stream else _cand("half a reply", "MAX_TOKENS")
    resp = _gemini(body, stream=stream)
    assert resp.ok and resp.text == "half a reply"
    assert resp.provider_meta["finish_reason"] == "MAX_TOKENS"


def test_gemini_unknown_reason_without_content_is_bad_response():
    resp = _gemini(_sse(_cand(None, "OTHER")))
    assert not resp.ok and classify(resp).kind == "bad_response"


def test_gemini_stop_is_ok():
    resp = _gemini(_sse(_cand("hello"), _cand("", "STOP")))
    assert resp.ok and resp.text == "hello" and "finish_reason" not in resp.provider_meta


def test_gemini_stream_cut_midway_is_a_transport_failure_keeping_text():
    resp = _gemini(_BrokenStream(_sse(_cand("partial "))))
    assert not resp.ok
    assert resp.text == "partial "
    assert classify(resp).kind == "connection"


def test_gemini_json_array_body_still_parses():
    # Vertex without alt=sse: a JSON array, no SSE events; the raw body is only kept for this.
    body = json.dumps([_cand("a"), _cand("b", "STOP")]).encode()
    resp = _gemini(body)
    assert resp.ok and resp.text == "ab"

# ── Gemini MALFORMED_FUNCTION_CALL in text tool mode ────────────────

_SAMPLES = json.loads((Path(__file__).parent / "data" / "gemini_malformed_finish_messages.json").read_text("utf-8"))


@pytest.mark.parametrize("message,expected", _SAMPLES["readable"])
def test_malformed_finish_message_calls_are_read(message, expected):
    assert [list(c) for c in calls_from_finish_message(message)] == expected


@pytest.mark.parametrize("message", _SAMPLES["unreadable"] + [None])
def test_unreadable_malformed_finish_message_gives_no_calls(message):
    assert calls_from_finish_message(message) == []


def _gemini_deltas(body, *, tools=None):
    deltas: list[dict] = []

    async def main():
        async def on_tool_delta(event):
            deltas.append(event)

        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=body))) as http:
            p = GeminiProvider(http=http, api_key="k", base_url="http://gem.invalid", model="m")
            return await p.chat_stream(messages=MSGS, tools=tools, on_tool_delta=on_tool_delta)
    return asyncio.run(main()), deltas


_MALFORMED = "Malformed function call: call:lookup{q:\"x\"}"


@pytest.mark.parametrize("stream", [True, False])
def test_text_mode_recovers_the_call_after_native_ones(stream):
    native = [{"functionCall": {"name": "first", "args": {}}}]
    cand = _cand(None, "MALFORMED_FUNCTION_CALL", _MALFORMED, parts=native)
    if stream:
        resp, deltas = _gemini_deltas(_sse(cand))
        assert [(d["event"], d["index"]) for d in deltas] == [
            ("tool_call_start", 0), ("tool_call_args_delta", 0), ("tool_call_done", 0),
            ("tool_call_start", 1), ("tool_call_args_delta", 1), ("tool_call_done", 1)]
    else:
        resp = _gemini(cand, stream=False)
    assert resp.ok
    assert [(c.id, c.name, c.arguments) for c in resp.tool_calls] == [
        ("call_1", "first", {}), ("call_2", "lookup", {"q": "x"})]
    assert resp.provider_meta["recovered_from"] == "malformed_function_call"
    assert "raw_parts" not in resp.provider_meta


@pytest.mark.parametrize("cand", [
    _cand(None, "MALFORMED_FUNCTION_CALL", "Malformed function call: Failed to parse function call"),
    _cand("<<<TOOL_CALL>>>\n{\"name\": \"lookup\", \"argu", "MALFORMED_FUNCTION_CALL", _MALFORMED),
    _cand(None, "MALFORMED_FUNCTION_CALL"),
])
def test_text_mode_unrecoverable_malformed_fails(cand):
    resp = _gemini(_sse(cand))
    assert not resp.ok and not resp.tool_calls and classify(resp).kind == "upstream"


# ── OpenAI stream end ───────────────────────────────────────────────


def _oa_text(t, finish=None):
    choice = {"delta": {"content": t}}
    if finish:
        choice["finish_reason"] = finish
    return {"choices": [choice]}


def _oa_call(args: str, *, idx=0, name="lookup", cid="c1"):
    return {"choices": [{"delta": {"tool_calls": [
        {"index": idx, "id": cid, "function": {"name": name, "arguments": args}}]}}]}


_DONE = b"data: [DONE]\n\n"
_RELAY_MALFORMED = {"error": {"message": "MALFORMED_RESPONSE: upstream ended the turn", "code": 500}}


def _openai(body: bytes):
    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}))) as http:
            p = OpenAIProvider(http=http, api_key="sk-test", base_url="http://llm.invalid/v1", model="m")
            return await p.chat_stream(messages=MSGS)
    return asyncio.run(main())


@pytest.mark.parametrize("body", [
    _sse(_oa_text("hi")) + _DONE,
    _sse(_oa_text("hi"), _oa_text("", "stop")),
])
def test_openai_stream_with_done_or_finish_reason_is_ok(body):
    resp = _openai(body)
    assert resp.ok and resp.text == "hi"


def test_openai_stream_closed_without_done_or_finish_reason_fails_502():
    resp = _openai(_sse(_oa_text("half")))
    assert not resp.ok and resp.status_code == 502 and resp.text == "half"
    assert classify(resp).kind == "upstream"


@pytest.mark.parametrize("body", [
    _sse(_oa_call('{"q": "x"}'), _RELAY_MALFORMED),
    _sse(_oa_text('<<<TOOL_CALL>>>\n{"name": "lookup", "arguments": {"q": "x"}}\n<<<END_TOOL_CALL>>>\n'),
         _RELAY_MALFORMED),
])
def test_openai_relay_malformed_with_complete_calls_is_accepted(body):
    resp = _openai(body)
    assert resp.ok
    assert resp.provider_meta["recovered_from"] == "malformed_stream"


@pytest.mark.parametrize("body", [
    _sse(_oa_call('{"q": "x"'), _RELAY_MALFORMED),                       # arguments cut off
    _sse(_oa_call('{"q": "x"}{"q": "y"}'), _RELAY_MALFORMED),            # only parses leniently
    _sse(_oa_text('<<<TOOL_CALL>>>\n{"name": "lookup", "argu'), _RELAY_MALFORMED),
    _sse(_oa_text('<<<TOOL_CALL>>>\n{"name": "lookup", "arguments": {}}\n<<<END_TOOL_CALL>>> and more'),
         _RELAY_MALFORMED),
    _sse(_oa_text("plain words"), _RELAY_MALFORMED),                      # no call at all
])
def test_openai_relay_malformed_with_incomplete_calls_fails(body):
    resp = _openai(body)
    assert not resp.ok
