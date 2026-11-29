"""delivery_receipt：成功、死信各一条；先落在发件箱行里，上报成功才清除（重启不丢）；他人会话不上报。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.state import SessionState
from clonoth_sdk.types import Event


class _NonRetryable(RuntimeError):
    retryable = False


class _Rejected(Exception):
    def __init__(self) -> None:
        super().__init__("422")
        self.response = type("R", (), {"status_code": 422})()


class _Client:
    def __init__(self, *, broken: bool = False, reject: bool = False) -> None:
        self.broken = broken
        self.reject = reject
        self.posted: list[tuple[str, str, dict[str, Any]]] = []

    async def post_event(self, session_id: str, event_type: str, payload: dict[str, Any], *, timeout: float | None = None) -> None:
        if self.broken:
            raise ConnectionError("supervisor down")
        if self.reject:
            raise _Rejected()
        self.posted.append((session_id, event_type, payload))


class _Bot:
    def __init__(self, fail: set[int]) -> None:
        self.fail = fail

    async def send_to_channel(self, conversation_key: str, text: str, attachments: list[Any], **kwargs: Any) -> None:
        if kwargs["delivery_context"].event_seq in self.fail:
            raise _NonRetryable("rejected")

    async def on_delivery_dead_letter(self, *args: Any, **kwargs: Any) -> None:
        return None


def _event(seq: int, conversation_key: str) -> Event:
    return Event(
        seq=seq, event_id=f"evt-{seq}", ts="", run_id="r", session_id="s1",
        component="shell", type="outbound_message",
        payload={"task_id": f"t{seq}", "text": f"answer {seq}", "conversation_key": conversation_key,
                 "source_inbound_seq": seq - 1},
    )


def _router(tmp_path: Path, client: _Client, bot: _Bot) -> EventRouter:
    return EventRouter(
        client, SessionState(), bot,
        BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="n", conversation_key_prefix="qq_group",
                  outbound_store_path=tmp_path / "outbound.sqlite3"),
    )


async def _dispatch_all(router: EventRouter, events: list[Event]) -> None:
    for event in events:
        await router._dispatch(event)
    await router._flush_receipts()


def test_sent_and_dead_letter_reported_once_each(tmp_path: Path) -> None:
    client = _Client()
    router = _router(tmp_path, client, _Bot(fail={11}))
    asyncio.run(_dispatch_all(router, [_event(10, "qq_group:1"), _event(11, "qq_group:1"), _event(12, "web:x")]))
    receipts = [(sid, typ, p["event_seq"], p["outcome"]) for sid, typ, p in client.posted]
    assert receipts == [("s1", "delivery_receipt", 10, "sent"), ("s1", "delivery_receipt", 11, "dead_letter")]
    sent, dead = client.posted[0][2], client.posted[1][2]
    assert sent["attempt"] == 1 and sent["conversation_key"] == "qq_group:1" and "session_id" not in sent
    assert dead["task_id"] == "t11" and dead["source_inbound_seq"] == 10 and dead["attempt"] == 1
    assert dead["error"].startswith("_NonRetryable: rejected")
    assert router._outbound_store.unreported_receipts() == []


def test_unreported_receipt_survives_restart(tmp_path: Path) -> None:
    router = _router(tmp_path, _Client(broken=True), _Bot(fail=set()))
    asyncio.run(_dispatch_all(router, [_event(10, "qq_group:1")]))
    assert router._outbound_store.processed_seq == 10  # 上报失败不影响投递确认
    assert len(router._outbound_store.unreported_receipts()) == 1
    router._outbound_store.close()

    client = _Client()
    restarted = _router(tmp_path, client, _Bot(fail=set()))
    asyncio.run(restarted._flush_receipts())
    assert [(p["event_seq"], p["outcome"]) for _sid, _typ, p in client.posted] == [(10, "sent")]
    assert restarted._outbound_store.unreported_receipts() == []


def test_rejected_receipt_is_dropped(tmp_path: Path) -> None:
    router = _router(tmp_path, _Client(reject=True), _Bot(fail=set()))
    asyncio.run(_dispatch_all(router, [_event(10, "qq_group:1")]))
    assert router._outbound_store.unreported_receipts() == []
