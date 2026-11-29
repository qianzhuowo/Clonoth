"""Channel test ("测试" button on the model settings page): one tiny real request.

Why: an admin needs to know whether a saved channel / model answers right now.
How: the channel becomes a ResolvedProvider and a provider object through the same
engine.model functions task inference uses (channel_provider, provider_options_for,
create_provider), is called once with the same streaming mode as tasks
(engine.streaming), and the outcome is named by providers.failure.classify.

The request goes straight to the provider, not through engine.inference.llm_call:
that loop is where channel cooldown is checked/written and where LLM audit records
are written, so a test neither waits on nor changes a channel's cooldown, and adds
no audit record (it belongs to no task/session; the admin sees the result directly).
The API key is never returned; error text has it masked.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

import clonoth_channels as chn
from clonoth_runtime import get_bool
from providers.base import ProviderResponse
from providers.failure import TIMEOUT, classify

from .model import channel_provider, create_provider, provider_options_for

PROBE_TIMEOUT_SEC = 30.0
PROBE_MESSAGES = [{"role": "user", "content": "ping（只回复 pong）"}]
REPLY_CHARS = 120
ERROR_CHARS = 300


def _masked(text: str, secret: str) -> str:
    return text.replace(secret, "****") if secret else text


async def probe_channel(
    ch: chn.Channel,
    *,
    runtime_cfg: dict[str, Any],
    http: httpx.AsyncClient | None = None,
    timeout_sec: float = PROBE_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Send one minimal request on ``ch``; raises ChannelError when it cannot be tried at all."""
    if not ch.model:
        raise chn.ChannelError(f"渠道「{ch.id}」没有设置模型")
    if not ch.api_key:
        raise chn.ChannelError(f"渠道「{ch.id}」没有 API 密钥")
    rp = channel_provider(ch)
    stream = get_bool(runtime_cfg, "engine.streaming", False)
    owns_http = http is None
    if owns_http:
        http = httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=min(10.0, timeout_sec)), trust_env=False)
    base = {"channel": ch.id, "type": ch.type, "model": ch.model, "stream": stream}
    try:
        provider = create_provider(rp, llm_http=http, provider_options=provider_options_for(runtime_cfg, rp))
        call = (provider.chat_stream(messages=list(PROBE_MESSAGES), tools=None) if stream
                else provider.chat(messages=list(PROBE_MESSAGES), tools=None))
        started = time.monotonic()
        try:
            resp = await asyncio.wait_for(call, timeout=timeout_sec)
        except asyncio.TimeoutError:
            resp = ProviderResponse(ok=False, error=f"{timeout_sec:.0f} 秒内没有响应",
                                    provider_meta={"failure_kind": TIMEOUT})
        except Exception as exc:  # noqa: BLE001 - providers report failures as ProviderResponse; this is the rest
            resp = ProviderResponse(ok=False, error=f"{type(exc).__name__}: {exc}")
        elapsed_ms = int((time.monotonic() - started) * 1000)
    finally:
        if owns_http:
            await http.aclose()

    failure = classify(resp)
    out: dict[str, Any] = {**base, "ok": failure is None, "elapsed_ms": elapsed_ms,
                           "status_code": resp.status_code}
    if failure is None:
        out["reply"] = (resp.text or "").strip()[:REPLY_CHARS]
        return out
    out["failure_kind"] = failure.kind
    out["error"] = _masked(str(resp.error or ("模型返回了空回复" if resp.ok else "未知错误")), ch.api_key)[:ERROR_CHARS]
    return out
