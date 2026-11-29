"""Rejected thought signatures: classification, the strip function, the one
resend in llm_call, the fallback hand-over and the stored-history cleanup.

Requests go through real providers on an httpx.MockTransport; no network.
"""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
import uuid
from types import SimpleNamespace

import httpx
import pytest

from engine.conversation_store import ConversationStore, Message
from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.inference.thought_signatures import SKIP_SIGNATURE, strip_message, strip_thought_signatures
from engine.runner import _message_to_history_dict
from engine.signals.bus import SignalBus
from providers.base import ProviderResponse
from providers.failure import classify
from providers.gemini import GeminiProvider
from providers.openai import OpenAIProvider

REAL_SIG = "CsYBAXLI2nwRealLookingSignature0123456789abcdefABCDEF+/=="
# Gateways sometimes hand out a fake signature: base64 of a UUID.
FAKE_SIG = base64.b64encode(str(uuid.UUID(int=7)).encode()).decode()
OPENAI_SIG_ERROR = "Corrupted thought signature."
GEMINI_SIG_ERROR = json.dumps({"error": {
    "code": 400, "message": "Unable to submit request because Thought signature is not valid.",
    "status": "INVALID_ARGUMENT", "details": [{"reason": "INVALID_THOUGHT_SIGNATURE"}],
}})


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status,error", [
    (400, OPENAI_SIG_ERROR),
    (400, "Gemini error 400 INVALID_ARGUMENT: reason INVALID_THOUGHT_SIGNATURE"),
    (400, GEMINI_SIG_ERROR),
    (200, "Current provider response failed: Corrupted thought signature."),
])
def test_signature_errors_classify_as_bad_signature(status, error):
    f = classify(ProviderResponse(ok=False, status_code=status, error=error))
    assert (f.kind, f.retry_same, f.try_next) == ("bad_signature", False, True)


def test_other_400_stays_invalid_request():
    f = classify(ProviderResponse(ok=False, status_code=400, error="Invalid value at 'tools'"))
    assert (f.kind, f.try_next) == ("invalid_request", False)


# ---------------------------------------------------------------------------
# strip function
# ---------------------------------------------------------------------------

def _history(sig=REAL_SIG, channel="ch", model="m"):
    call_id = f"call_1__thought__{sig.replace('+', '_').replace('/', '_').replace('=', '_')}"
    return [
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": "ok", "tool_calls": [
            {"id": call_id, "name": "bash", "arguments": {"cmd": "ls"},
             "extra_content": {"google": {"thought_signature": sig}}},
        ], "_meta": {"channel": channel, "model": model, "metadata": {"gemini": {"raw_parts": [
            {"functionCall": {"name": "bash", "args": {"cmd": "ls"}}, "thoughtSignature": sig},
            {"text": "ok", "thoughtSignature": sig},
        ]}}}},
        {"role": "tool", "tool_call_id": call_id, "name": "bash", "content": "a.txt"},
        {"role": "user", "content": "again"},
    ]


@pytest.mark.parametrize("sig", [REAL_SIG, FAKE_SIG])
def test_strip_covers_every_signature_position(sig):
    msgs = _history(sig)
    out, removed = strip_thought_signatures(msgs)
    raw = json.dumps(out)
    assert sig not in raw and "__thought__" not in raw
    # extra_content, the id pair, two raw parts
    assert removed == 5
    tc = out[1]["tool_calls"][0]
    assert tc["id"] == "call_1" and out[2]["tool_call_id"] == "call_1"
    assert tc["extra_content"] == {"google": {"thought_signature": SKIP_SIGNATURE}}
    assert out[1]["_meta"]["metadata"]["gemini"]["raw_parts"] == [
        {"functionCall": {"name": "bash", "args": {"cmd": "ls"}}}, {"text": "ok"}]
    # Content untouched, input not mutated, unchanged messages reused.
    assert [m["content"] for m in out] == [m["content"] for m in msgs]
    assert sig in json.dumps(msgs)
    assert out[0] is msgs[0] and out[3] is msgs[3]
    assert strip_thought_signatures(out)[1] == 0


