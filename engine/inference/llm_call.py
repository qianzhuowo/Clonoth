"""LLM 调用（含重试逻辑）。

从 ai_step.py 抽出。依赖 _LoopState、_StreamBuffer。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import replace
from typing import Any

from .stream_buffer import _StreamBuffer
from .call_deadline import CallDeadline
from .thought_signatures import clean_tool_call_id, strip_thought_signatures
# [2026-10-19] DSML 流式过滤：DeepSeek 原生工具标记在未结构化时会混进
# 正文 token 流，必须在 flush 给前端之前就吞掉，否则用户会看到
# <｜DSML｜tool_calls> 之类的协议文本。
from providers.dsml import StreamFilter as _DSMLStreamFilter
from providers.failure import BAD_SIGNATURE, COOLDOWN, EMPTY, QUOTA_KINDS, TOO_LONG, classify, retry_delay
from providers.base import ProviderResponse, ToolCall, sanitize_tool_call_id
from ..attachments import prepare_messages_for_llm
from ..vision import images_allowed, strip_and_describe_images
from ..thinking_leak import clean_response, provider_locator
from ..gateway_error_page import mark_gateway_error_page
from ..protocol import TaskAction, ACTION_CANCELLED, ACTION_FAIL
from .loop_state import _LoopState, _persist_ctx, _short
# message_to_llm 反序列化：在发送 LLM 前做格式转换（role 修正 + 内部字段剥离）
from .tool_format import build_llm_messages, sanitize_control_tool_history
from ..hooks import HookContext, hook_registry
from ..context_window import meter, readback, request_view
# Phase 1: Signal System — 引入信号总线，用于 LLM 调用的可观测性
# 在 while True 循环前发射 llm.call.start，在 return resp 前发射 llm.call.end，
# 在重试路径发射 llm.retry，在不可重试失败时发射 llm.error。
from engine.signals import Signal, get_bus
from engine.signals.types import make_span_id


log = logging.getLogger(__name__)

# Retry waits go through this name so tests can replace it.
_sleep = asyncio.sleep
# How often a running provider call is checked for cancel / preempt / deadline.
_POLL_SEC = 0.3
_clock = time.monotonic


async def _strip_stored_signatures(ls: _LoopState) -> tuple[list[str], int]:
    """Strip thought signatures from the persisted history this task replays:
    its own session plus the session it was branched or forked from."""
    store = getattr(ls.rctx, "conversation_store", None)
    sessions = readback.session_ids(ls.rctx)
    if store is None or not sessions:
        return sessions, 0
    removed = 0
    for sid in sessions:
        try:
            removed += await asyncio.to_thread(store.strip_thought_signatures, sid)
        except Exception as exc:
            log.warning("stripping stored thought signatures of %s failed: %s", sid, exc)
    return sessions, removed


def _observing(attempt):
    """Audit capture context for the provider task (nothing when auditing is off)."""
    return attempt.observing() if attempt is not None else contextlib.nullcontext()


async def _cancel_call(task: "asyncio.Task") -> None:
    """Cancel a provider call and wait until it has finished unwinding.

    Cancelling the task raises CancelledError inside the provider's ``await``
    on httpx, whose context managers then close the response and release or
    drop the connection; waiting here means nothing is left running afterwards.
    """
    if task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception:
        pass


def _failure_fields(failure, resp) -> dict[str, Any]:
    """Failure details carried by llm_retry / llm.retry / llm.error."""
    fields: dict[str, Any] = {
        "failure_kind": failure.kind if failure else "",
        "retry_after_sec": failure.retry_after_sec if failure else None,
    }
    deadline_kind = (resp.provider_meta or {}).get("deadline_kind")
    if deadline_kind:
        fields["deadline_kind"] = deadline_kind
    return fields


_REASONING_KEYS = ("reasoning_content", "reasoning", "thinking")
_USAGE_KEYS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "cached_prompt_tokens", "cache_write_prompt_tokens", "reasoning_tokens",
)


def _add_usage(rctx: Any, usage: dict[str, int] | None) -> None:
    """Add one request's token usage to the task total (RunContext.total_usage)."""
    if not isinstance(usage, dict):
        return
    total = rctx.total_usage
    for key in _USAGE_KEYS:
        if key in usage:
            total[key] = total.get(key, 0) + usage[key]


