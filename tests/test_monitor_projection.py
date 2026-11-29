"""监控投影：入站 → 任务树 → LLM（usage + 重试 + 审计）→ 出站 → 回执；列表摘要与扫描截断。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from supervisor import monitor
from supervisor.eventlog import EventLog
from supervisor.usage_store import UsageStore

T0 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)


def _iso(sec: float) -> str:
    return (T0 + timedelta(seconds=sec)).isoformat()


class _Clock:
    """supervisor 写事件的时间：测试里按秒推进，与任务快照时间同源。"""

    sec = 0.0

    def __call__(self) -> datetime:
        return T0 + timedelta(seconds=self.sec)


_clock = _Clock()


def _task(log: EventLog, typ: str, task_id: str, status: str, src: int, *, caller=None, start=0.0, end=0.0, result=None):
    _clock.sec = end
    log.append(session_id="s", component="supervisor", type_=typ, payload={
        "task_id": task_id, "status": status, "kind": "node", "node_id": f"node.{task_id}",
        "caller_task_id": caller, "source_inbound_seq": src, "created_at": _iso(start),
        "updated_at": _iso(end), "result": result or {},
    })


def _inbound(log: EventLog, text: str, **extra) -> int:
    evt = log.append(session_id="s", component="shell", type_="inbound_message",
                     payload={"channel": "qq", "conversation_key": "qq_group:1", "text": text, **extra})
    return int(evt["seq"])


def _build(tmp_path: Path, monkeypatch) -> tuple[EventLog, UsageStore, int, int]:
    import supervisor.eventlog as eventlog

    monkeypatch.setattr(eventlog, "_now", _clock)
    _clock.sec = 0
    log = EventLog(tmp_path / "events.jsonl", run_id="r")
    a = _inbound(log, "当前时间: 11-29 18:00 CST\n【当前用户指令】\nU: 第一问", display_text="第一问" * 100)
    _task(log, "task_created", "p", "running", a, start=0, end=0)
    _task(log, "task_created", "c", "running", a, caller="p", start=1, end=1)
    _clock.sec = 1.5
    log.append(session_id="s", component="shell", type_="llm_retry",
               payload={"source_inbound_seq": a, "llm_request_id": "req-1", "attempt": 1, "error": "429"})
    _task(log, "task_completed", "c", "completed", a, caller="p", start=1, end=3)
    _task(log, "task_completed", "p", "completed", a, start=0, end=4)
    _clock.sec = 4.5
    out = log.append(session_id="s", component="shell", type_="outbound_message",
                     payload={"source_inbound_seq": a, "task_id": "p", "text": "答"})["seq"]
    for i, outcome in enumerate(("retry", "dead_letter")):
        _clock.sec = 5 + i
        log.append(session_id="s", component="shell", type_="delivery_receipt",
                   payload={"event_seq": out, "source_inbound_seq": a, "task_id": "p", "outcome": outcome})
    _inbound(log, "内部派发", dispatch_origin={"parent_session_id": "s"})
    _clock.sec = 10
    b = _inbound(log, "第二问")
    _task(log, "task_completed", "q", "completed", b, start=10, end=11)
    log.append(session_id="s", component="shell", type_="outbound_message",
               payload={"source_inbound_seq": b, "task_id": "q", "text": "答二"})
    usage = UsageStore(tmp_path / "data" / "usage.db")
    usage.record("s", {"usage": {"prompt_tokens": 100, "completion_tokens": 20}, "task_id": "c",
                       "llm_request_id": "req-2", "model": "m", "elapsed_ms": 1500.0, "ts": T0.timestamp() + 2})
    audit = tmp_path / "data" / "llm_audits" / "20261129" / "req-1.json"
    audit.parent.mkdir(parents=True)
    audit.write_text(json.dumps({"request_id": "req-1"}), encoding="utf-8")
    return log, usage, a, b


def test_list_summarizes_flows_newest_first(tmp_path: Path, monkeypatch) -> None:
    log, _usage, a, b = _build(tmp_path, monkeypatch)
    page = monitor.list_flows(log, limit=20, before_seq=None)
    assert page["truncated"] is False
    rows = {r["inbound_seq"]: r for r in page["items"]}
    assert [r["inbound_seq"] for r in page["items"]] == [b, a]  # 内部派发入站不单列
    assert rows[a]["status"] == "dead_letter" and rows[a]["delivery"] == "dead_letter"
    assert rows[b]["status"] == "replied" and rows[b]["delivery"] == "unknown"  # 无回执
    assert rows[a]["tasks"] == 2 and rows[a]["text"].startswith("第一问") and len(rows[a]["text"]) == monitor.TEXT_CHARS
    assert (rows[a]["reply"], rows[b]["text"], rows[b]["reply"]) == ("答", "第二问", "答二")
    assert monitor.list_flows(log, limit=20, before_seq=b)["items"][0]["inbound_seq"] == a


def test_detail_links_tasks_llm_outbound_and_receipts(tmp_path: Path, monkeypatch) -> None:
    log, usage, a, _b = _build(tmp_path, monkeypatch)
    flow = monitor.flow_detail(log, usage, tmp_path, a)
    assert flow["inbound"]["text"] == "第一问" * 100  # 详情不截断
    assert flow["inbound"]["context_text"].startswith("当前时间")
    assert [(t["task_id"], t["depth"], t["duration_ms"]) for t in flow["tasks"]] == [("p", 0, 4000), ("c", 1, 2000)]
    calls = flow["llm_calls"]
    assert [(c["llm_request_id"], c["ok"]) for c in calls] == [("req-1", False), ("req-2", True)]
    retry = next(c for c in calls if not c["ok"])
    assert retry["audit"] == "/v1/admin/monitor/llm-audits/req-1"
    assert next(c for c in calls if c["ok"])["prompt_tokens"] == 100
    [out] = flow["outbounds"]
    assert out["delivery"] == "dead_letter" and [r["outcome"] for r in out["receipts"]] == ["retry", "dead_letter"]
    assert [item["kind"] for item in flow["timeline"]] == [
        "inbound", "task", "task", "llm_retry", "llm", "outbound", "receipt", "receipt",
    ]
    assert flow["duration_ms"] == 4500
    assert monitor.flow_detail(log, usage, tmp_path, a + 1) is None  # 不是入站


def test_scan_limit_marks_truncated(tmp_path: Path, monkeypatch) -> None:
    log, _usage, _a, b = _build(tmp_path, monkeypatch)
    for _ in range(50):
        log.append(session_id="s", component="t", type_="x", payload={"pad": "p" * 500})
    log._events = log._events[-5:]
    monkeypatch.setattr(log, "iter_before", lambda before_seq=None: EventLog.iter_before(log, before_seq, max_bytes=4000))
    page = monitor.list_flows(log, limit=20, before_seq=None)
    assert page["truncated"] is True and page["items"] == []
