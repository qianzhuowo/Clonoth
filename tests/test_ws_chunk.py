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


def test_sdk_recovers_oversized_event_over_http(monkeypatch) -> None:
    import httpx
    import websockets

    from clonoth_sdk.client import ClonothClient

    full = {"schema_version": 1, "seq": 9, "event_id": "e9", "ts": "2026-01-01T00:00:00+00:00",
            "run_id": "r", "session_id": "s", "component": "c", "type": "outbound_message",
            "payload": {"text": "x" * 100}}
    frames = [
        {"type": "event_too_large", "seq": 9, "session_id": "s", "event_type": "outbound_message",
         "bytes": 9 << 20, "replayed": True},
        {"type": "event_too_large", "seq": 10, "session_id": "s", "event_type": "tool_call_end", "bytes": 9 << 20},
    ]

    class _Socket:
        async def send(self, _text: str) -> None:
            pass

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for f in frames:
                yield json.dumps(f)

    class _Connect:
        def __init__(self, *_a, **_k) -> None:
            pass

        async def __aenter__(self):
            return _Socket()

        async def __aexit__(self, *_exc) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        after = int(request.url.params["after_seq"])
        # seq 10 未落盘：接口返回的是别的事件，必须核对 seq。
        return httpx.Response(200, json=[full] if after == 8 else [{**full, "seq": 11}])

    monkeypatch.setattr(websockets, "connect", _Connect)
    client = ClonothClient("http://127.0.0.1:1")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run() -> list[dict]:
        return [e async for e in client.ws_connect(last_seq=8)]

    got = asyncio.run(run())
    assert got[0] == {**full, "replayed": True}
    assert got[1]["type"] == "event_too_large" and got[1]["seq"] == 10
