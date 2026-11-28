"""_call_llm_with_retry deadlines against a local fake SSE stream (httpx.MockTransport).

Small real limits (tenths of a second) and a fast poll; no network.
"""
from __future__ import annotations

import asyncio
import itertools
import json
from types import SimpleNamespace

import httpx
import pytest

from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.signals.bus import SignalBus
from providers.openai import OpenAIProvider

HEARTBEAT = b": keep-alive\n\n"
EMPTY_DELTA = b'data: {"choices":[{"delta":{}}]}\n\n'
DONE = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


def text(t: str) -> bytes:
    return b"data: " + json.dumps({"choices": [{"delta": {"content": t}}]}).encode() + b"\n\n"


class FakeRunContext:
    def __init__(self, root):
        self.workspace_root = root
        self.workspace = None
        self.task_id = "t1"
        self.events: list[tuple[str, dict]] = []
        self._ids = itertools.count(1)

    def begin_llm_request(self):
        return f"r{next(self._ids)}"

    async def emit_event(self, event_type, payload):
        self.events.append((event_type, payload))

    async def check_cancelled(self):
        return False

    async def check_preempted(self):
        return {}

    def names(self):
        return [name for name, _ in self.events]


class Upstream:
    """Each request plays the next script: a list of (delay_sec, bytes)."""

    def __init__(self, *scripts, chat_delay=0.0):
        self.scripts = list(scripts)
        self.requests = 0
        self.closed = 0
        self.chat_delay = chat_delay

    def _body(self, script):
        async def gen():
            try:
                for delay, chunk in script:
                    await asyncio.sleep(delay)
                    yield chunk
            finally:
                self.closed += 1
        return gen()

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        script = self.scripts.pop(0)
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=self._body(script))
        try:
            await asyncio.sleep(self.chat_delay)
        finally:
            self.closed += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "slow"}, "finish_reason": "stop"}]})


def make_state(tmp_path, provider, **kw):
    fields = dict(
        rctx=FakeRunContext(tmp_path), node=SimpleNamespace(id="node", strip_images=False), provider=provider,
        registry=None, run_id="run", context_ref="", runtime_cfg={}, streaming=True,
        messages=[{"role": "user", "content": "hi"}], system_prompt=[], is_block_mode=False,
        openai_tools=[], history=[], collected_attachments=[], tool_produced_attachments=[],
        retry_max=0, retry_max_wait=60.0, use_stream=True,
        first_output_timeout=0.25, stream_stall_timeout=0.25, chat_response_timeout=0.25,
    )
    fields.update(kw)
    return _LoopState(**fields)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(llm_call, "_POLL_SEC", 0.01)

    async def no_sleep(sec):
        return None

    monkeypatch.setattr(llm_call, "_sleep", no_sleep)


@pytest.fixture
def signals(monkeypatch):
    bus = SignalBus()
    seen: list = []
    bus.subscribe("llm.*", seen.append)
    monkeypatch.setattr(llm_call, "get_bus", lambda: bus)
    return seen


def call(tmp_path, upstream, **kw):
    """Run one call; also report tasks left running and whether the client is closed cleanly."""
    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
            provider = OpenAIProvider(http=http, api_key="sk-test", base_url="http://llm.invalid/v1", model="m")
            ls = make_state(tmp_path, provider, **kw)
            resp = await llm_call._call_llm_with_retry(ls, 0)
            leftover = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            return resp, ls, leftover
    return asyncio.run(main())


def test_heartbeats_are_not_output(tmp_path, signals):
    up = Upstream([(0.02, HEARTBEAT if i % 2 else EMPTY_DELTA) for i in range(200)])
    resp, ls, leftover = call(tmp_path, up)
    assert not resp.ok and resp.provider_meta["failure_kind"] == "deadline"
    assert resp.provider_meta["deadline_kind"] == "first_output"
    # The stream was really cancelled and closed; nothing is left running.
    assert up.closed == 1 and leftover == []
    aborted = [p for n, p in ls.rctx.events if n == "llm_request_aborted"]
    assert aborted == [{"node_id": "node", "task_id": "t1", "llm_request_id": "r1", "reason": "first_output"}]
    err = [s for s in signals if s.name == "llm.error"][0]
    assert err.payload["failure_kind"] == "deadline" and err.payload["deadline_kind"] == "first_output"


def test_stall_mid_stream_then_retry_succeeds(tmp_path, signals):
    stalled = [(0.0, text("half"))] + [(0.02, HEARTBEAT)] * 200
    up = Upstream(stalled, [(0.0, text("whole")), (0.0, DONE)])
    resp, ls, leftover = call(tmp_path, up, retry_max=1)
    assert resp.ok and resp.text == "whole" and up.requests == 2
    assert up.closed == 2 and leftover == []
    names = ls.rctx.names()
    # The half-streamed card is closed and voided before the retry opens a new one.
    first_abort = names.index("llm_request_aborted")
    assert "stream_end" in names[:first_abort]
    assert [p["reason"] for n, p in ls.rctx.events if n == "llm_request_aborted"] == ["stall"]
    retry = [p for n, p in ls.rctx.events if n == "llm_retry"][0]
    assert retry["failure_kind"] == "deadline" and retry["deadline_kind"] == "stall"
    sig = [s for s in signals if s.name == "llm.retry"][0]
    assert sig.payload["deadline_kind"] == "stall"


def test_slow_but_steady_stream_is_not_cut(tmp_path, signals):
    up = Upstream([(0.05, text(f"{i} ")) for i in range(12)] + [(0.05, DONE)])
    resp, ls, leftover = call(tmp_path, up)
    assert resp.ok and resp.text.startswith("0 1 2") and "llm_request_aborted" not in ls.rctx.names()
    assert leftover == []


def test_non_streaming_whole_call_timeout_cancels_request(tmp_path, signals):
    up = Upstream([], chat_delay=30.0)
    resp, ls, leftover = call(tmp_path, up, use_stream=False, streaming=False)
    assert not resp.ok and resp.provider_meta["deadline_kind"] == "total"
    assert up.closed == 1 and leftover == []


def test_zero_switches_deadlines_off(tmp_path, signals):
    up = Upstream([(0.02, HEARTBEAT)] * 20 + [(0.0, text("late")), (0.0, DONE)])
    resp, ls, leftover = call(tmp_path, up, first_output_timeout=0.0, stream_stall_timeout=0.0)
    assert resp.ok and resp.text == "late"
    up2 = Upstream([], chat_delay=0.4)
    resp, ls, leftover = call(tmp_path, up2, use_stream=False, streaming=False, chat_response_timeout=0.0)
    assert resp.ok and resp.text == "slow"


def test_worker_cancellation_cancels_the_stream(tmp_path):
    up = Upstream([(0.02, HEARTBEAT)] * 500)

    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(up.handler)) as http:
            provider = OpenAIProvider(http=http, api_key="sk-test", base_url="http://llm.invalid/v1", model="m")
            ls = make_state(tmp_path, provider, first_output_timeout=0.0)
            outer = asyncio.create_task(llm_call._call_llm_with_retry(ls, 0))
            await asyncio.sleep(0.1)
            outer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await outer
            return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    leftover = asyncio.run(main())
    assert up.closed == 1 and leftover == []