def _foreign_tool_call_id(tc_id: Any) -> Any:
    """A tool call id as another channel may receive it: without the signature suffix
    an OpenAI-compatible gateway encoded into it, restricted to ``[A-Za-z0-9_-]``."""
    return sanitize_tool_call_id(clean_tool_call_id(tc_id)) if isinstance(tc_id, str) else tc_id


def drop_foreign_reasoning(messages: list[dict[str, Any]], channel: str, model: str) -> list[dict[str, Any]]:
    """Provider-opaque data is only valid for the channel + model that produced it.

    Assistant turns recorded on this channel + model go out verbatim, tool call ids
    included (LiteLLM encodes Gemini thought signatures into them). Turns recorded
    with another channel/model (or with no provenance) keep their text and tool
    calls; thought signatures, raw provider parts and reasoning are removed and
    tool call ids are normalized. A tool result follows its call: its
    ``tool_call_id`` is normalized the same way unless the call is this channel's own.
    """
    out: list[dict[str, Any]] = []
    own_ids: set[str] = set()
    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            tc_id = msg.get("tool_call_id")
            if isinstance(tc_id, str) and tc_id not in own_ids and _foreign_tool_call_id(tc_id) != tc_id:
                msg = {**msg, "tool_call_id": _foreign_tool_call_id(tc_id)}
            out.append(msg)
            continue
        if role != "assistant":
            out.append(msg)
            continue
        key = "_meta" if isinstance(msg.get("_meta"), dict) else "meta"
        meta = msg.get(key) if isinstance(msg.get(key), dict) else {}
        if channel and meta.get("channel") == channel and meta.get("model") == model:
            own_ids.update(str(tc["id"]) for tc in msg.get("tool_calls") or []
                           if isinstance(tc, dict) and tc.get("id"))
            out.append(msg)
            continue
        clean = {k: v for k, v in msg.items() if k not in _REASONING_KEYS}
        if meta:
            clean[key] = {k: v for k, v in meta.items()
                          if k not in ("metadata", "reasoning", "has_reasoning", "thought_summary")}
        if isinstance(msg.get("tool_calls"), list):
            clean["tool_calls"] = [
                {**{k: v for k, v in tc.items() if k != "extra_content"},
                 **({"id": _foreign_tool_call_id(tc["id"])} if "id" in tc else {})}
                if isinstance(tc, dict) else tc
                for tc in msg["tool_calls"]
            ]
        out.append(clean)
    return out


def _build_messages_for_provider(
    messages: list[dict[str, Any]],
    formatter: Any,
    provider: Any,
) -> list[dict[str, Any]]:
    """Build the message view that should be handed to the provider."""
    messages = [{k: v for k, v in message.items() if k != "response_info"} for message in messages]
    messages = drop_foreign_reasoning(messages, str(getattr(provider, "channel_id", "") or ""),
                                      str(getattr(provider, "model", "") or ""))
    # Dynamic context stays where it was emitted; moving it on later steps
    # invalidates the provider's cached prefix and tool-call pairing positions.
    provider_name = getattr(provider, "name", "") or ""
    formatter_mode = getattr(formatter, "mode", "") if formatter else ""
    if provider_name in {"openai-responses", "gemini", "gemini-vertex", "gemini-aistudio"} and formatter_mode in {"native", "fake-native"}:
        return [dict(msg) for msg in sanitize_control_tool_history(messages) if not msg.get("_ephemeral")]
    return build_llm_messages(messages, formatter) if formatter else messages


# ---------------------------------------------------------------------------
#  LLM 调用（含重试）
# ---------------------------------------------------------------------------

async def call_provider_once(ls: _LoopState, step: int, provider: Any, *, messages=None, reason: str = ""):
    """Implementation of after_llm_call's call_provider capability.

    A local call view reuses the request pipeline, without changing the default
    provider or exposing private loop state to the plugin. No recursive hooks:
    after_llm_call is fired only by the outer inference loop. ``reason`` (why the
    response is being replaced, e.g. "fallback") goes to the first attempt's audit
    record as ``replace_reason``; ``from_request_id`` links the replaced request.
    """
    call = replace(ls, provider=provider, messages=ls.messages if messages is None else messages,
                   use_stream=ls.use_stream, retry_max=0,
                   replaces_request_id=ls.rctx.current_llm_request_id, replace_reason=reason)
    # A replacement call does not tighten the request limit again.
    call._context_tightened = True
    # Image policy of a replacement call follows the replacement model's capability.
    call._replacement_call = True
    try:
        return await _call_llm_with_retry(call, step)
    finally:
        ls.preempt_after_step = call.preempt_after_step
        ls.preempt_inject_info = call.preempt_inject_info
        if call._reasoning_started_iso:
            ls._reasoning_started_iso = call._reasoning_started_iso
        if call._reasoning_ended_iso:
            ls._reasoning_ended_iso = call._reasoning_ended_iso
        ls._signatures_stripped = ls._signatures_stripped or call._signatures_stripped


