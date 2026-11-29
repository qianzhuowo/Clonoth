"""订阅队列有界：溢出后只剩一个 stream_gap；跨线程 append 经 call_soon_threadsafe 入队。"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from supervisor.eventlog import EventLog, EventSubscription


def test_overflow_leaves_single_gap(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", run_id="r")

    async def run() -> list[dict]:
        sub = log.subscribe_global()
        sub._max_events = 3
        for i in range(10):
            log.append(session_id="s", component="t", type_="x", payload={"i": i})
        got = [await sub.get()]
        assert sub._queue.empty()
        return got

    got = asyncio.run(run())
    assert got == [{"type": "stream_gap", "reason": "subscriber_overflow", "latest_seq": 4}]


def test_byte_limit_overflow(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", run_id="r")

    async def run() -> dict:
        sub = log.subscribe("s")
        sub._max_bytes = 2_000
        log.append(session_id="s", component="t", type_="x", payload={"pad": "a" * 500})
        first = await sub.get()
        assert sub._bytes == 0
        log.append(session_id="s", component="t", type_="x", payload={"pad": "a" * 5_000})
        assert first["seq"] == 1
        return await sub.get()

    assert asyncio.run(run())["type"] == "stream_gap"


def test_append_from_other_thread_is_delivered_in_order(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", run_id="r")

    async def run() -> list[int]:
        sub: EventSubscription = log.subscribe_global()

        def worker() -> None:
            for i in range(50):
                log.append(session_id="s", component="t", type_="x", payload={"i": i})

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return [int((await asyncio.wait_for(sub.get(), 2))["seq"]) for _ in range(150)]

    seqs = asyncio.run(run())
    assert seqs == list(range(1, 151))
