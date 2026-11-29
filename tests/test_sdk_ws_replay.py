"""SDK 消费 WS 补发：replayed 只分发回复类事件、重复回复被发件箱去重、stream_gap 处理游标。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from clonoth_sdk.client import StreamGap
from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.state import SessionState


class _Callbacks:
    def __init__(self) -> None:
        self.channel_sends: list[str] = []
        self.approvals: list[str] = []

    async def send_to_channel(self, conversation_key: str, text: str, attachments: list[Any], **kwargs: Any) -> None:
        self.channel_sends.append(text)

    async def show_approval_ui(self, approval_id: str, *args: Any, **kwargs: Any) -> None:
        self.approvals.append(approval_id)

    def __getattr__(self, name: str):
        async def _noop(*args: Any, **kwargs: Any) -> None:
            return None
        return _noop


class _Client:
    def __init__(self, frames: list[dict[str, Any]], gap: StreamGap | None) -> None:
        self.frames = frames
        self.gap = gap
        self.last_seq_requested: list[int] = []

    async def ws_connect(self, last_seq: int = 0):
        self.last_seq_requested.append(last_seq)
        for frame in self.frames:
            yield frame
        if self.gap:
            raise self.gap

    async def approve(self, *args: Any, **kwargs: Any) -> bool:
        return True


def _evt(seq: int, type_: str, payload: dict[str, Any], *, replayed: bool) -> dict[str, Any]:
    evt = {
        "seq": seq, "event_id": f"evt-{seq}", "ts": "2026-11-29T00:00:00Z", "run_id": "r",
        "session_id": "s1", "component": "supervisor", "type": type_, "payload": payload,
    }
    if replayed:
        evt["replayed"] = True
    return evt


def _router(tmp_path: Path, client: _Client, callbacks: _Callbacks) -> EventRouter:
    router = EventRouter(client, SessionState(), callbacks, BotConfig(
        base_url="http://127.0.0.1:8765", entry_node_id="n", conversation_key_prefix="qq",
        outbound_store_path=tmp_path / "outbound.sqlite3", auto_approve_internal=False,
    ))
    router._running = True
    return router


def test_replay_dispatches_only_replies_and_dedupes(tmp_path: Path) -> None:
    reply = {"text": "你好", "conversation_key": "qq:group:1"}
    frames = [
        _evt(3, "outbound_message", reply, replayed=False),
        _evt(3, "outbound_message", reply, replayed=True),
        _evt(4, "approval_requested", {"approval_id": "a1", "session_id": "s1", "operation": "x", "details": {}}, replayed=True),
        _evt(5, "task_started", {"task_id": "t"}, replayed=True),
        _evt(6, "outbound_message", {"text": "第二条", "conversation_key": "qq:group:1"}, replayed=True),
    ]
    callbacks = _Callbacks()
    client = _Client(frames, StreamGap(reason="subscriber_overflow", latest_seq=9))
    router = _router(tmp_path, client, callbacks)

    asyncio.run(router._run_ws())

    assert callbacks.channel_sends == ["你好", "第二条"]
    assert callbacks.approvals == []
    # 溢出：保留游标，重连后由补发找回。
    assert router.after_seq == 6


def test_history_expired_gap_moves_cursor_to_latest(tmp_path: Path) -> None:
    callbacks = _Callbacks()
    client = _Client([], StreamGap(reason="history_expired", latest_seq=50, earliest_seq=40))
    router = _router(tmp_path, client, callbacks)
    router._after_seq = 7

    asyncio.run(router._run_ws())

    assert client.last_seq_requested == [7]
    assert router.after_seq == 50


def test_history_expired_gap_rewinds_cursor_when_server_seq_is_lower(tmp_path: Path) -> None:
    """服务端 seq 比游标小（旧版轮转后重新计数）：游标与持久游标都对齐到服务端，不能反复 gap。"""
    callbacks = _Callbacks()
    client = _Client([], StreamGap(reason="history_expired", latest_seq=6927, earliest_seq=6928))
    router = _router(tmp_path, client, callbacks)
    router._outbound_store.reset_processed_seq(29700)
    router._after_seq = 29700

    asyncio.run(router._run_ws())

    assert client.last_seq_requested == [29700]
    assert router.after_seq == 6927
    assert router._outbound_store.processed_seq == 6927
