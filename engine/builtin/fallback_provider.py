"""Fallback Provider Plugin — auto-switch to backup API on primary failure.

Why: when the primary LLM provider exhausts retries (429/5xx), the task fails
with no recourse. How: hook into after_llm_call, take over failures that
providers.failure.classify marks try_next, and replay the same request against
fallback providers listed in data/config.yaml. Purpose: improve availability
without modifying core llm_call.py or ai_step.py.
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .result import hook_result
import clonoth_channels as chn
from clonoth_runtime import load_runtime_config
from engine.channel_cooldown import cooldown_scope
from engine.model import channel_provider, create_provider, provider_options_for
from engine.protocol import TaskAction
from engine.vision import model_has_vision
from providers.failure import classify


logger = logging.getLogger(__name__)

PLUGIN_META = {
    "handler_class": "FallbackProviderHandler",
    "hook_points": [
        ("after_llm_call", "handle"),
    ],
    "priority": -20,  # run after the other after_llm_call handlers
    "name": "fallback_provider",
    "description": "Primary API failure auto-fallback to backup providers",
}


def _messages_have_images(messages: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(part, dict) and part.get("type") == "image_url"
        for msg in messages or []
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
    )


def _fallback_provider(ch: chn.Channel, model: str, *, runtime_cfg: dict[str, Any],
                       node: Any, rctx: Any, llm_http: Any) -> Any:
    """备用渠道的 provider：与任务推理、渠道测试走同一条构造路径（engine.model），
    因此 runtime.yaml 的全局 options 与节点 provider_options 也作用到备用渠道。

    渠道未配模型时沿用原模型，冷却 scope 随实际模型。Raises chn.ChannelError（类型未注册）。
    """
    rp = replace(channel_provider(ch), model=model, cooldown_scope=cooldown_scope(ch.id, model))
    po = provider_options_for(runtime_cfg, rp, getattr(node, "provider_options", None))
    # 粘性会话按本次请求所属会话定位，与原渠道一致。
    sticky_sid = (getattr(rctx, "sticky_session_id", "") or getattr(rctx, "parent_session_id", "")
                  or getattr(rctx, "session_id", ""))
    if sticky_sid:
        po.setdefault("_sticky_session_id", sticky_sid)
    return create_provider(rp, llm_http=llm_http, provider_options=po)


class FallbackProviderHandler:
    """After-LLM-call hook: replay failed requests on fallback providers."""

    name = "fallback_provider"
    priority = -20

    async def handle(self, ctx: Any) -> Any | None:
        resp = ctx.response
        if resp is None or getattr(resp, "ok", True):
            return None  # success or no response, don't intervene

        status_code = getattr(resp, "status_code", None)
        failure = classify(resp)
        if failure is None or not failure.try_next:
            logger.debug(
                "fallback_provider: not taking over %s failure (status=%s)",
                failure.kind if failure else "no", status_code,
            )
            return None

        # Get workspace root from rctx
        rctx = getattr(ctx, "rctx", None)
        workspace_root = getattr(rctx, "workspace_root", None) if rctx else None
        if not workspace_root:
            return None

        fallbacks_raw = chn.fallback_channels(chn.load_config(workspace_root), chn.MAIN, root=workspace_root)
        if not fallbacks_raw:
            return None
        runtime_cfg = load_runtime_config(workspace_root)

        original_error = getattr(resp, "error", "unknown")
        messages = ctx.messages
        original_provider = ctx.provider
        original_model = getattr(original_provider, "model", "unknown")

        call_provider = ctx.extra.get("call_provider")
        if not callable(call_provider):
            logger.error("fallback_provider: call_provider capability unavailable")
            return None
        # Safe audit data only. Raw errors and endpoint addresses stay out of
        # delivery metadata; the plugin owns the meaning, the host only transports it.
        requested = {"provider": getattr(original_provider, "name", "unknown"), "model": original_model}
        attempts = []

        logger.warning(
            "fallback_provider: primary failed (status=%s error=%s model=%s), "
            "trying %d fallback(s)",
            status_code, original_error, original_model, len(fallbacks_raw),
        )

        # [fix 2026-05-28] Collect per-fallback error details so that when all
        # fallbacks fail, the user sees what was attempted and why each failed,
        # instead of only seeing the original provider's error message.
        fallback_errors: list[str] = []

        # Try each fallback in chain order
        for i, fb_ch in enumerate(fallbacks_raw):
            fb_provider_type = fb_ch.type
            fb_base_url = fb_ch.base_url
            fb_api_key = fb_ch.api_key
            fb_model = fb_ch.model or original_model

            _same_provider = fb_ch.id == getattr(original_provider, "channel_id", "")
            if (
                len(fallbacks_raw) > 1
                and _same_provider
                and fb_model == original_model
            ):
                logger.info(
                    "fallback_provider: skipping fallback[%d] (%s/%s) — identical to failed primary",
                    i, fb_provider_type, fb_model,
                )
                continue

            if not fb_base_url or not fb_api_key:
                logger.warning(
                    "fallback_provider: skipping fallback[%d] (%s) — no base_url/api_key after resolve",
                    i, fb_provider_type,
                )
                continue

            try:
                try:
                    fb_provider = _fallback_provider(fb_ch, fb_model, runtime_cfg=runtime_cfg,
                                                     node=ctx.node, rctx=rctx, llm_http=rctx.llm_http)
                except chn.ChannelError as exc:
                    logger.warning("fallback_provider: skipping fallback[%d] — %s", i, exc)
                    continue

                logger.info(
                    "fallback_provider: trying fallback[%d] base_url=%s model=%s",
                    i, fb_base_url[:40], fb_model,
                )

                # Formatting, request hooks, IDs, cancellation and the image policy
                # (engine.vision, decided by the replacement model's capability) all
                # run inside the public call capability.
                images_removed = (
                    _messages_have_images(messages)
                    and not model_has_vision(workspace_root, fb_model)
                )
                attempt = {"provider": fb_provider_type, "channel": fb_ch.id, "model": fb_model, "index": i}
                t0 = time.monotonic()
                new_resp = await call_provider(fb_provider, reason="fallback")
                if isinstance(new_resp, TaskAction):
                    return hook_result(action=new_resp)
                if new_resp is None:
                    return hook_result(skip_step=True)
                elapsed = round((time.monotonic() - t0) * 1000, 1)
                attempt.update(success=bool(new_resp.ok), status=getattr(new_resp, "status_code", None))
                attempts.append(attempt)
                await rctx.emit_event("llm_fallback", {
                    "node_id": ctx.node.id, "task_id": rctx.task_id,
                    "requested": requested, "original_status": status_code,
                    "attempt": attempt, "elapsed_ms": elapsed, "images_removed": images_removed,
                })

                if new_resp.ok:
                    logger.warning(
                        "fallback_provider: fallback[%d] succeeded in %.0fms "
                        "(base_url=%s model=%s)",
                        i, elapsed, fb_base_url[:40], fb_model,
                    )
                    new_resp.provider_meta["_fallback_provider"] = fb_provider_type
                    new_resp.provider_meta["_fallback_channel"] = fb_ch.id
                    new_resp.provider_meta["_fallback_model"] = fb_model
                    ctx.response = new_resp
                    ctx.provider = fb_provider  # This hook response only, not the configured provider.
                    text = f"原渠道 {original_model} 请求失败，本次改用 {fb_model}（{fb_provider_type}）。"
                    if images_removed:
                        text += "该模型不支持识图，图片已交由识图模型转写为文字。"
                    return hook_result(modified=True, channels={"response_notices": [{
                        "code": "fallback_provider.used", "label": "备用模型", "text": text,
                        "requested": requested, "original_status": status_code,
                        "attempts": attempts, "images_removed": images_removed,
                    }]})
                else:
                    _fb_err = getattr(new_resp, 'error', 'unknown')
                    _fb_st = getattr(new_resp, 'status_code', '?')
                    logger.warning(
                        "fallback_provider: fallback[%d] also failed "
                        "(status=%s error=%s)",
                        i, _fb_st, _fb_err,
                    )
                    # [fix 2026-05-28] Record this fallback's failure for later
                    # aggregation into the user-facing error message.
                    fallback_errors.append(
                        f"[Fallback {fb_provider_type} failed: {str(_fb_err)[:150]}]"
                    )

            except Exception as exc:
                await rctx.emit_event("llm_fallback", {
                    "node_id": ctx.node.id, "task_id": rctx.task_id, "requested": requested,
                    "original_status": status_code, "attempt": {
                        "provider": fb_provider_type, "model": fb_model, "index": i,
                        "success": False, "error_type": type(exc).__name__,
                    },
                })
                logger.error(
                    "fallback_provider: fallback[%d] exception: %s",
                    i, exc, exc_info=True,
                )
                # [fix 2026-05-28] Record exception-type failures too.
                fallback_errors.append(
                    f"[Fallback {fb_ch.id} exception: {str(exc)[:150]}]"
                )

        # [fix 2026-05-28] Why: when all fallbacks fail, the user only sees the
        # original provider's error and has no idea fallbacks were even attempted.
        # How: append each fallback's failure reason to ctx.response.error.
        # Purpose: give the user full visibility into what was tried.
        if fallback_errors and hasattr(ctx.response, "error"):
            fb_summary = " | ".join(fallback_errors)
            ctx.response.error = f"{original_error} | {fb_summary}"

        # All fallbacks failed, emit signal and let original error flow
        logger.error(
            "fallback_provider: all %d fallback(s) failed, "
            "original error stands (status=%s)",
            len(fallbacks_raw), status_code,
        )
        await rctx.emit_event("llm_fallback", {
            "node_id": ctx.node.id, "task_id": rctx.task_id, "requested": requested,
            "original_status": status_code, "success": False, "exhausted": True,
            "attempts": attempts,
        })

        return None
