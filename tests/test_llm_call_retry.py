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

# ---------------------------------------------------------------------------
#  Channel cooldown (engine.channel_cooldown), checked before every attempt
# ---------------------------------------------------------------------------

from engine.channel_cooldown import DB_NAME, ChannelCooldowns  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _cooldowns(tmp_path, clock):
    return ChannelCooldowns(tmp_path / "data" / DB_NAME, clock=clock)


def _scoped(responses, scope="ch/m", **kw):
    provider = FakeProvider(responses, **kw)
    provider.cooldown_scope = scope
    return provider


def test_quota_failure_starts_cooldown_and_next_call_sends_nothing(tmp_path, sleeps, signals):
    store = _cooldowns(tmp_path, Clock())
    quota = _fail(429, "daily limit exceeded", http={"retry_after": 120.0})
    provider = _scoped([quota, _ok()])
    resp = run(make_state(tmp_path, provider, cooldowns=store))
    assert not resp.ok and provider.calls == 1 and store.remaining("ch/m") == 120
    cool = [s for s in signals if s.name == "llm.cooldown.set"][0]
    assert cool.payload["scope"] == "ch/m" and cool.payload["failure_kind"] == "daily_quota"
    assert cool.payload["cooldown_sec"] == 120

    resp = run(make_state(tmp_path, provider, cooldowns=store))
    assert provider.calls == 1  # cooling down: no request at all
    assert not resp.ok and resp.status_code == 429 and resp.provider_meta["failure_kind"] == "cooldown"
    assert [s.payload["scope"] for s in signals if s.name == "llm.cooldown.skip"] == ["ch/m"]
    assert "sk-" not in repr([s.payload for s in signals])


def test_cooldown_expires_and_success_clears(tmp_path, sleeps, signals):
    clock = Clock()
    store = _cooldowns(tmp_path, clock)
    store.record("ch/m", "billing", 60)
    provider = _scoped([_ok()])
    assert run(make_state(tmp_path, provider, cooldowns=store)).provider_meta["failure_kind"] == "cooldown"
    assert provider.calls == 0
    clock.t += 61
    assert run(make_state(tmp_path, provider, cooldowns=store)).ok and provider.calls == 1
    with __import__("sqlite3").connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM cooldowns").fetchone()[0] == 0


def test_provider_without_scope_never_cools_down(tmp_path, sleeps, signals):
    store = _cooldowns(tmp_path, Clock())
    provider = _scoped([_fail(402, "Payment Required")], scope="")
    run(make_state(tmp_path, provider, cooldowns=store))
    assert not store.path.exists()


def test_fallback_moves_past_a_cooling_channel(tmp_path, sleeps, signals, monkeypatch):
    import clonoth_channels as chn
    from engine.builtin import fallback_provider as fp

    store = _cooldowns(tmp_path, Clock())
    store.record("fb-a/a-model", "daily_quota", 600)
    chain = [chn.Channel(id="fb-a", name="", type="fake", base_url="http://a", api_key="ka", model="a-model"),
             chn.Channel(id="fb-b", name="", type="fake", base_url="http://b", api_key="kb", model="b-model")]
    created = {"http://a": FakeProvider([_ok("from a")], model="a-model"),
               "http://b": FakeProvider([_ok("from b")], model="b-model")}
    monkeypatch.setattr(fp.chn, "load_config", lambda root: {})
    monkeypatch.setattr(fp.chn, "fallback_channels", lambda cfg, role, root=None: chain if role == chn.MAIN else [])
    monkeypatch.setattr(fp, "load_runtime_config", lambda root: {})

    def fake_create(rp, *, llm_http, provider_options):
        provider = created[rp.base_url]
        provider.channel_id, provider.cooldown_scope = rp.channel_id, rp.cooldown_scope
        return provider

    monkeypatch.setattr(fp, "create_provider", fake_create)

    primary = _scoped([], scope="main/m")
    ls = make_state(tmp_path, primary, cooldowns=store)
    ls.rctx.llm_http = None

    async def call_provider(candidate, *, messages=None, reason=""):
        return await llm_call.call_provider_once(ls, 0, candidate, messages=messages, reason=reason)

    ctx = SimpleNamespace(response=_fail(402, "Payment Required"), rctx=ls.rctx, messages=ls.messages,
                          provider=primary, node=ls.node, extra={"call_provider": call_provider})
    result = asyncio.run(fp.FallbackProviderHandler().handle(ctx))
    assert result is not None and ctx.response.ok and ctx.response.text == "from b"
    assert created["http://a"].calls == 0 and created["http://b"].calls == 1
    assert created["http://b"].cooldown_scope == "fb-b/b-model"

def test_fallback_provider_uses_shared_construction(monkeypatch):
    """备用渠道与主路径同一构造：runtime 全局 options < 节点 options < 渠道 options，粘性会话随本次会话。"""
    import clonoth_channels as chn
    from engine.builtin import fallback_provider as fp

    seen = {}

    def fake_create(rp, *, llm_http, provider_options):
        seen.update(rp=rp, po=provider_options, http=llm_http)
        return object()

    monkeypatch.setattr(fp, "create_provider", fake_create)
    ch = chn.Channel(id="fb", name="", type="openai", base_url="http://fb", api_key="k", model="",
                     options={"temperature": 0.2, "sticky_session": {"enabled": True}})
    runtime_cfg = {"providers": {"openai": {"options": {"temperature": 1.0, "timeout_hint": 9}}}}
    node = SimpleNamespace(provider_options={"reasoning_effort": "low", "timeout_hint": 5})
    rctx = SimpleNamespace(sticky_session_id="", parent_session_id="parent-1", session_id="child-1")
    fp._fallback_provider(ch, "orig-model", runtime_cfg=runtime_cfg, node=node, rctx=rctx, llm_http="H")

    rp, po = seen["rp"], seen["po"]
    assert rp.model == "orig-model" and rp.cooldown_scope == "fb/orig-model" and rp.channel_id == "fb"
    assert po["temperature"] == 0.2 and po["timeout_hint"] == 5 and po["reasoning_effort"] == "low"
    assert po["_sticky_session_id"] == "parent-1" and po["_provider_sticky_session"] == {"enabled": True}
    assert seen["http"] == "H"
