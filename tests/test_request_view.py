import asyncio
import json
from types import SimpleNamespace

from engine.context_window import request_view
from engine.context_window.meter import estimate, factor


def _ls(limit, messages=None, task_id="cur"):
    return SimpleNamespace(
        plugin_data={}, openai_tools=[], messages=messages or [],
        runtime_cfg={"engine": {"context": {"request_max_tokens": limit}}},
        rctx=SimpleNamespace(task_id=task_id),
    )


def _round(call_id, size, tid=None, text="x"):
    meta = {"source_task_id": tid} if tid else {}
    assistant = {"role": "assistant", "content": "", "_meta": dict(meta, metadata={"gemini": {"raw_parts": [
        {"functionCall": {"name": "grep"}, "thoughtSignature": "sig-" + call_id}]}}),
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "grep", "arguments": "{}"},
                        "extra_content": {"google": {"thought_signature": "sig-" + call_id}}}]}
    result = {"role": "tool", "tool_call_id": call_id, "name": "grep", "content": text * size,
              "_meta": dict(meta, message_type="tool_result")}
    return [assistant, result]


def _task(tid, rounds, size=9000):
    msgs = [{"role": "user", "content": f"ask {tid}", "_meta": {"source_task_id": tid, "message_type": "user_input"}}]
    for i in range(rounds):
        msgs += _round(f"{tid}-{i}", size, tid)
    msgs.append({"role": "assistant", "content": f"done {tid}", "_meta": {"source_task_id": tid}})
    return msgs


def _history():
    return ([{"role": "system", "content": "sys"}] + _task("t1", 3) + _task("t2", 3)
            + [{"role": "user", "content": "now"}] + _round("c-0", 9000) + _round("c-1", 9000) + _round("c-2", 9000))


def _pairs_ok(view):
    calls = [c["id"] for m in view if m.get("role") == "assistant" for c in m.get("tool_calls") or []]
    results = [m["tool_call_id"] for m in view if m.get("role") == "tool"]
    return sorted(calls) == sorted(results)


def test_under_limit_returns_the_same_list():
    messages = _history()
    view, report = request_view.apply(_ls(10_000_000), messages, "s")
    assert view is messages and report is None
    view, report = request_view.apply(_ls(0), messages, "s")  # no limit configured
    assert view is messages


def test_fold_keeps_pairs_and_assistant_messages_and_stops_below_80_percent():
    messages = _history()
    snapshot = json.dumps(messages, sort_keys=True)
    full = estimate(messages) * factor("s")
    ls = _ls(int(full * 0.7))
    view, report = request_view.apply(ls, messages, "s")
    assert json.dumps(messages, sort_keys=True) == snapshot  # history untouched
    assert report.changed and report.folded > 0 and report.omitted_tasks == 0
    assert report.estimated <= ls.runtime_cfg["engine"]["context"]["request_max_tokens"] * 0.8
    assert _pairs_ok(view) and len(view) == len(messages)
    for original, sent in zip(messages, view):
        if original.get("role") != "tool":
            assert sent is original  # assistant tool_calls / extra_content / raw parts untouched
    folded = {m["tool_call_id"] for m in view if m.get("role") == "tool" and "folded" in m["content"]}
    assert folded and folded.isdisjoint({"c-1", "c-2"})  # last two rounds never folded
    assert all(m["content"].startswith("x" * 600) for m in view if m.get("tool_call_id") in folded)
    assert "t1-0" in folded  # oldest first


def test_frozen_view_prefix_is_byte_identical_on_the_next_step():
    messages = _history()
    ls = _ls(int(estimate(messages) * factor("s") * 0.7))
    first, _ = request_view.apply(ls, messages, "s")
    messages += _round("c-3", 100)
    second, report = request_view.apply(ls, messages, "s")
    assert not report.changed
    assert json.dumps(second[:len(first)]) == json.dumps(first)


