"""send_ws_json：大事件按 UTF-8 字节分片、超大发占位，不改写共享的事件 dict。"""
from __future__ import annotations

import asyncio
import base64
import copy
import json

from clonoth_sdk.client import _ChunkAssembler
from supervisor.routes._ws import WS_CHUNK_BYTES, send_ws_json


class _FakeWS:
    def __init__(self) -> None:
        self.frames: list[str] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(text)


def _send(payload: dict) -> list[dict]:
    ws = _FakeWS()
    asyncio.run(send_ws_json(ws, payload))
    return [json.loads(f) for f in ws.frames]


def test_large_event_is_chunked_and_reassembled_byte_exact() -> None:
    event = {"seq": 5, "type": "tool_call_end", "payload": {"result": "汉字🙂" * 30_000}}
    original = copy.deepcopy(event)
    frames = _send(event)
    assert len(frames) > 1 and all(f["type"] == "event_chunk" for f in frames)
    raw = b"".join(base64.b64decode(f["data"]) for f in frames)
    assert raw == json.dumps(event, ensure_ascii=False).encode("utf-8")
    assert all(len(base64.b64decode(f["data"])) <= WS_CHUNK_BYTES for f in frames)
    assert event == original  # 内存环里的同一个 dict 未被改写

    assembler = _ChunkAssembler()
    results = [assembler.add(f) for f in frames]
    assert results[:-1] == [None] * (len(frames) - 1)
    assert results[-1] == event


def test_small_event_is_sent_as_is() -> None:
    assert _send({"type": "ping"}) == [{"type": "ping"}]


def test_oversized_event_becomes_placeholder() -> None:
    event = {"seq": 9, "session_id": "s", "type": "tool_call_end", "replayed": True,
             "payload": {"result": "x" * (8 * 1024 * 1024 + 10)}}
    frames = _send(event)
    assert len(frames) == 1
    placeholder = frames[0]
    assert placeholder["type"] == "event_too_large"
    assert (placeholder["seq"], placeholder["event_type"], placeholder["replayed"]) == (9, "tool_call_end", True)
    assert placeholder["bytes"] > 8 * 1024 * 1024
