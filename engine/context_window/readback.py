"""read_tool_result: page a tool result back by tool_call_id.

No archive of its own: tool results are already persisted verbatim (with
tool_call_id) in the session JSONL by ai_step._shadow_write. Lookup order: the
running task's messages, then the child session, the session, and the parent
session (the same sessions this task replays). Other sessions are never read.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .request_view import is_tool_result_message, task_state

TOOL_NAME = "read_tool_result"
MAX_LIMIT = 12000
TASK_BUDGET = 48000
_QUERY_WINDOW = 300
_ARTIFACT_RE = re.compile(r"data/artifacts/tool_results/[^\s\"'\])>]+")


def tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": (
                "Read back the original text of a tool result that was folded in this request "
                f"(the folded note shows its call_id). Pages of at most {MAX_LIMIT} chars; "
                f"at most {TASK_BUDGET} chars per task. With query, returns the passages around matches."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "call_id": {"type": "string", "description": "tool_call_id from the folded note"},
                    "offset": {"type": "integer", "description": "Start character (default 0)"},
                    "limit": {"type": "integer", "description": f"Characters to return (default and max {MAX_LIMIT})"},
                    "query": {"type": "string", "description": "Optional case-insensitive text to search for"},
                },
                "required": ["call_id"],
            },
        },
    }


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _find(store: Any, session_ids: list[str], messages: list[dict[str, Any]], call_id: str) -> tuple[str | None, bool]:
    """(text, summarized) of the tool result ``call_id``; summarized = a compact summary exists."""
    for message in reversed(messages):
        if is_tool_result_message(message) and str(message.get("tool_call_id") or "") == call_id:
            return _text(message.get("content")), False
    summarized = False
    if store is None:
        return None, summarized
    from engine.conversation_store import MessageType

    for sid in session_ids:
        for stored in store.load(sid):
            if stored.role == "tool" and stored.tool_call_id == call_id:
                return _text(stored.content), False
            summarized = summarized or stored.message_type == MessageType.SUMMARY
    return None, summarized


def _query_slices(text: str, query: str, offset: int, limit: int) -> tuple[str, int, int | None]:
    """Passages around matches of ``query`` at or after ``offset``: (text, matches, next_offset)."""
    lowered, needle = text.lower(), query.lower()
    parts: list[str] = []
    used = 0
    count = 0
    pos = lowered.find(needle, offset)
    while pos >= 0:
        start, end = max(0, pos - _QUERY_WINDOW), min(len(text), pos + len(needle) + _QUERY_WINDOW)
        piece = f"[{start}:{end}] " + text[start:end]
        if used + len(piece) > limit and parts:
            return "\n…\n".join(parts), count, pos
        parts.append(piece[:limit])
        used += len(piece)
        count += 1
        pos = lowered.find(needle, end)
    return "\n…\n".join(parts), count, None


def read_tool_result(store: Any, session_ids: list[str], call_id: str, *, offset: int = 0,
                     limit: int = MAX_LIMIT, query: str = "", messages: list[dict[str, Any]] | None = None,
                     workspace_root: Path | None = None, state: dict[str, Any] | None = None) -> dict[str, Any]:
    call_id = str(call_id or "").strip()
    if not call_id:
        return {"ok": False, "error": "call_id is required"}
    offset = max(0, int(offset or 0))
    limit = max(1, min(MAX_LIMIT, int(limit or MAX_LIMIT)))
    query = str(query or "").strip()
    state = state if state is not None else {}
    seen: set = state.setdefault("seen", set())
    key = (call_id, offset, limit, query)
    if key in seen:
        return {"ok": True, "call_id": call_id, "note": "This range was already returned earlier in this task."}
    used = int(state.get("chars", 0))
    if used >= TASK_BUDGET:
        return {"ok": False, "error": f"read_tool_result budget of {TASK_BUDGET} chars per task is used up"}

    text, summarized = _find(store, session_ids, messages or [], call_id)
    if text is None:
        if summarized:
            return {"ok": False, "error": "replaced by compact summary"}
        return {"ok": False, "error": f"no tool result with call_id {call_id!r} in this conversation"}

    limit = min(limit, TASK_BUDGET - used)
    result: dict[str, Any] = {"ok": True, "call_id": call_id, "total_chars": len(text), "offset": offset}
    if query:
        body, matches, next_offset = _query_slices(text, query, offset, limit)
        result["matches"] = matches
    else:
        body = text[offset:offset + limit]
        next_offset = offset + len(body) if offset + len(body) < len(text) else None
    result["content"] = body
    result["next_offset"] = next_offset
    for ref in dict.fromkeys(_ARTIFACT_RE.findall(text)):
        if workspace_root is not None and (Path(workspace_root) / ref).is_file():
            result["full_output"] = f"The full raw output is still available: read_file {ref}"
        else:
            result["full_output"] = ("The raw output exceeded the inline limit; the full text is no longer "
                                     "retained (task artifacts are removed when their task ends).")
    seen.add(key)
    state["chars"] = used + len(body)
    return result


def session_ids(rctx: Any) -> list[str]:
    return list(dict.fromkeys(s for s in (
        getattr(rctx, "child_session_id", ""), getattr(rctx, "session_id", ""), getattr(rctx, "parent_session_id", ""),
    ) if s))


def enabled(node: Any) -> bool:
    from engine.inference.pseudo_tools import control_tool_enabled

    return control_tool_enabled(node, TOOL_NAME)


def ensure_tool(ls: Any) -> bool:
    """Expose read_tool_result to the model once this task has folded something."""
    if not enabled(ls.node):
        return False
    tools = list(ls.openai_tools or [])
    if not any((t.get("function") or {}).get("name") == TOOL_NAME for t in tools if isinstance(t, dict)):
        ls.openai_tools = tools + [tool_spec()]
    if ls.allowed_pseudo_tools is not None:
        ls.allowed_pseudo_tools.add(TOOL_NAME)
    return True


def handle(ls: Any, args: dict[str, Any]) -> dict[str, Any]:
    try:
        offset = int(args.get("offset") or 0)
        limit = int(args.get("limit") or MAX_LIMIT)
    except (TypeError, ValueError):
        return {"ok": False, "error": "offset and limit must be integers"}
    return read_tool_result(
        getattr(ls.rctx, "conversation_store", None), session_ids(ls.rctx), str(args.get("call_id") or ""),
        offset=offset, limit=limit, query=str(args.get("query") or ""), messages=ls.messages,
        workspace_root=ls.rctx.workspace_root, state=task_state(ls).setdefault("readback", {}),
    )