def test_omits_only_complete_earlier_tasks_and_keeps_dynamic_context():
    t1 = _task("t1", 2)
    t2 = _task("t2", 2)
    t2.insert(3, {"role": "user", "content": "dyn", "_dynamic": True, "_meta": {"source_task_id": "t2"}})
    broken = _task("t3", 1)
    broken.insert(2, {"role": "assistant", "content": "", "_meta": {"source_task_id": "t3"},
                      "tool_calls": [{"id": "orphan", "function": {"name": "grep"}}]})
    current = [{"role": "user", "content": "now", "_meta": {"source_task_id": "cur"}}] + _round("c-0", 30000, "cur") \
        + _round("c-1", 30000, "cur")
    messages = [{"role": "system", "content": "sys"}] + t1 + t2 + broken + current
    ls = _ls(int(estimate(current) * factor("s") * 1.1))
    view, report = request_view.apply(ls, messages, "s")
    assert report.omitted_tasks == 2
    texts = [m.get("content") for m in view]
    assert view[0]["content"] == "sys" and "dyn" in texts
    assert sum(1 for t in texts if isinstance(t, str) and "earlier task(s)" in t) == 1
    kept_calls = {m.get("tool_call_id") for m in view if m.get("role") == "tool"}
    assert all(any(v is m for v in view) for m in broken if m.get("role") != "tool")  # incomplete segment kept
    assert "t3-0" in kept_calls
    assert all(m in view for m in current)  # current task never omitted
    assert not any(m in view for m in t1 if not m.get("_dynamic"))


def test_anthropic_merges_the_omission_note_with_the_next_user_message():
    from providers.anthropic import _convert_messages

    _, converted = _convert_messages([
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "ok"},
        request_view.omission_note(2), {"role": "user", "content": "next"},
    ])
    assert [m["role"] for m in converted] == ["user", "assistant", "user"]


# ---------------------------------------------------------------------------
#  Through llm_call: TOO_LONG tightening and fallback replacement calls
# ---------------------------------------------------------------------------

def _recording_provider(responses):
    from test_llm_call_retry import FakeProvider

    class Recording(FakeProvider):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.sent = []

        async def chat(self, *, messages, tools=None):
            self.sent.append(messages)
            return await super().chat(messages=messages, tools=tools)

    return Recording(responses)


def test_too_long_tightens_and_retries_once(tmp_path):
    from engine.inference import llm_call
    from providers.base import ProviderResponse
    from test_llm_call_retry import make_state

    too_long = lambda: ProviderResponse(ok=False, status_code=413, error="request too large")  # noqa: E731
    provider = _recording_provider([too_long(), ProviderResponse(ok=True, text="ok", status_code=200), too_long()])
    provider.cooldown_scope = "tl/m"
    ls = make_state(tmp_path, provider, messages=_history(), runtime_cfg={})
    resp = asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    assert resp.ok and provider.calls == 2
    assert estimate(provider.sent[1]) < estimate(provider.sent[0])
    assert any(name == "context_request_view" for name, _ in ls.rctx.events)
    resp = asyncio.run(llm_call._call_llm_with_retry(ls, 1))
    assert not resp.ok and provider.calls == 3  # tightened once per task


def test_fallback_replacement_call_goes_through_the_view(tmp_path):
    from engine.inference import llm_call
    from providers.base import ProviderResponse
    from test_llm_call_retry import make_state

    messages = _history()
    primary = _recording_provider([])
    replacement = _recording_provider([ProviderResponse(ok=True, text="ok", status_code=200)])
    limit = int(estimate(messages) * factor("x") * 0.7)
    ls = make_state(tmp_path, primary, messages=messages,
                    runtime_cfg={"engine": {"context": {"request_max_tokens": limit}}})
    resp = asyncio.run(llm_call.call_provider_once(ls, 0, replacement))
    assert resp.ok
    assert any(m.get("role") == "tool" and "folded" in m["content"] for m in replacement.sent[0])
