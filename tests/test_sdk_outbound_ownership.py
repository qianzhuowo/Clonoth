"""Outbound ownership: the shared event stream carries every adapter's replies; each adapter enqueues only its own."""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from scripts import prune_foreign_outbound

from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.outbound_store import OutboundStore
from clonoth_sdk.state import SessionState
from clonoth_sdk.types import Event


class _Client:
    def __init__(self) -> None:
        self.receipts: list[dict[str, Any]] = []

    async def post_event(self, session_id: str, event_type: str, payload: dict[str, Any], *, timeout: float | None = None) -> None:
        self.receipts.append(payload)


class _Callbacks:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_to_channel(self, conversation_key: str, text: str, attachments: list, **kwargs: Any) -> None:
        self.sent.append(conversation_key)

    def __getattr__(self, name: str) -> Any:  # 其余回调无关本测试
        async def _noop(*args: Any, **kwargs: Any) -> None:
            return None
        return _noop


def _router(tmp_path: Path, prefix: str, extra: list[str] | None = None) -> tuple[EventRouter, _Client, _Callbacks]:
    client, callbacks = _Client(), _Callbacks()
    router = EventRouter(
        client, SessionState(), callbacks,
        BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="n", conversation_key_prefix=prefix,
                  extra_conversation_key_prefixes=extra or [], outbound_store_path=tmp_path / "outbound.sqlite3"),
    )
    return router, client, callbacks


def _event(seq: int, conversation_key: str, event_type: str = "outbound_message") -> Event:
    return Event(
        seq=seq, event_id=f"evt-{seq}", ts="", run_id="r", session_id=f"s{seq}", component="shell", type=event_type,
        payload={"task_id": f"t{seq}", "text": "回复", "conversation_key": conversation_key, "node_id": "n"},
    )


def _outbox_keys(router: EventRouter) -> list[str]:
    with sqlite3.connect(router._outbound_store.path) as conn:
        return [row[0] for row in conn.execute("select json_extract(delivery_json, '$.conversation_key') from outbound")]


def _run(router: EventRouter, *events: Event) -> list[bool]:
    async def scenario() -> list[bool]:
        accepted = [await router._dispatch(event) for event in events]
        await router._flush_receipts()
        return accepted
    return asyncio.run(scenario())


@pytest.mark.parametrize("event_type", ["outbound_message", "intermediate_reply"])
def test_web_outbound_is_ignored_by_onebot_router(tmp_path: Path, event_type: str) -> None:
    router, client, callbacks = _router(tmp_path, "qq_group", ["qq_private"])
    assert _run(router, _event(1, "web:conv-93e9", event_type), _event(2, "sigtest-1795695284:x", event_type)) == [True, True]
    assert _outbox_keys(router) == [] and callbacks.sent == [] and client.receipts == []
    assert router._outbound_store.dead_letters() == []


def test_qq_outbound_is_still_enqueued_and_sent(tmp_path: Path) -> None:
    router, client, callbacks = _router(tmp_path, "qq_group", ["qq_private"])
    _run(router, _event(1, "qq_group:100"), _event(2, "qq_private:5"), _event(3, "web:conv-1"))
    assert sorted(_outbox_keys(router)) == ["qq_group:100", "qq_private:5"]
    assert callbacks.sent == ["qq_group:100", "qq_private:5"]
    assert [(r["conversation_key"], r["outcome"]) for r in client.receipts] == [("qq_group:100", "sent"), ("qq_private:5", "sent")]


def test_discord_router_applies_the_same_rule(tmp_path: Path) -> None:
    router, _client, callbacks = _router(tmp_path, "discord")
    _run(router, _event(1, "qq_group:100"), _event(2, "web:conv-1"), _event(3, "discord:chan"))
    assert _outbox_keys(router) == ["discord:chan"] and callbacks.sent == ["discord:chan"]


def test_prune_script_deletes_only_foreign_dead_letters(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "outbound.sqlite3"
    store = OutboundStore(path)
    rows = [  # (seq, conversation_key, had_trigger, dead)
        (1, "web:conv-93e9", False, True), (2, "roletest-1795712394:x", False, True),
        (3, "qq_private:anon", True, True), (4, "qq_group:100", False, True), (5, "web:conv-2", False, False),
    ]
    for seq, key, had_trigger, dead in rows:
        record = store.enqueue(_event(seq, key), delivery={"conversation_key": key, "had_trigger": had_trigger})
        if dead:
            store.mark_dead_letter(store.claim(record, owner="o", lease_seconds=30), RuntimeError("x"), owner="o")
    store.close()
    argv = ["--store", str(path), "--prefix", "qq_group", "--extra-prefix", "qq_private"]

    def seqs() -> list[tuple[int, str]]:
        with sqlite3.connect(path) as conn:
            return conn.execute("select seq, status from outbound order by seq").fetchall()

    before = seqs()
    assert prune_foreign_outbound.main([*argv, "--check"]) == 0 and seqs() == before
    assert "would delete 2" in capsys.readouterr().out
    assert prune_foreign_outbound.main(argv) == 0
    assert seqs() == [(3, "dead_letter"), (4, "dead_letter"), (5, "pending")]