async def _llm_messages_for_call(ls: _LoopState) -> list[dict[str, Any]]:
    """Provider-ready messages: request view, format, image policy, then file:// images.

    engine.context_window.request_view keeps the request under the hard limit
    without touching ls.messages. Models that cannot see images get them replaced
    by vision-model descriptions (engine.vision) before any base64 encoding happens.
    """
    scope = meter.scope_of(ls.provider)
    meter.restore(scope, ls.messages)
    view, report = request_view.apply(ls, ls.messages, scope)
    request_view.task_state(ls)["report"] = report
    if report is not None and report.folded:
        readback.ensure_tool(ls)
    if report is not None and report.changed:
        await ls.rctx.emit_event("context_request_view", {
            "node_id": ls.node.id, "task_id": ls.rctx.task_id, **report.event_payload(),
        })
    formatted = _build_messages_for_provider(view, ls.formatter, ls.provider)
    model = str(getattr(ls.provider, "model", "") or "")
    if not images_allowed(ls.node, model, ls.rctx.workspace_root,
                          replacement_call=getattr(ls, "_replacement_call", False)):
        formatted = await strip_and_describe_images(formatted, ls.rctx.workspace_root)
    return prepare_messages_for_llm(formatted, ls.rctx.workspace_root)


async def _request_messages(ls: _LoopState, step: int):
    """The messages of one provider request, after before_llm_call; or the hook's TaskAction."""
    llm_messages = await _llm_messages_for_call(ls)
    # [AutoC 2026-08-24] before_llm_call：请求级消息变换点。
    # Why: @文件引用等内容需要“落库保持字面量、出站前展开”的语义，此前没有
    # 这个时机（before_prompt_build 只在初始组装时触发一次）。How: 在 L2
    # 格式化与图片解析之后、provider 调用之前触发，ctx.messages 是本次请求
    # 的产物（每次新建），handler 改写不影响 ls.messages 与 JSONL。Purpose:
    # 请求级变换（引用展开、脱敏）与持久化解耦。
    _llm_hook_ctx = HookContext(
        messages=llm_messages,
        tools=[],
        node=ls.node,
        provider=ls.provider,
        rctx=ls.rctx,
        step=step,
        extra={
            "workspace_root": ls.rctx.workspace_root,
            # session 级工作区（runner 启动时从 supervisor 拉取，可能为 None）。
            # 引用展开等语义上属于会话的变换应优先用它，与前端 session 级
            # 文件树/文件读端点保持同一基准。
            "workspace": ls.rctx.workspace,
        },
    )
    _llm_hook_result = await hook_registry.afire("before_llm_call", _llm_hook_ctx)
    if _llm_hook_result.action is not None:
        return _llm_hook_result.action
    return _llm_hook_ctx.messages


