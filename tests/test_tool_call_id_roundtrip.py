"""Tool call ids are provider-opaque: kept verbatim from receipt to replay on the
channel + model that produced them, normalized only for other channels
(llm_call.drop_foreign_reasoning). LiteLLM encodes Gemini thought signatures
into the id (``call_<n>__thought__<base64>``), so changing one character breaks it.

Requests go through real providers on an httpx.MockTransport; no network.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from engine.inference import llm_call
from engine.inference.llm_call import drop_foreign_reasoning
from providers.openai import OpenAIProvider
from test_thought_signatures import Upstream, make_state, openai_provider

# Synthetic standard-base64 signature with every character sanitizing used to break.
SIG = "Cq0B" + "ab+/cd" * 30 + "=="
LITELLM_ID = f"call_949352478585558__thought__{SIG}"
OK = (200, {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(llm_call, "_POLL_SEC", 0.01)


def _sse(*chunks):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _tool_call_response(stream: bool):
    tc = {"index": 0, "id": LITELLM_ID, "type": "function",
          "function": {"name": "bash", "arguments": "{\"cmd\": \"ls\"}"},
          "extra_content": {"google": {"thought_signature": SIG}}}
    if stream:
        return _sse({"choices": [{"index": 0, "delta": {"tool_calls": [tc]}}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [tc]},
                                                  "finish_reason": "tool_calls"}]})


@pytest.mark.parametrize("stream", [False, True])
def test_litellm_id_survives_receipt_and_same_channel_replay(tmp_path, stream):
    async def main():
        async def handler(request):
            return _tool_call_response(stream)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            p = openai_provider(http)
            msgs = [{"role": "user", "content": "go"}]
            if stream:
                return await p.chat_stream(messages=msgs, tools=None, on_text=lambda *_: None)
            return await p.chat(messages=msgs, tools=None)

    resp = asyncio.run(main())
    assert [tc.id for tc in resp.tool_calls] == [LITELLM_ID]

    # Replayed to the channel + model that produced it: byte for byte.
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "_meta": {"channel": "ch", "model": "m"},
         "tool_calls": [{"id": resp.tool_calls[0].id, "name": "bash", "arguments": {"cmd": "ls"},
                         "extra_content": resp.tool_calls[0].extra_content}]},
        {"role": "tool", "tool_call_id": resp.tool_calls[0].id, "name": "bash", "content": "a.txt"},
    ]
    up = Upstream(OK)

    async def replay(http):
        return await llm_call._call_llm_with_retry(make_state(tmp_path, openai_provider(http), history), 0)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(up.handler)) as http:
            return await replay(http)

    assert asyncio.run(run()).ok
    sent = json.loads(up.bodies[0])["messages"]
    assert [tc["id"] for m in sent for tc in m.get("tool_calls") or []] == [LITELLM_ID]
    assert [m["tool_call_id"] for m in sent if m["role"] == "tool"] == [LITELLM_ID]


def test_foreign_ids_are_normalized_and_stay_paired():
    msgs = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "_meta": {"channel": "ch", "model": "m"},
         "tool_calls": [{"id": LITELLM_ID, "name": "bash", "arguments": {},
                         "extra_content": {"google": {"thought_signature": SIG}}}]},
        {"role": "tool", "tool_call_id": LITELLM_ID, "content": "r1"},
        # Kimi-style id from another channel.
        {"role": "assistant", "content": "", "_meta": {"channel": "kimi", "model": "k2"},
         "tool_calls": [{"id": "functions.grep:9", "name": "grep", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "functions.grep:9", "content": "r2"},
    ]
    other = drop_foreign_reasoning(msgs, "backup", "x")
    assert other[1]["tool_calls"][0]["id"] == other[2]["tool_call_id"] == "call_949352478585558"
    assert "extra_content" not in other[1]["tool_calls"][0]
    assert other[3]["tool_calls"][0]["id"] == other[4]["tool_call_id"] == "functions_grep_9"
    assert msgs[1]["tool_calls"][0]["id"] == LITELLM_ID  # input not mutated

    own = drop_foreign_reasoning(msgs, "ch", "m")
    assert own[1] is msgs[1] and own[2] is msgs[2]  # own turns verbatim
    assert own[3]["tool_calls"][0]["id"] == own[4]["tool_call_id"] == "functions_grep_9"


def test_backup_channel_receives_normalized_ids(tmp_path):
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "_meta": {"channel": "ch", "model": "m"},
         "tool_calls": [{"id": LITELLM_ID, "name": "bash", "arguments": {},
                         "extra_content": {"google": {"thought_signature": SIG}}}]},
        {"role": "tool", "tool_call_id": LITELLM_ID, "name": "bash", "content": "r"},
    ]
    up = Upstream(OK)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(up.handler)) as http:
            ls = make_state(tmp_path, openai_provider(http), history)
            return await llm_call.call_provider_once(ls, 0, openai_provider(http, channel="backup", model="x"))

    assert asyncio.run(run()).ok
    body = up.bodies[0]
    assert SIG not in body and "__thought__" not in body
    sent = json.loads(body)["messages"]
    assert [tc["id"] for m in sent for tc in m.get("tool_calls") or []] == ["call_949352478585558"]
    assert [m["tool_call_id"] for m in sent if m["role"] == "tool"] == ["call_949352478585558"]
