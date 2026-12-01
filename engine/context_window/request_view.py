"""Per-request message view: keep each provider request under the hard limit.

The view is the running history, unchanged, as long as the request fits. Only
when the (calibrated) estimate exceeds ``engine.context.request_max_tokens``:

1. fold old tool results (content only; >= 2000 chars, oldest first, the last
   two tool rounds never) to a head plus a note;
2. if still over, omit whole, complete task segments before the current task,
   replaced by one neutral user note.

Both stop below 80% of the limit (hysteresis). What was folded/omitted is
frozen in ``ls.plugin_data["context"]`` and re-applied byte-for-byte on every
later request of the task, so each intervention invalidates the provider's
prefix cache once. ``ls.messages`` and the stored history are never changed.

Pairing and thought signatures: assistant messages (tool_calls,
extra_content, raw parts) are never copied or edited; tool results keep their
message and tool_call_id; a task segment is only omitted when every tool call
in it has its result inside it, and never inside the current task.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from . import meter

FOLD_MIN_CHARS = 2000
FOLD_HEAD_CHARS = 600
PROTECTED_ROUNDS = 2
HYSTERESIS = 0.8
TIGHTEN_RATIO = 0.85
TIGHTEN_TTL_SEC = 3600.0
_MAX_TIGHTENED = 64
_tightened: dict[str, tuple[int, float]] = {}
_clock = time.monotonic


@dataclass
class ViewReport:
    scope: str
    limit: int
    estimated: int
    folded: int
    omitted_tasks: int
    changed: bool = False  # this request added folds or omissions

    def event_payload(self) -> dict[str, Any]:
        return {"scope": self.scope, "limit": self.limit, "estimated_tokens": self.estimated,
                "folded": self.folded, "omitted_tasks": self.omitted_tasks}


@dataclass
class _Frozen:
    folded: set[str] = field(default_factory=set)
    omitted: list[str] = field(default_factory=list)
    tokens: dict = field(default_factory=dict)  # meter.estimate cache
    readback: bool = False  # read_tool_result is offered to this node (control_tools)


def is_tool_result_message(message: Any) -> bool:
    """The one definition of "this message is a tool result"."""
    if not isinstance(message, dict):
        return False
    if message.get("role") == "tool":
        return True
    meta = message.get("_meta")
    return isinstance(meta, dict) and meta.get("message_type") == "tool_result"


def fold_note(call_id: str, original_chars: int, readback: bool) -> str:
    if readback:
        return (f"\n...[folded for this request: {original_chars:,} chars originally; "
                f"read_tool_result(call_id=\"{call_id}\") pages it back]")
    return f"\n...[folded for this request: {original_chars:,} chars originally]"


def folded_content(content: str, call_id: str, readback: bool) -> str:
    return content[:FOLD_HEAD_CHARS] + fold_note(call_id, len(content), readback)


def omission_note(count: int) -> dict[str, Any]:
    from engine.prompt_segments import whole

    return whole({"role": "user", "content": (
        f"[{count} earlier task(s) of this conversation are not included in this request; "
        f"context compaction has not completed yet.]"
    )}, "runtime", label="省略早期任务", owner="request_view", ref={"owner": "request_view"})


def _folded_message(message: dict[str, Any], call_id: str, readback: bool) -> dict[str, Any]:
    """折叠后的工具结果：保留的开头仍是 tool_result，折叠说明是 request_view 的 runtime 段。"""
    from engine.prompt_segments import SEGMENTS_KEY, SegmentedText

    content = message["content"]
    body = SegmentedText(scope="dynamic")
    body.add("tool_result", content[:FOLD_HEAD_CHARS], label=str(message.get("name") or ""), owner="tool",
             ref={"tool_call_id": call_id, "tool": str(message.get("name") or "")})
    body.add("runtime", fold_note(call_id, len(content), readback), label="折叠说明", owner="request_view",
             ref={"owner": "request_view"})
    return {**message, "content": body.text, SEGMENTS_KEY: body.segments(str(message.get("role") or ""))}


def task_state(ls: Any) -> dict[str, Any]:
    return ls.plugin_data.setdefault("context", {})


def _frozen(ls: Any) -> _Frozen:
    state = task_state(ls)
    frozen = state.get("view")
    if frozen is None:
        from engine.inference.pseudo_tools import control_tool_enabled

        frozen = state["view"] = _Frozen(readback=control_tool_enabled(getattr(ls, "node", None), "read_tool_result"))
    return frozen


def request_limit(ls: Any, scope: str) -> int:
    limit = meter.context_policy(ls.runtime_cfg or {}).request_max_tokens
    tight = _tightened.get(scope)
    if tight is not None:
        if tight[1] > _clock():
            limit = min(limit, tight[0]) if limit > 0 else tight[0]
        else:
            _tightened.pop(scope, None)
    return limit


def tighten(scope: str, sent_estimate: int) -> None:
    """After TOO_LONG: cap this scope at 85% of what was just rejected, for an hour."""
    if sent_estimate <= 0:
        return
    _tightened.pop(scope, None)
    _tightened[scope] = (int(sent_estimate * TIGHTEN_RATIO), _clock() + TIGHTEN_TTL_SEC)
    while len(_tightened) > _MAX_TIGHTENED:
        _tightened.pop(next(iter(_tightened)))


def _protected_call_ids(messages: list[dict[str, Any]]) -> set[str]:
    protected: set[str] = set()
    rounds = 0
    for message in reversed(messages):
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if calls:
            protected.update(str(call.get("id") or "") for call in calls if isinstance(call, dict))
            rounds += 1
            if rounds >= PROTECTED_ROUNDS:
                break
    return protected


def _segment_task_id(segment: list[dict[str, Any]]) -> str:
    from engine.compact import _source_task_id_from_message_like

    for message in segment:
        tid = _source_task_id_from_message_like(message)
        if tid:
            return tid
    return ""


def _is_complete(segment: list[dict[str, Any]]) -> bool:
    calls: set[str] = set()
    results: set[str] = set()
    for message in segment:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                calls.add(str((call or {}).get("id") or "") if isinstance(call, dict) else "")
        elif is_tool_result_message(message):
            results.add(str(message.get("tool_call_id") or ""))
    return "" not in calls and calls == results


def _omittable_segments(messages: list[dict[str, Any]], current_task_id: str) -> list[tuple[str, list[dict[str, Any]]]]:
    """Complete task segments strictly before the current task, oldest first."""
    from engine.compact import split_task_segments

    _, segments = split_task_segments(messages)
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for segment in segments[:-1]:
        tid = _segment_task_id(segment)
        if not tid or tid == current_task_id:
            break
        if _is_complete(segment):
            out.append((tid, segment))
    return out


def _render(messages: list[dict[str, Any]], frozen: _Frozen, omitted_ids: set[int]) -> list[dict[str, Any]]:
    from engine.conversation_store import is_dynamic_context

    view: list[dict[str, Any]] = []
    note_pending = bool(omitted_ids)
    for message in messages:
        if id(message) in omitted_ids and not is_dynamic_context(message):
            if note_pending:
                view.append(omission_note(len(frozen.omitted)))
                note_pending = False
            continue
        call_id = str(message.get("tool_call_id") or "")
        if call_id and call_id in frozen.folded and is_tool_result_message(message) \
                and isinstance(message.get("content"), str):
            view.append(_folded_message(message, call_id, frozen.readback))
            continue
        view.append(message)
    return view


def apply(ls: Any, messages: list[dict[str, Any]], scope: str) -> tuple[list[dict[str, Any]], ViewReport | None]:
    """Return (request view, report). Under the limit with nothing frozen: ``messages`` itself."""
    limit = request_limit(ls, scope)
    if limit <= 0:
        return messages, None
    frozen = _frozen(ls)
    tools = ls.openai_tools or None
    factor = meter.factor(scope)
    raw = meter.estimate(messages, tools, cache=frozen.tokens)
    if not frozen.folded and not frozen.omitted and raw * factor <= limit:
        return messages, None

    segments = _omittable_segments(messages, str(getattr(ls.rctx, "task_id", "") or "")) if frozen.omitted or raw * factor > limit else []
    by_task = {tid: seg for tid, seg in segments}
    # Omitted tasks that are no longer omittable (e.g. replaced by a compact summary) drop out.
    frozen.omitted = [tid for tid in frozen.omitted if tid in by_task]

    def omitted_ids() -> set[int]:
        return {id(m) for tid in frozen.omitted for m in by_task[tid]}

    def view_estimate() -> int:
        view = _render(messages, frozen, omitted_ids())
        return meter.estimate(view, tools, cache=frozen.tokens)

    changed = False
    total = view_estimate()
    if total * factor > limit:
        target = limit * HYSTERESIS / factor
        protected = _protected_call_ids(messages)
        dropped = omitted_ids()
        for message in messages:
            if total <= target:
                break
            call_id = str(message.get("tool_call_id") or "")
            content = message.get("content")
            if (not call_id or call_id in frozen.folded or call_id in protected or id(message) in dropped
                    or not is_tool_result_message(message) or not isinstance(content, str)
                    or len(content) < FOLD_MIN_CHARS):
                continue
            frozen.folded.add(call_id)
            changed = True
            before = meter.message_tokens(message)
            after = meter.message_tokens({**message, "content": folded_content(content, call_id, frozen.readback)})
            total -= before - after
        for tid, _segment in segments:
            if total <= target:
                break
            if tid in frozen.omitted:
                continue
            frozen.omitted.append(tid)
            changed = True
            total = view_estimate()

    view = _render(messages, frozen, omitted_ids())
    estimated = meter.estimate(view, tools, cache=frozen.tokens)
    report = ViewReport(scope=scope, limit=limit, estimated=int(estimated * factor),
                        folded=len(frozen.folded), omitted_tasks=len(frozen.omitted), changed=changed)
    if not frozen.folded and not frozen.omitted:
        return messages, report
    return view, report
