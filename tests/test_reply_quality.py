"""reply_quality: the host seams it relies on (H1–H4) and the plugin itself.

FakeProvider + _call_llm_with_retry, as in tests/test_llm_call_retry.py; no network.
"""
from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

import pytest

from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.inference.reply_view import final_reply, with_reply_text
from engine.inference.tool_format import create_tool_formatter
from providers.base import BaseProvider, ProviderResponse, ToolCall


class FakeProvider(BaseProvider):
    provider_name = "fake"

    def __init__(self, responses, *, model="m", channel_id="ch"):
        super().__init__(model=model)
        self.responses = list(responses)
        self.requests: list[list[dict]] = []
        self.channel_id = channel_id

    async def chat(self, *, messages, tools=None):
        self.requests.append(messages)
        return self.responses.pop(0)

    async def chat_stream(self, *, messages, tools=None, on_text=None, on_thinking=None, on_tool_delta=None):
        resp = await self.chat(messages=messages, tools=tools)
        if on_text and resp.text:
            await on_text(resp.text)
        return resp


class FakeRunContext:
    def __init__(self, root):
        self.workspace_root = root
        self.workspace = None
        self.task_id = "t1"
        self.session_id = "s1"
        self.events: list[tuple[str, dict]] = []
        self.total_usage: dict = {}
        self._ids = itertools.count(1)

    current_llm_request_id = ""

    def begin_llm_request(self):
        self.current_llm_request_id = f"r{next(self._ids)}"
        return self.current_llm_request_id

    async def emit_event(self, event_type, payload):
        self.events.append((event_type, payload))

    async def check_cancelled(self):
        return False

    async def check_preempted(self):
        return {}

    def named(self, name):
        return [p for n, p in self.events if n == name]


def make_state(tmp_path, provider, *, tool_mode="native", output_mode="hybrid", **kw):
    fields = dict(
        rctx=FakeRunContext(tmp_path),
        node=SimpleNamespace(id="qq.chat", strip_images=False, output_mode=output_mode, tool_mode=tool_mode),
        provider=provider, registry=None, run_id="run", context_ref="", runtime_cfg={}, streaming=False,
        messages=[{"role": "user", "content": "hi"}], system_prompt=[], is_block_mode=False,
        openai_tools=[], history=[], collected_attachments=[], tool_produced_attachments=[],
        retry_max=0, use_stream=False, formatter=create_tool_formatter(tool_mode),
    )
    fields.update(kw)
    return _LoopState(**fields)


def _ok(text=None, calls=None, **kw):
    return ProviderResponse(ok=True, text=text, tool_calls=calls or [], status_code=200, **kw)


def _finish(text, **args):
    return ToolCall(id="c1", name="finish", arguments={"text": text, **args})


_JSON_FINISH = '<<<TOOL_CALL>>>\n{"name": "finish", "arguments": {"text": "done"}}\n<<<END_TOOL_CALL>>>'


# ── H1: text tool calls parsed once, inside _call_llm_with_retry ────


def test_json_mode_reply_is_parsed_before_after_llm_call(tmp_path):
    ls = make_state(tmp_path, FakeProvider([_ok("thinking aloud\n" + _JSON_FINISH)]),
                    tool_mode="json", use_stream=True, streaming=True)
    resp = asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    assert [(c.name, c.arguments) for c in resp.tool_calls] == [("finish", {"text": "done"})]
    assert "<<<TOOL_CALL>>>" not in (resp.text or "")
    finals = ls.rctx.named("stream_text_final")
    assert len(finals) == 1 and finals[0]["llm_request_id"] == "r1"


def test_replacement_call_is_parsed_the_same_way(tmp_path):
    ls = make_state(tmp_path, FakeProvider([]), tool_mode="json")
    other = FakeProvider([_ok(_JSON_FINISH)])
    resp = asyncio.run(llm_call.call_provider_once(ls, 0, other))
    assert [c.name for c in resp.tool_calls] == ["finish"]


# ── reply_view ──────────────────────────────────────────────────────

HYBRID = SimpleNamespace(output_mode="hybrid")
TOOL_ONLY = SimpleNamespace(output_mode="tool_only")


@pytest.mark.parametrize("resp,node,expected", [
    (_ok("hello"), HYBRID, ("plain", "hello")),
    (_ok("hello"), TOOL_ONLY, None),
    (_ok(None, [_finish("bye")]), TOOL_ONLY, ("finish", "bye")),
    (_ok(None, [ToolCall(id="a", name="ask", arguments={"text": "why?"})]), HYBRID, ("ask", "why?")),
    (_ok(None, [ToolCall(id="a", name="read_file", arguments={"path": "x"})]), HYBRID, None),
    (_ok(None, [_finish("bye"), ToolCall(id="b", name="intermediate_reply", arguments={"text": "x"})]), HYBRID, None),
    (_ok(None, [_finish("bye", attachment_paths=["a.png"])]), HYBRID, None),
    (_ok("hello", inline_data=[{"mimeType": "image/png", "data": "x"}]), HYBRID, None),
    (ProviderResponse(ok=False, text="hello"), HYBRID, None),
])
def test_final_reply(resp, node, expected):
    view = final_reply(resp, node)
    assert (view.kind, view.text) == expected if expected else view is None


@pytest.mark.parametrize("resp", [
    _ok("hello", provider_meta={"raw_parts": [{"text": "hello"}], "k": 1}),
    _ok(None, [_finish("bye")], provider_meta={"raw_parts": [{"text": "x"}], "k": 1}),
])
def test_with_reply_text_copies(resp):
    view = final_reply(resp, HYBRID)
    new = with_reply_text(resp, view, "fixed")
    assert final_reply(new, HYBRID).text == "fixed"
    assert final_reply(resp, HYBRID).text == view.text          # original untouched
    assert new.provider_meta == {"k": 1} and "raw_parts" in resp.provider_meta


# ── H4: usage counted per actual request ────────────────────────────

_U = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}


def test_usage_of_every_request_is_counted(tmp_path, monkeypatch):
    async def no_sleep(sec):
        return None
    monkeypatch.setattr(llm_call, "_sleep", no_sleep)
    failed = ProviderResponse(ok=False, status_code=503, error="overloaded", usage=dict(_U))
    ls = make_state(tmp_path, FakeProvider([failed, _ok("first", usage=dict(_U))]), retry_max=1)
    asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    # A replacement call (fallback, or a reply rejected and asked again) adds its own.
    asyncio.run(llm_call.call_provider_once(ls, 0, FakeProvider([_ok("second", usage=dict(_U))])))
    assert ls.rctx.total_usage == {"prompt_tokens": 30, "completion_tokens": 6, "total_tokens": 36}
