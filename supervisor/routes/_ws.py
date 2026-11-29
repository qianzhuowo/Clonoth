"""WebSocket framing shared by the event streams and the remote-worker protocol."""
from __future__ import annotations

import base64
import json
import uuid
from typing import Any

from fastapi import WebSocket

# [WS events 2026-05-17] Why: WebSocket clients should keep long-lived event
# streams through proxies. How: send an application-level ping at this cadence
# when no EventLog row is available. Purpose: avoid idle timeout without changing
# the EventLog schema.
WS_HEARTBEAT_SEC = 30.0

# 客户端连上后的首帧 {"last_seq": N}；超时未发视为 0（只收实时）。
WS_INITIAL_MESSAGE_TIMEOUT_SEC = 0.5

# 事件帧按 UTF-8 字节超过阈值即切成 event_chunk（浏览器与 websockets 默认上限约 1 MiB，
# 代理常见 64 KiB）；单事件超过上限不发正文，只发 event_too_large 占位让游标前进。
WS_CHUNK_THRESHOLD_BYTES = 60 * 1024
WS_CHUNK_BYTES = 32 * 1024
WS_EVENT_MAX_BYTES = 8 * 1024 * 1024
WORKER_WS_MAX_FRAME_BYTES = 2 * 1024 * 1024
# 事件流不连续（订阅队列溢出 / 历史已过期）：发出 stream_gap 后以此码关闭。
WS_STREAM_GAP_CLOSE_CODE = 4010


async def send_worker_ws_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    """Send one remote-worker protocol JSON frame without changing payload fields."""
    # [AutoC 2026-08-01] Keep worker protocol frames separate from UI event frames.
    # Why: workers speak a request/response protocol, not the chunked event stream.
    # How: serialize with a hard frame-size guard and no field rewriting. Purpose:
    # remote tool calls stay protocol-correct while still limiting oversized frames.
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text.encode("utf-8")) > WORKER_WS_MAX_FRAME_BYTES:
        raise ValueError("worker websocket frame too large")
    await websocket.send_text(text)


async def send_ws_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    """事件流的唯一发送口：小帧原样发送，大帧切 event_chunk，超大发 event_too_large 占位。

    分片：``{type: event_chunk, id, index, count, bytes, data}``，data 为该段 UTF-8 字节的
    base64；客户端按 id 收齐 count 段后拼接解码得到原 JSON。不改写 payload（它可能是
    EventLog 内存环里与其他订阅者共享的 dict）。
    """
    data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    if len(data) <= WS_CHUNK_THRESHOLD_BYTES:
        await websocket.send_text(data.decode("utf-8"))
        return
    if len(data) > WS_EVENT_MAX_BYTES:
        placeholder: dict[str, Any] = {
            "type": "event_too_large",
            "seq": payload.get("seq"),
            "session_id": payload.get("session_id"),
            "event_type": payload.get("type"),
            "bytes": len(data),
        }
        if payload.get("replayed"):
            placeholder["replayed"] = True
        await websocket.send_text(json.dumps(placeholder, ensure_ascii=False, default=str))
        return
    chunk_id = uuid.uuid4().hex
    count = (len(data) + WS_CHUNK_BYTES - 1) // WS_CHUNK_BYTES
    for index in range(count):
        part = data[index * WS_CHUNK_BYTES:(index + 1) * WS_CHUNK_BYTES]
        await websocket.send_text(json.dumps({
            "type": "event_chunk", "id": chunk_id, "index": index, "count": count,
            "bytes": len(data), "data": base64.b64encode(part).decode("ascii"),
        }))
