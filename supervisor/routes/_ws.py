"""WebSocket framing shared by the event streams and the remote-worker protocol."""
from __future__ import annotations

import json
from typing import Any

from fastapi import WebSocket

# [WS events 2026-05-17] Why: WebSocket clients should keep long-lived event
# streams through proxies. How: send an application-level ping at this cadence
# when no EventLog row is available. Purpose: avoid idle timeout without changing
# the EventLog schema.
WS_HEARTBEAT_SEC = 30.0

# [2026-06-03] Why: clients may send an optional initial message for backward
# compat; the server consumes and ignores it. How: brief timeout, then proceed.
WS_INITIAL_MESSAGE_TIMEOUT_SEC = 0.5

WS_MAX_EVENT_BYTES = 65_536  # 64 KiB soft cap for individual WS events
WORKER_WS_MAX_FRAME_BYTES = 2 * 1024 * 1024
# 事件流不连续（订阅队列溢出 / 历史已过期）：发出 stream_gap 后以此码关闭。
WS_STREAM_GAP_CLOSE_CODE = 4010


async def send_worker_ws_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    """Send one remote-worker protocol JSON frame without changing payload fields."""
    # [AutoC 2026-08-01] Keep worker protocol frames separate from UI event frames.
    # Why: send_ws_json intentionally truncates large event payloads for browsers,
    # but workers must receive exact tool_call and cancel messages. How: serialize
    # with a hard frame-size guard and no field rewriting. Purpose: remote tool calls
    # stay protocol-correct while still limiting accidental oversized frames.
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text.encode("utf-8")) > WORKER_WS_MAX_FRAME_BYTES:
        raise ValueError("worker websocket frame too large")
    await websocket.send_text(text)


async def send_ws_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    """Send one JSON object over a WebSocket as UTF-8 text.

    [2026-06-03] Why: tool_call_end events from read_file can exceed 100 KiB,
    causing browsers to close the socket with code 1009 (Message Too Big).
    How: pre-serialize, check size, and truncate large result payloads before
    sending. Purpose: keep the WS stream alive for all clients."""
    # [WS events 2026-05-17] Why: EventLog payloads are plain dicts but may later
    # contain values FastAPI's send_json cannot serialize by default. How: use the
    # same explicit json.dumps path for events and ping frames. Purpose: make the
    # wire shape predictable and resilient to harmless non-string values.
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) > WS_MAX_EVENT_BYTES:
        # Truncate the result field in tool_call_end events to stay under the cap.
        inner = payload.get("payload")
        if isinstance(inner, dict) and "result" in inner:
            inner["result"] = str(inner["result"])[:2000] + "... [truncated for WS]"
            text = json.dumps(payload, ensure_ascii=False, default=str)
    await websocket.send_text(text)