def test_strip_stored_rows_and_legacy_parts():
    row = {"id": "x", "role": "assistant", "content": "", "meta": {
        "raw_parts": [{"text": "", "thoughtSignature": "s1"}],
        "metadata": {"legacy": {"raw_parts": [{"text": "", "thoughtSignature": "s2"}]}}}}
    out, removed = strip_message(row)
    assert removed == 2 and "thoughtSignature" not in json.dumps(out)


def test_id_that_is_only_a_signature_gets_a_stable_replacement():
    msgs = [{"role": "assistant", "content": "", "tool_calls": [{"id": "__thought__abc", "name": "f", "arguments": {}}]},
            {"role": "tool", "tool_call_id": "__thought__abc", "content": "r"}]
    out, _ = strip_thought_signatures(msgs)
    assert out[0]["tool_calls"][0]["id"] == out[1]["tool_call_id"]
    assert out[1]["tool_call_id"].startswith("call_")


# ---------------------------------------------------------------------------
# llm_call
# ---------------------------------------------------------------------------

class FakeRunContext:
    def __init__(self, root, store=None, session_id="s1"):
        self.workspace_root = root
        self.workspace = None
        self.task_id = "t1"
        self.session_id = session_id
        self.child_session_id = ""
        self.parent_session_id = ""
        self.conversation_store = store
        self.events: list = []
        self.current_llm_request_id = ""
        self._ids = itertools.count(1)

    def begin_llm_request(self):
        self.current_llm_request_id = f"r{next(self._ids)}"
        return self.current_llm_request_id

    async def emit_event(self, event_type, payload):
        self.events.append((event_type, payload))

    async def check_cancelled(self):
        return False

    async def check_preempted(self):
        return {}


class Upstream:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.bodies: list[str] = []

    async def handler(self, request):
        self.bodies.append(request.content.decode())
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body)


OPENAI_OK = (200, {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})
OPENAI_SIG_400 = (400, {"error": {"message": OPENAI_SIG_ERROR, "code": 400}})


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(llm_call, "_POLL_SEC", 0.01)


@pytest.fixture
def signals(monkeypatch):
    bus = SignalBus()
    seen: list = []
    bus.subscribe("llm.*", seen.append)
    monkeypatch.setattr(llm_call, "get_bus", lambda: bus)
    return seen


def openai_provider(http, channel="ch", model="m"):
    p = OpenAIProvider(http=http, api_key="sk", base_url=f"http://{channel}.invalid/v1", model=model)
    p.channel_id = channel
    return p


def make_state(tmp_path, provider, messages, store=None):
    return _LoopState(
        rctx=FakeRunContext(tmp_path, store), node=SimpleNamespace(id="node", strip_images=False),
        provider=provider, registry=None, run_id="run", context_ref="", runtime_cfg={}, streaming=False,
        messages=messages, system_prompt=[], is_block_mode=False, openai_tools=[], history=[],
        collected_attachments=[], tool_produced_attachments=[], retry_max=2, use_stream=False,
    )


def run(upstream, fn):
    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
            return await fn(http)
    return asyncio.run(main())


def _store_with(tmp_path, messages, session_id="s1"):
    store = ConversationStore(tmp_path / "conversations")
    for i, m in enumerate(messages):
        row = {k: v for k, v in m.items() if k != "_meta"}
        if "_meta" in m:
            row["meta"] = m["_meta"]
        store.append(session_id, Message.from_dict({"id": f"m{i}", **row}))
    return store


