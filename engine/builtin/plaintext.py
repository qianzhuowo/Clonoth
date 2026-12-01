from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from engine.conversation_store import MessageType
# Why: engine.builtin handlers must not depend on the hook package after relocation.
# How: return a local HookResult-compatible shape instead. Purpose: avoid
# cycles while keeping the existing hook registry duck-typed.
from .result import hook_result
from engine.inference.loop_state import _persist_ctx, _short
from engine.inference.message_model import MessageMeta, set_message_meta
from engine.protocol import ACTION_FAIL, ACTION_FINISH, ACTION_PREEMPTED, TaskAction
from engine.prompt_segments import whole


# Why: the built-in loader discovers handlers from per-file metadata.
# How: declare the handler class, hook methods, and priority in one place.
# Purpose: remove central hard-coded registration while keeping this handler self-describing.
PLUGIN_META = {
    "handler_class": "PlaintextRetryHandler",
    "hook_points": [
        ("before_response", "handle"),
    ],
    "priority": 0,
}


class PlaintextRetryHandler:
    """Handle model responses that contain no tool calls."""

    name = "plaintext_retry"
    priority = 0

    async def handle(self, ctx: Any) -> Any | None:
        """Apply legacy hybrid and tool-only plaintext behavior.

        Why: plaintext handling was hard-coded after each LLM response. How: use
        the loop state and ProviderResponse in HookContext to retry, fail, or
        create an implicit finish action. Purpose: preserve output-mode behavior
        while moving it to before_response.
        """
        ls = ctx.extra.get("loop_state")
        resp = ctx.response
        if ls is None or resp is None:
            return None

        text = (getattr(resp, "text", None) or "").strip()
        if not text:
            return None

        from .preempt import (
            is_preempt_deferred_for_output_reject,
            is_user_entry_task,
            yield_reply_to_pending_message,
        )

        if ls.node.output_mode == "hybrid" and (
            is_user_entry_task(ls) or is_preempt_deferred_for_output_reject(ls)
        ):
            # The draft is not kept: the next step injects the waiting input and answers everything.
            if await yield_reply_to_pending_message(ls):
                return hook_result(modified=True)
            return hook_result(action=_build_implicit_finish(ctx, ls, resp, text))

        if ls.preempt_after_step:
            ctx_ref = _persist_ctx(ls, ctx.step + 1)
            return hook_result(action=TaskAction(
                action=ACTION_PREEMPTED,
                node_id=ls.node.id,
                context_ref=ctx_ref,
            ))

        has_broken_tool_markup = (
            "<<<TOOL_CALL>>>" in text
            or "<<<END_TOOL_CALL>>>" in text
            or "DSML" in text
        )
        if getattr(ls.node, "output_mode", "tool_only") == "hybrid" and not has_broken_tool_markup:
            return hook_result(action=_build_implicit_finish(ctx, ls, resp, text))

        ls.plaintext_retry_count += 1
        if ls.plaintext_retry_count <= ls.plaintext_retry_max:
            retry_hint = ls.formatter.build_retry_hint()
            ls.messages.append(whole({
                "role": "user",
                "content": retry_hint,
                "_retry_hint": True,
            }, "runtime", label="纯文本重试提示", owner="plaintext", ref={"owner": "plaintext"}))
            ls.use_stream = ls.streaming
            return hook_result(modified=True)

        ctx_ref = _persist_ctx(ls, ctx.step + 1)
        return hook_result(action=TaskAction(
            action=ACTION_FAIL,
            node_id=ls.node.id,
            error=f"The model did not use the finish tool; bare text is not accepted by the kernel as a valid ending. Raw text: {_short(text, 200)}",
            context_ref=ctx_ref,
        ))


def _build_implicit_finish(ctx: Any, ls: Any, resp: Any, text: str) -> TaskAction:
    """Build the same implicit finish action used by hybrid output mode."""
    from engine.inference.ai_step import _shadow_write

    assistant_msg = ls.formatter.build_assistant_message(resp, text, [])
    provider_name = (ls.rctx.response_info or {}).get("provider") or getattr(ls.provider, "name", "") or "unknown"
    provider_meta = getattr(resp, "provider_meta", None)
    reasoning_text = getattr(resp, "reasoning", None) or ""
    implicit_meta = MessageMeta(
        provider=provider_name,
        channel=(ls.rctx.response_info or {}).get("channel") or getattr(ls.provider, "channel_id", "") or "",
        model=(ls.rctx.response_info or {}).get("model") or getattr(ls.provider, "model", "") or "",
        tool_mode=getattr(ls.node, "tool_mode", "fake-native"),
        message_type="assistant",
        timestamp=datetime.now(timezone.utc).isoformat(),
        llm_request_id=getattr(ls.rctx, "current_llm_request_id", ""),
        metadata={provider_name: provider_meta} if provider_meta else {},
        tool_call_ids=[],
        reasoning=reasoning_text,
        has_reasoning=bool(reasoning_text),
        thought_summary=getattr(resp, "thought_summary", None) or "",
        usage=dict(ls.last_usage) if ls.last_usage else {},
        context=dict(ls.last_context or {}),
    )
    set_message_meta(assistant_msg, implicit_meta)
    ls.messages.append(assistant_msg)
    _shadow_write(ls, assistant_msg, MessageType.ASSISTANT)

    ctx_ref = _persist_ctx(ls, ctx.step + 1)
    return TaskAction(
        action=ACTION_FINISH,
        node_id=ls.node.id,
        result={
            "text": text,
            "attachments": [],  # [AutoC 2026-08-06] 隐式 finish 不自动带附件，附件通过 intermediate_reply 显式传递
            "implicit_finish": True,
        },
        context_ref=ctx_ref,
    )