async def _call_llm_with_retry(ls: _LoopState, step: int):
    """LLM 调用（含重试）。

    返回值：
      - ProviderResponse: 正常完成
      - TaskAction(CANCELLED): 被取消
      - None: 思考阶段被 preempt 截断，partial message 已丢弃
    """
    from engine.builtin.preempt import is_preempt_deferred_for_output_reject

    # 注意：不能修改 ls.messages 本身，它是运行时状态；请求视图、格式转换、
    # 图片策略都只作用于本次请求的副本。
    llm_messages = await _request_messages(ls, step)
    if isinstance(llm_messages, TaskAction):
        return llm_messages
    # Read after the view: a first fold adds read_tool_result to ls.openai_tools.
    tools_arg = ls.openai_tools if ls.openai_tools else None
    # engine.context_window: estimate what is actually sent (after before_llm_call)
    # so the provider's prompt_tokens calibrates the same quantity.
    _ctx_scope = meter.scope_of(ls.provider)
    _ctx_est = meter.estimate(llm_messages, tools_arg)

    resp = None
    _retry_attempt = 0

    # Phase 1: Signal System — 初始化信号总线，发射 llm.call.start
    # 不使用 span 上下文管理器，避免整个函数体缩进变动。
    # 手动在关键路径发射 start/end/retry/error 信号。
    _bus = get_bus()
    _span_id = make_span_id()
    _sig_payload = {"model": getattr(ls.provider, 'model', 'unknown'), "provider": type(ls.provider).__name__}
    _sig_t0 = time.monotonic()
    _bus.emit(Signal(name="llm.call.start", payload=_sig_payload, span_id=_span_id))
    # engine.channel_cooldown: checked here only, before every attempt (fallback
    # replacement calls come through call_provider_once into this same loop).
    _cooldowns = ls.cooldowns
    _scope = str(getattr(ls.provider, "cooldown_scope", "") or "") if _cooldowns is not None else ""
    # engine.llm_audit: one record per attempt, written below after classify().
    _attempt_no = 0
    _prev_request_id = ls.replaces_request_id
    request_id = ""

    while True:
        _cooling = _cooldowns.remaining(_scope) if _scope else 0.0
        if _cooling > 0:
            _bus.emit(Signal(name="llm.cooldown.skip", payload={
                **_sig_payload, "scope": _scope, "remaining_sec": round(_cooling, 1),
            }, span_id=_span_id))
            resp = ProviderResponse(
                ok=False, status_code=429,
                error=f"channel {_scope} is cooling down ({_cooling:.0f}s left)",
                provider_meta={"failure_kind": COOLDOWN},
            )
            failure = classify(resp)
            break

        # [AutoC 2026-06-04] Why: retries and multi-step tasks can issue several
        # provider requests under one task id. How: create a fresh request id at the
        # start of each actual provider call attempt, before any stream delta can be
        # emitted. Purpose: all realtime blocks from this attempt share one card key.
        request_id = ls.rctx.begin_llm_request()
        _attempt_no += 1
        _audit = ls.audit.attempt(
            request_id=request_id, from_request_id=_prev_request_id,
            replace_reason=ls.replace_reason if _attempt_no == 1 else "",
            task_id=ls.rctx.task_id, session_id=str(getattr(ls.rctx, "session_id", "") or ""),
            node_id=ls.node.id, step=step, attempt=_attempt_no,
            channel_id=str(getattr(ls.provider, "channel_id", "") or ""),
            channel_scope=str(getattr(ls.provider, "cooldown_scope", "") or ""),
            provider=str(getattr(ls.provider, "name", "") or type(ls.provider).__name__),
            model=str(getattr(ls.provider, "model", "") or ""),
            context={"estimated_tokens": _ctx_est, "scope": _ctx_scope},
        ) if ls.audit is not None else None
        _prev_request_id = request_id
        text_buf: _StreamBuffer | None = None
        think_buf: _StreamBuffer | None = None
        # Streaming: first output / stall limits; non-streaming: the whole call.
        deadline = CallDeadline(
            first_output_sec=ls.first_output_timeout if ls.use_stream else 0.0,
            stall_sec=ls.stream_stall_timeout if ls.use_stream else 0.0,
            whole_sec=0.0 if ls.use_stream else ls.chat_response_timeout,
            clock=_clock,
        )

        # ---- 流式调用 ----
        if ls.use_stream:
            text_buf = _StreamBuffer(ls.rctx, ls.node.id, "text", request_id=request_id)
            think_buf = _StreamBuffer(ls.rctx, ls.node.id, "thinking", request_id=request_id)
            _is_deepseek = getattr(ls.provider, "name", "") == "deepseek"
            _dsml_filter = _DSMLStreamFilter() if _is_deepseek else None

            # Provider callbacks fire only for model content (text / thinking /
            # tool-call deltas); they are the one place that feeds the deadline.
            async def _on_text_filtered(chunk: str) -> None:
                """把 DSML 标记从实时文本流里剔除后再交给缓冲区（仅对 DeepSeek 启用）。"""
                if chunk:
                    deadline.touch()
                if _dsml_filter is not None:
                    kept = _dsml_filter.push(chunk)
                    if kept:
                        await text_buf.push(kept)
                else:
                    await text_buf.push(chunk)

            async def _on_thinking(chunk: str) -> None:
                if chunk:
                    deadline.touch()
                await think_buf.push(chunk)

            async def _emit_tool_delta(payload: dict[str, Any]) -> None:
                # [tool-stream 2026-05-19] 将 provider 的工具调用增量接入 RunContext 事件流。
                # 原因：provider 现在能实时解析 tool_call 参数，但 supervisor 只认识 emit_event。
                # 做法：复制 payload，补充 node_id/task_id 后以 tool_call_delta 事件发送。
                # 目的：tool_call 与 text/thinking 一样通过 supervisor 和前端 WebSocket 流动。
                # [AutoC 2026-06-17] Why: text/thinking buffers flush by time/size, while
                # tool deltas are emitted immediately. If a provider emits reasoning/text
                # and then a tool call within the buffer window, the Web UI receives the
                # tool block first and the preceding stream block only at stream end. How:
                # flush both stream buffers immediately before every provider tool delta.
                # Purpose: the visible block order follows provider order: thinking/text
                # before the tool that was decided after them.
                deadline.touch()
                await text_buf.flush()
                await think_buf.flush()
                event_payload = dict(payload or {})
                event_payload.setdefault("node_id", ls.node.id)
                event_payload.setdefault("task_id", ls.rctx.task_id)
                event_payload.setdefault("llm_request_id", request_id)
                await ls.rctx.emit_event("tool_call_delta", event_payload)

            with _observing(_audit):
                call_task = asyncio.create_task(ls.provider.chat_stream(
                    messages=llm_messages,
                    tools=tools_arg,
                    on_text=_on_text_filtered,
                    on_thinking=_on_thinking,
                    on_tool_delta=_emit_tool_delta,
                ))
        else:
            # ---- 非流式调用（可取消） ----
            with _observing(_audit):
                call_task = asyncio.create_task(ls.provider.chat(messages=llm_messages, tools=tools_arg))

        async def _abort_attempt(reason: str = "") -> None:
            """Stop this attempt: cancel the provider call (which closes its HTTP
            request / stream), flush what was already streamed and close the card.
            ``reason`` (a deadline kind) also tells the UI the partial output is void."""
            await _cancel_call(call_task)
            if text_buf is not None:
                await text_buf.flush()
                await think_buf.flush()
                if text_buf.flushed_any or think_buf.flushed_any:
                    # [refactor 2026-04-18] has_thinking → has_reasoning 事件字段对齐
                    await ls.rctx.emit_event("stream_end", {
                        "node_id": ls.node.id,
                        "llm_request_id": request_id,
                        "has_text": text_buf.flushed_any,
                        "has_reasoning": think_buf.flushed_any,
                    })
            if reason:
                await ls.rctx.emit_event("llm_request_aborted", {
                    "node_id": ls.node.id, "task_id": ls.rctx.task_id,
                    "llm_request_id": request_id, "reason": reason,
                })

        _deadline_hit = ""
        try:
            while True:
                done, _ = await asyncio.wait({call_task}, timeout=_POLL_SEC)
                if call_task in done:
                    resp = call_task.result()
                    break
                if await ls.rctx.check_cancelled():
                    await _abort_attempt()
                    await ls.rctx.emit_event("cancel_acknowledged", {"node_id": ls.node.id, "task_id": ls.rctx.task_id, "step": step})
                    # Phase 1: Signal — 取消时也发射 end 信号
                    _elapsed = round((time.monotonic() - _sig_t0) * 1000, 1)
                    _bus.emit(Signal(name="llm.call.end", payload={**_sig_payload, "elapsed_ms": _elapsed, "cancelled": True}, span_id=_span_id))
                    # [硬取消-场景2] 流式输出中取消：不将未完成的 assistant 消息存入 history。
                    # 调用方 ai_step.py 收到 TaskAction 后直接 return，
                    # 不执行 messages.append / _shadow_write，history 停留在上一轮完整状态。
                    return TaskAction(action=ACTION_CANCELLED, node_id=ls.node.id)
                _deadline_hit = deadline.expired() or ""
                if _deadline_hit:
                    await _abort_attempt(_deadline_hit)
                    resp = deadline.failure_response(_deadline_hit)
                    log.warning("llm call hit %s deadline (node=%s step=%s): %s",
                                _deadline_hit, ls.node.id, step, resp.error)
                    break
                if not ls.preempt_after_step and ls.preempt_inject_info is None and not is_preempt_deferred_for_output_reject(ls):
                    _pi = await ls.rctx.check_preempted()
                    if _pi.get("preempted"):
                        if _pi.get("message"):
                            ls.preempt_inject_info = _pi
                            # -------------------------------------------------------
                            # Preempt V3 需求1: 思考阶段截断
                            # 如果 LLM 尚未产出任何 text token（仍在 thinking 阶段
                            # 或尚未开始输出），立即截断流式输出，丢弃这条不完整的
                            # assistant message（不存历史），让主循环在下一轮迭代
                            # 由 _inject_preempt_message 注入 preempt 消息后重新推理。
                            # text 阶段已开始输出时，维持现行等待逻辑不变（等流结束）。
                            # 与 cancel 的区别：返回后不终止 task，回到主循环继续。
                            # -------------------------------------------------------
                            if text_buf is not None and not text_buf.flushed_any and text_buf.is_empty:
                                await _abort_attempt()
                                await ls.rctx.emit_event("preempt_thinking_truncated", {
                                    "node_id": ls.node.id,
                                    "task_id": ls.rctx.task_id,
                                    "step": step,
                                })
                                # Signal System: 发射 llm.call.end 标记截断
                                _elapsed = round((time.monotonic() - _sig_t0) * 1000, 1)
                                _bus.emit(Signal(name="llm.call.end", payload={
                                    **_sig_payload, "elapsed_ms": _elapsed,
                                    "preempt_truncated": True,
                                }, span_id=_span_id))
                                # 返回 None 通知 ai_step 跳过本次响应处理，
                                # 直接 continue 到主循环顶部重新推理
                                return None
                        else:
                            ls.preempt_after_step = True
        finally:
            # Never leave the provider call running: covers the worker task itself
            # being cancelled and exceptions raised while waiting.
            await _cancel_call(call_task)

        if text_buf is not None and not _deadline_hit:
            if _dsml_filter is not None:
                tail = _dsml_filter.finish()
                if tail:
                    await text_buf.push(tail)
            await text_buf.flush()
            await think_buf.flush()
            # [thinking-time 2026-06-01] Record precise reasoning timing on LoopState.
            # reasoning_started = first thinking token; reasoning_ended = first text token
            # (thinking always precedes text in all providers).
            if think_buf.flushed_any:
                ls._reasoning_started_iso = think_buf.first_push_iso
                if text_buf.first_push_at is not None:
                    ls._reasoning_ended_iso = text_buf.first_push_iso
                else:
                    # No text output — thinking lasted until stream end
                    import datetime as _dt_rc
                    ls._reasoning_ended_iso = _dt_rc.datetime.now(_dt_rc.timezone.utc).isoformat()
            if text_buf.flushed_any or think_buf.flushed_any:
                # [refactor 2026-04-18] has_thinking → has_reasoning 事件字段对齐
                await ls.rctx.emit_event("stream_end", {
                    "node_id": ls.node.id,
                    "llm_request_id": request_id,
                    "has_text": text_buf.flushed_any,
                    "has_reasoning": think_buf.flushed_any,
                })

        assert resp is not None

        # Normalize the reply once per attempt, before it is classified: tool calls
        # written as text become structured calls, then thinking written into the
        # visible reply moves to reasoning (engine.thinking_leak). A reply that was
        # only thinking becomes empty and is retried below.
        if resp.ok:
            resp = await _normalize_reply(ls, resp, request_id, step)
        if mark_gateway_error_page(resp):
            log.warning("gateway error page treated as failure (node=%s step=%s): %s", ls.node.id, step, resp.error)

        # ---- 重试判定（providers.failure 是唯一的分类入口） ----
        failure = classify(resp)
        # Every actual request is billed, whatever happens to its response next
        # (retried, rejected by a hook, replaced by fallback).
        _add_usage(ls.rctx, resp.usage)
        if failure is None:
            meter.observe(_ctx_scope, _ctx_est, (resp.usage or {}).get("prompt_tokens"))
            _report = request_view.task_state(ls).get("report")
            request_view.task_state(ls)["request"] = {
                "est": _ctx_est, "folded": _report.folded if _report is not None else 0, "scope": _ctx_scope,
            }
        if _audit is not None:
            await _audit.finish(resp, failure, first_output_ms=deadline.first_output_ms())
        if _scope:
            if failure is None:
                _cooldowns.clear(_scope)
            elif failure.kind in QUOTA_KINDS:
                _cool_sec = _cooldowns.record(_scope, failure.kind, failure.retry_after_sec)
                if _cool_sec:
                    _bus.emit(Signal(name="llm.cooldown.set", payload={
                        **_sig_payload, "scope": _scope, "failure_kind": failure.kind,
                        "cooldown_sec": round(_cool_sec, 1), "retry_after_sec": failure.retry_after_sec,
                    }, span_id=_span_id))
        _retry_reason = ""
        _delay = None
        if failure is not None and _retry_attempt < ls.retry_max:
            _delay = retry_delay(failure, _retry_attempt + 1, initial=ls.retry_initial_delay,
                                 backoff=ls.retry_backoff, max_delay=ls.retry_max_delay,
                                 max_wait=ls.retry_max_wait)
            if _delay is not None:
                _retry_reason = "empty_response" if failure.kind == EMPTY else (resp.error or "unknown")
            elif failure.retry_same:
                log.warning("retry wait %.0fs exceeds max_wait_sec; giving up on this channel (node=%s step=%s)",
                            failure.retry_after_sec or 0, ls.node.id, step)

        if _delay is not None:
            _retry_attempt += 1
            await ls.rctx.emit_event("llm_retry", {
                "node_id": ls.node.id,
                "step": step,
                "attempt": _retry_attempt,
                "max_retries": ls.retry_max,
                "delay_sec": round(_delay, 2),
                "error": _retry_reason,
                "status_code": resp.status_code,
                "llm_request_id": request_id,
                **_failure_fields(failure, resp),
            })
            # Phase 1: Signal — 发射重试信号（与现有 emit_event 并行）
            _bus.emit(Signal(
                name="llm.retry",
                payload={**_sig_payload, "attempt": _retry_attempt, "error": _retry_reason,
                         "error_type": "retryable", "status_code": resp.status_code,
                         **_failure_fields(failure, resp)},
                span_id=_span_id,
            ))
            _waited = 0.0
            while _waited < _delay:
                _sleep_step = min(0.5, _delay - _waited)
                await _sleep(_sleep_step)
                _waited += _sleep_step
                if await ls.rctx.check_cancelled():
                    await ls.rctx.emit_event("cancel_acknowledged", {
                        "node_id": ls.node.id, "task_id": ls.rctx.task_id, "step": step,
                    })
                    # Phase 1: Signal — 重试等待期间取消，发射 end 信号
                    _elapsed = round((time.monotonic() - _sig_t0) * 1000, 1)
                    _bus.emit(Signal(name="llm.call.end", payload={**_sig_payload, "elapsed_ms": _elapsed, "cancelled": True}, span_id=_span_id))
                    return TaskAction(action=ACTION_CANCELLED, node_id=ls.node.id)
                if not ls.preempt_after_step and ls.preempt_inject_info is None and not is_preempt_deferred_for_output_reject(ls):
                    _pi_r = await ls.rctx.check_preempted()
                    if _pi_r.get("preempted"):
                        if _pi_r.get("message"):
                            ls.preempt_inject_info = _pi_r
                        else:
                            ls.preempt_after_step = True
            resp = None
            continue  # 重试

        # empty_response retries exhausted → mark as failed so
        # fallback_provider can pick it up instead of looping forever.
        if failure is not None and failure.kind == EMPTY and resp.ok:
            resp.ok = False
            resp.error = "empty response from provider"
            resp.provider_meta["failure_kind"] = EMPTY

        # A rejected thought signature: strip every signature from this request, the
        # task's history (shared with fallback calls) and the stored session, then
        # resend once on this channel. Not counted as a retry: the request differs.
        # If it fails again the failure stands and the fallback chain takes over.
        if failure is not None and failure.kind == BAD_SIGNATURE and not ls._signatures_stripped:
            ls._signatures_stripped = True
            llm_messages, _req_removed = strip_thought_signatures(llm_messages)
            _ctx_est = meter.estimate(llm_messages, tools_arg)
            _stripped, _ = strip_thought_signatures(ls.messages)
            ls.messages[:] = _stripped
            _sessions, _hist_removed = await _strip_stored_signatures(ls)
            log.warning("thought signature rejected (node=%s step=%s); resending without signatures "
                        "(request=%d, history=%d)", ls.node.id, step, _req_removed, _hist_removed)
            _bus.emit(Signal(name="llm.signature.stripped", payload={
                **_sig_payload, "session_id": _sessions[0] if _sessions else "",
                "session_ids": _sessions, "request_removed": _req_removed, "history_removed": _hist_removed,
            }, span_id=_span_id))
            resp = None
            continue

        # TOO_LONG: cap this channel/model at 85% of the rejected request (process
        # memory, 1 h) and rebuild the request view once per task; only resend when
        # the view actually shrank.
        if failure is not None and failure.kind == TOO_LONG and not ls._context_tightened:
            ls._context_tightened = True
            request_view.tighten(_ctx_scope, meter.calibrated(_ctx_scope, _ctx_est))
            rebuilt = await _request_messages(ls, step)
            if isinstance(rebuilt, TaskAction):
                return rebuilt
            _report = request_view.task_state(ls).get("report")
            if _report is not None and _report.changed:
                llm_messages = rebuilt
                tools_arg = ls.openai_tools if ls.openai_tools else None
                _ctx_est = meter.estimate(llm_messages, tools_arg)
                resp = None
                continue

        break  # 成功或不可重试，退出重试循环

    # Phase 1: Signal — 循环结束，发射 llm.call.end 信号
    # 此时 resp 可能是成功响应，也可能是不可重试的失败响应
    _elapsed = round((time.monotonic() - _sig_t0) * 1000, 1)
    resp.provider_meta["_elapsed_ms"] = _elapsed
    _end_payload = {**_sig_payload, "elapsed_ms": _elapsed, "attempt": _retry_attempt + 1, "ok": resp.ok,
                    "request_id": request_id}
    if not resp.ok:
        _end_payload["error"] = resp.error or "unknown"
        # Phase 1: Signal — 不可重试错误，额外发射 llm.error 信号
        _bus.emit(Signal(
            name="llm.error",
            payload={**_sig_payload, "error": resp.error or "unknown", "retryable": False,
                     "status_code": resp.status_code, **_failure_fields(failure, resp)},
            span_id=_span_id,
        ))
    _bus.emit(Signal(name="llm.call.end", payload=_end_payload, span_id=_span_id))

    return resp


