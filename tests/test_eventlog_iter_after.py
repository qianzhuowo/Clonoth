"""EventLog.iter_after：内存命中、文件回退、扫描上限 gap、轮转后 seq 连续。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from supervisor.eventlog import EventHistoryGap, EventLog


def _fill(log: EventLog, n: int, *, size: int = 10) -> None:
    for i in range(n):
        log.append(session_id="s", component="t", type_="x", payload={"i": i, "pad": "p" * size})


def _seqs(events) -> list[int]:
    return [int(e["seq"]) for e in events]


def test_memory_hit_includes_transient(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", run_id="r")
    _fill(log, 5)
    log.append(session_id="s", component="t", type_="stream_delta", transient=True)
    assert _seqs(log.iter_after(3)) == [4, 5, 6]
    assert list(log.iter_after(6)) == []
    with pytest.raises(EventHistoryGap):
        list(log.iter_after(7))


def test_file_fallback_across_rotated_file(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = EventLog(path, run_id="r")
    _fill(log, 30)
    path.rename(tmp_path / "events.jsonl.1")
    _fill(log, 30)
    log = EventLog(path, run_id="r2")  # 重启后内存只有 events.jsonl 尾部
    log._events = log._events[-5:]  # 让内存环覆盖不到
    assert _seqs(log.iter_after(10)) == list(range(11, 61))
    assert _seqs(log.iter_after(0)) == list(range(1, 61))


def test_scan_limit_reports_gap(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", run_id="r")
    _fill(log, 200, size=1000)
    log._events = log._events[-5:]
    with pytest.raises(EventHistoryGap) as exc:
        list(log.iter_after(5, max_bytes=20_000))
    gap = exc.value
    assert gap.latest_seq == 200
    assert 5 < gap.earliest_seq <= 200
    # 从 gap 给出的最早可得位置继续可以读出（扫描同样字节数内）。
    assert _seqs(log.iter_after(190, max_bytes=20_000)) == list(range(191, 201))


def test_seq_continues_after_rotation_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = EventLog(path, run_id="r")
    _fill(log, 7)
    path.rename(tmp_path / "events.jsonl.1")
    restarted = EventLog(path, run_id="r2")
    assert restarted.append(session_id="s", component="t", type_="x")["seq"] == 8
    line = json.loads(path.read_text(encoding="utf-8").strip())
    assert line["seq"] == 8


def test_polling_returns_recent_window_when_history_expired(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = EventLog(path, run_id="r")
    _fill(log, 30)
    path.rename(tmp_path / "events.jsonl.1")
    _fill(log, 20)
    (tmp_path / "events.jsonl.1").unlink()  # 更早的历史已被清理
    log._events = log._events[-5:]
    with pytest.raises(EventHistoryGap) as exc:
        list(log.iter_after(0))
    assert exc.value.earliest_seq == 31
    assert _seqs(log.list_all_events(after_seq=0)) == [46, 47, 48, 49, 50]
    assert _seqs(log.list_all_events(after_seq=0, limit=2)) == [46, 47]
    assert _seqs(log.list_all_events(after_seq=40, limit=3)) == [41, 42, 43]

def test_iter_before_descends_through_memory_then_files(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = EventLog(path, run_id="r")
    _fill(log, 30)
    path.rename(tmp_path / "events.jsonl.1")
    _fill(log, 30)
    log.append(session_id="s", component="t", type_="stream_delta", transient=True)
    log._events = log._events[-5:]  # 56..61，61 只在内存
    assert _seqs(log.iter_before()) == list(range(61, 0, -1))
    assert _seqs(log.iter_before(20)) == list(range(19, 0, -1))


def test_iter_before_scan_limit_reports_gap(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", run_id="r")
    _fill(log, 200, size=1000)
    log._events = log._events[-5:]
    seen: list[int] = []
    with pytest.raises(EventHistoryGap) as exc:
        for evt in log.iter_before(max_bytes=20_000):
            seen.append(int(evt["seq"]))
    assert seen == list(range(200, 200 - len(seen), -1)) and 10 < len(seen) < 200
    assert exc.value.earliest_seq == seen[-1]
