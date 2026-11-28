"""_call_llm_with_retry: retry decisions come from providers.failure; no real waiting."""
from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

import pytest

from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.signals.bus import SignalBus
from providers.base import BaseProvider, ProviderResponse


class FakeProvider(BaseProvider):
    provider_name = "fake"

    def __init__(self, responses, *, model="m", channel_id="ch"):
        super().__init__(model=model)
        self.responses = list(responses)
        self.calls = 0
        self.channel_id = channel_id

    async def chat(self, *, messages, tools=None):
        self.calls += 1
        return self.responses.pop(0)

    async def chat_stream(self, *, messages, tools=None, on_text=None, on_thinking=None, on_tool_delta=None):
        return await self.chat(messages=messages, tools=tools)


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


def _ok(text="hello"):
    return ProviderResponse(ok=True, text=text, status_code=200)


def _fail(status, error, **meta):
    return ProviderResponse(ok=False, status_code=status, error=error, provider_meta=meta)


def make_state(tmp_path, provider, **kw):
    fields = dict(
        rctx=FakeRunContext(tmp_path), node=SimpleNamespace(id="node", strip_images=False), provider=provider,
        registry=None, run_id="run", context_ref="", runtime_cfg={}, streaming=False,
        messages=[{"role": "user", "content": "hi"}], system_prompt=[], is_block_mode=False,
        openai_tools=[], history=[], collected_attachments=[], tool_produced_attachments=[],
        retry_max=3, retry_initial_delay=1.0, retry_max_delay=30.0, retry_backoff=2.0,
        retry_max_wait=60.0, use_stream=False,
    )
    fields.update(kw)
    return _LoopState(**fields)


@pytest.fixture
def sleeps(monkeypatch):
    waited: list[float] = []

    async def fake_sleep(sec):
        waited.append(sec)

    monkeypatch.setattr(llm_call, "_sleep", fake_sleep)
    return waited


@pytest.fixture
def signals(monkeypatch):
    bus = SignalBus()
    seen: list = []
    bus.subscribe("llm.*", seen.append)
    monkeypatch.setattr(llm_call, "get_bus", lambda: bus)
    return seen


def run(ls):
    return asyncio.run(llm_call._call_llm_with_retry(ls, 0))


def test_retry_after_sets_the_delay(tmp_path, sleeps, signals):
    limited = _fail(429, "slow down", http={"retry_after": 2.0})
    provider = FakeProvider([limited, _ok()])
    ls = make_state(tmp_path, provider)
    resp = run(ls)
    assert resp.ok and provider.calls == 2
    assert sum(sleeps) == pytest.approx(2.0)
    retry = [p for name, p in ls.rctx.events if name == "llm_retry"][0]
    assert retry["delay_sec"] == 2.0 and retry["failure_kind"] == "rate_limit" and retry["retry_after_sec"] == 2.0
    sig = [s for s in signals if s.name == "llm.retry"][0]
    assert sig.payload["failure_kind"] == "rate_limit" and sig.payload["retry_after_sec"] == 2.0


def test_retry_after_beyond_max_wait_gives_up(tmp_path, sleeps, signals):
    provider = FakeProvider([_fail(429, "slow down", http={"retry_after": 600.0}), _ok()])
    resp = run(make_state(tmp_path, provider, retry_max_wait=60.0))
    assert not resp.ok and provider.calls == 1 and sleeps == []
    err = [s for s in signals if s.name == "llm.error"][0]
    assert err.payload["failure_kind"] == "rate_limit" and err.payload["retry_after_sec"] == 600.0


def test_quota_is_not_retried_on_the_same_channel(tmp_path, sleeps, signals):
    provider = FakeProvider([_fail(400, "provider response failed: quota exhausted"), _ok()])
    resp = run(make_state(tmp_path, provider))
    assert not resp.ok and provider.calls == 1 and sleeps == []


def test_empty_reply_retried_then_marked_failed(tmp_path, sleeps, signals):
    provider = FakeProvider([_ok(""), _ok(" ")])
    resp = run(make_state(tmp_path, provider, retry_max=1))
    assert provider.calls == 2 and not resp.ok
    assert resp.error == "empty response from provider" and resp.provider_meta["failure_kind"] == "empty"