async def _normalize_reply(ls: _LoopState, resp: ProviderResponse, request_id: str, step: int) -> ProviderResponse:
    """The one normalization of a successful provider response.

    Done once per provider call, here, so the main call, retries, fallback and
    other replacement calls all hand after_llm_call the same normalized shape.
    When the visible text changed, the cleaned text replaces the streamed one in
    the frontend (stream_text_final).
    """
    raw_text = resp.text
    if not resp.tool_calls and ls.formatter is not None:
        resp = _parse_text_tool_calls(ls, resp)
    locate = provider_locator(ls.provider, lambda usage: _add_usage(ls.rctx, usage))
    if await clean_response(resp, locate=locate):
        log.warning("leaked thinking moved to reasoning (node=%s step=%s)", ls.node.id, step)
    if resp.text != raw_text and (resp.text or "").strip() and ls.use_stream:
        await ls.rctx.emit_event("stream_text_final", {
            "node_id": ls.node.id,
            "task_id": ls.rctx.task_id,
            "llm_request_id": request_id,
            "text": resp.text,
        })
    return resp


def _parse_text_tool_calls(ls: _LoopState, resp: ProviderResponse) -> ProviderResponse:
    """Tool calls the model wrote as text (json tool mode) become structured calls."""
    parsed = ls.formatter.parse_tool_calls(resp)
    if not parsed:
        return resp
    clean_text = ls.formatter.get_plain_text(resp)
    return ProviderResponse(
        ok=True,
        text=clean_text,
        tool_calls=[ToolCall(id=p.id, name=p.name, arguments=p.arguments) for p in parsed],
        reasoning=resp.reasoning,
        thought_summary=resp.thought_summary,
        status_code=resp.status_code,
        usage=resp.usage,
        inline_data=resp.inline_data,
        provider_meta=resp.provider_meta,
    )


def _build_failure_action(ls: _LoopState, resp, step: int, retry_attempt: int = 0) -> TaskAction:
    """LLM 调用失败（重试耗尽），构建 FAIL action。"""
    _fail_msg = resp.error or "LLM call failed"
    if retry_attempt > 0:
        _fail_msg = f"{_fail_msg} (retried {retry_attempt} times)"
    ctx_ref = _persist_ctx(ls, step + 1)
    return TaskAction(
        action=ACTION_FAIL, node_id=ls.node.id,
        error=_fail_msg,
        context_ref=ctx_ref,
    )
