"""What of a provider response would reach the user unchanged, and how to swap that text.

Read by after_llm_call handlers that judge the final reply (plugins/reply_quality).
Responses arrive here already normalized by ``llm_call._call_llm_with_retry``:
text tool calls are parsed into ``tool_calls`` there, once.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Literal

from providers.base import ProviderResponse, ToolCall

# Terminal pseudo tools whose ``text`` argument is the delivered reply.
_REPLY_TOOLS = ("finish", "ask")


@dataclass(frozen=True)
class ReplyView:
    text: str
    kind: Literal["plain", "finish", "ask"]
    call_index: int | None  # position of finish/ask in tool_calls


def final_reply(resp: ProviderResponse, node: Any) -> ReplyView | None:
    """The text ``resp`` hands to the user as is, or None.

    None when the response failed, carries inline data, calls a real tool, makes
    several calls or attaches files. Plain text counts only in hybrid output mode
    (tool_only retries it instead of delivering it).
    """
    if not resp.ok or resp.inline_data:
        return None
    calls = resp.tool_calls or []
    if not calls:
        text = (resp.text or "").strip()
        if text and getattr(node, "output_mode", "tool_only") == "hybrid":
            return ReplyView(text=text, kind="plain", call_index=None)
        return None
    if len(calls) != 1 or calls[0].name not in _REPLY_TOOLS:
        return None
    args = calls[0].arguments or {}
    text = args.get("text")
    if not isinstance(text, str) or not text.strip() or args.get("attachment_paths"):
        return None
    return ReplyView(text=text, kind=calls[0].name, call_index=0)


def with_reply_text(resp: ProviderResponse, view: ReplyView, text: str) -> ProviderResponse:
    """A copy of ``resp`` whose delivered text is ``text``; ``resp`` is not modified.

    Provider raw parts are dropped: they hold the original text and would be
    replayed to the model in place of the replacement.
    """
    meta = {k: v for k, v in (resp.provider_meta or {}).items() if k != "raw_parts"}
    if view.kind == "plain":
        return replace(resp, text=text, provider_meta=meta)
    calls = list(resp.tool_calls)
    old = calls[view.call_index]
    calls[view.call_index] = ToolCall(id=old.id, name=old.name, arguments={**old.arguments, "text": text},
                                      extra_content=old.extra_content)
    return replace(resp, tool_calls=calls, provider_meta=meta)