def test_signature_error_resends_once_without_signatures(tmp_path, signals):
    msgs = _history()
    store = _store_with(tmp_path, msgs)
    up = Upstream(OPENAI_SIG_400, OPENAI_OK)

    async def fn(http):
        ls = make_state(tmp_path, openai_provider(http), msgs, store)
        return await llm_call._call_llm_with_retry(ls, 0), ls

    resp, ls = run(up, fn)
    assert resp.ok and resp.text == "done" and len(up.bodies) == 2
    assert REAL_SIG.split("+")[0] in up.bodies[0] and "__thought__" in up.bodies[0]
    assert REAL_SIG.split("+")[0] not in up.bodies[1] and "__thought__" not in up.bodies[1]
    assert SKIP_SIGNATURE in up.bodies[1]
    # The task's history is clean for its next steps; no ordinary retry was used.
    assert strip_thought_signatures(ls.messages)[1] == 0
    assert not [s for s in signals if s.name == "llm.retry"]
    [sig] = [s for s in signals if s.name == "llm.signature.stripped"]
    assert sig.payload["session_id"] == "s1" and sig.payload["request_removed"] >= 3
    assert sig.payload["history_removed"] == 5
    assert REAL_SIG not in json.dumps(sig.payload)


def test_stored_history_is_clean_for_the_next_turn(tmp_path, signals):
    msgs = _history()
    store = _store_with(tmp_path, msgs)
    run(Upstream(OPENAI_SIG_400, OPENAI_OK), lambda http: llm_call._call_llm_with_retry(
        make_state(tmp_path, openai_provider(http), _history(), store), 0))
    raw = (tmp_path / "conversations" / "s1.jsonl").read_text(encoding="utf-8")
    assert REAL_SIG not in raw and "__thought__" not in raw
    assert [json.loads(line)["content"] for line in raw.splitlines()] == [m["content"] for m in msgs]

    # Next turn: history reloaded from the store goes out without signatures, first try.
    fresh = ConversationStore(tmp_path / "conversations")
    history = [_message_to_history_dict(m) for m in fresh.load("s1")]
    up = Upstream(OPENAI_OK)
    resp = run(up, lambda http: llm_call._call_llm_with_retry(
        make_state(tmp_path, openai_provider(http), history, fresh), 0))
    assert resp.ok and len(up.bodies) == 1
    assert REAL_SIG.split("+")[0] not in up.bodies[0] and "__thought__" not in up.bodies[0]


def test_still_failing_after_strip_goes_to_fallback_without_signatures(tmp_path, signals):
    up = Upstream(OPENAI_SIG_400, OPENAI_SIG_400,
                  (200, {"candidates": [{"content": {"parts": [{"text": "from backup"}]}, "finishReason": "STOP"}]}))

    async def fn(http):
        ls = make_state(tmp_path, openai_provider(http), _history())
        first = await llm_call._call_llm_with_retry(ls, 0)
        backup = GeminiProvider(http=http, api_key="k", base_url="http://gem.invalid", model="m")
        backup.channel_id = "ch"   # same channel+model as the history: its raw parts are replayed
        second = await llm_call.call_provider_once(ls, 0, backup)
        return first, second

    first, second = run(up, fn)
    f = classify(first)
    assert (f.kind, f.try_next) == ("bad_signature", True)
    assert second.ok and second.text == "from backup" and len(up.bodies) == 3
    backup_body = up.bodies[2]
    assert REAL_SIG.split("+")[0] not in backup_body and "__thought__" not in backup_body


def test_gemini_native_signature_error_uses_the_same_path(tmp_path, signals):
    up = Upstream((400, json.loads(GEMINI_SIG_ERROR)),
                  (200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}))

    async def fn(http):
        p = GeminiProvider(http=http, api_key="k", base_url="http://gem.invalid", model="m")
        p.channel_id = "ch"
        return await llm_call._call_llm_with_retry(make_state(tmp_path, p, _history()), 0)

    resp = run(up, fn)
    assert resp.ok and len(up.bodies) == 2
    assert REAL_SIG.split("+")[0] in up.bodies[0]
    assert REAL_SIG.split("+")[0] not in up.bodies[1]
    # The provider marks the replayed function call with Gemini's bypass value.
    assert SKIP_SIGNATURE in up.bodies[1]
    assert [s.name for s in signals].count("llm.signature.stripped") == 1
