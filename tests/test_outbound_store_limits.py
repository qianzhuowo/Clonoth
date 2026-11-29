"""OutboundStore 上限：pending 超龄转死信、死信超 TTL 清理、pending/delivering 永不清理。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.outbound_store import OutboundStore
from clonoth_sdk.state import SessionState
from clonoth_sdk.types import Event


def _event(seq: int, conversation_key: str = "qq_group:1") -> Event:
    return Event(
        seq=seq, event_id=f"evt-{seq}", ts="", run_id="r", session_id="s",
        component="supervisor", type="outbound_message",
        payload={"task_id": f"t{seq}", "text": f"hello {seq}", "conversation_key": conversation_key},
    )


def _enqueue(store: OutboundStore, seq: int, *, received_at: float, key: str = "qq_group:1"):
    record = store.enqueue(_event(seq, key), delivery={"conversation_key": key})
    assert record is not None
    store._db.execute("UPDATE outbound SET received_at=? WHERE key=?", (received_at, record.key))
    return record


def _status(store: OutboundStore) -> dict[int, str]:
    return {int(seq): status for seq, status in store._db.execute("SELECT seq,status FROM outbound")}


def test_overage_pending_becomes_dead_letter_but_delivering_stays(tmp_path: Path) -> None:
    store = OutboundStore(tmp_path / "o.sqlite3")
    _enqueue(store, 1, received_at=1000)
    _enqueue(store, 2, received_at=4500)
    active = _enqueue(store, 3, received_at=1000)
    assert store.claim(active, owner="w", lease_seconds=600, now=5000) is not None

    expired = store.expire_pending(max_age=3600, now=5000)

    assert [r.seq for r in expired] == [1]
    assert _status(store) == {1: "dead_letter", 2: "pending", 3: "delivering"}
    assert store.dead_letters()[0].last_error == "pending_expired"


def test_prune_drops_expired_dead_letters_never_pending(tmp_path: Path) -> None:
    store = OutboundStore(tmp_path / "o.sqlite3")
    old_pending = _enqueue(store, 1, received_at=10)
    _enqueue(store, 2, received_at=10)
    store.expire_pending(max_age=0, now=10)  # 1、2 都转死信
    store.force_replay(seq=1)               # 1 回到 pending
    assert _status(store) == {1: "pending", 2: "dead_letter"}
    _enqueue(store, 3, received_at=90)
    store.expire_pending(max_age=0, now=90)
    store.force_replay(seq=1)

    removed = store.prune_sent(ttl_seconds=50, max_rows=0, now=100)

    assert removed == 1
    assert _status(store) == {1: "pending", 3: "dead_letter"}
    assert old_pending.key in {r.key for r in store.pending()}


def test_router_expiry_runs_dead_letter_callback(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    class _Callbacks:
        async def on_delivery_dead_letter(self, trigger, conversation_key, error, **kwargs):
            calls.append((conversation_key, kwargs["event_type"]))

    router = EventRouter(
        object(), SessionState(), _Callbacks(),
        BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="n",
                  conversation_key_prefix="qq", outbound_store_path=tmp_path / "o.sqlite3"),
    )
    _enqueue(router._outbound_store, 7, received_at=0)
    asyncio.run(router._expire_overage_outbound(now=3601))
    assert calls == [("qq_group:1", "outbound_message")]
    assert [r.seq for r in router._outbound_store.dead_letters()] == [7]


def test_force_replay_restarts_pending_age(tmp_path: Path) -> None:
    """/重发 重投超过 max_pending_age 的旧回复：从重投时刻重新计时，不能立刻又转成死信。"""
    import time as _time

    store = OutboundStore(tmp_path / "o.sqlite3")
    old = _enqueue(store, 1, received_at=1000)
    store._db.execute("UPDATE outbound SET status='dead_letter' WHERE key=?", (old.key,))

    replayed = store.force_replay(event_id=old.event_id, seq=old.seq, record_type=old.record_type)

    assert replayed.status == "pending" and replayed.received_at >= _time.time() - 5
    assert store.expire_pending(max_age=3600) == []
    assert _status(store) == {1: "pending"}


def test_latest_replayable_is_most_recent_by_time_not_seq(tmp_path: Path) -> None:
    """服务端 seq 重置后旧行 seq 更大；陈旧死信也不能盖过之后已送达的回复。"""
    store = OutboundStore(tmp_path / "o.sqlite3")
    stale = _enqueue(store, 29700, received_at=1000)
    store._db.execute("UPDATE outbound SET status='dead_letter' WHERE key=?", (stale.key,))
    recent = _enqueue(store, 6927, received_at=9000)
    store._db.execute("UPDATE outbound SET status='sent',sent_at=9001 WHERE key=?", (recent.key,))

    assert store.latest_replayable("qq_group:1").seq == 6927

    newer_dead = _enqueue(store, 6930, received_at=9500)
    store._db.execute("UPDATE outbound SET status='dead_letter' WHERE key=?", (newer_dead.key,))
    assert store.latest_replayable("qq_group:1").seq == 6930
