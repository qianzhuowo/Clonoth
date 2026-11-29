"""消息全链路监控：从现有数据源投影，不另建存储。

一条“链路”以一次入站（``inbound_message`` 的 seq）为根，关联键是事件里的
``source_inbound_seq``（子任务继承它）：

- 任务：``task_*`` 快照（同一 task_id 取最后一份）；
- LLM：成功调用取 ``usage_store``（按 task_id），失败重试取 ``llm_retry`` 事件，
  有审计记录（``data/llm_audits``）时给出读取链接；
- 出站：``outbound_message``；投递：平台适配器上报的 ``delivery_receipt``（按 event_seq 关联）。

事件读取只走 EventLog 的 ``iter_before`` / ``iter_after``（16 MiB 扫描上限），按需计算、不缓存。
耗时一律用 supervisor 写事件时的时间戳。
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .eventlog import EventHistoryGap, EventLog

TEXT_CHARS = 120
ERROR_CHARS = 300
TERMINAL = {"completed", "failed", "cancelled"}
FLOW_TYPES = {"outbound_message", "llm_retry", "delivery_receipt"}
AUDIT_LINK = "/v1/admin/monitor/llm-audits/{}"


def _clip(value: Any, limit: int = TEXT_CHARS) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _src(evt: dict[str, Any]) -> int:
    try:
        return int((evt.get("payload") or {}).get("source_inbound_seq") or 0)
    except (TypeError, ValueError):
        return 0


def slim(evt: dict[str, Any], *, full: bool = False) -> dict[str, Any] | None:
    """The fields the projection needs, or None for an unrelated event (keeps scans small).

    Lists keep texts clipped; ``full`` (flow detail) keeps inbound/outbound texts whole.
    Inbound ``text`` is the user's own words: ``display_text`` when the adapter wrapped
    them in a context header (time, identity, chat history), else ``text`` itself.
    """
    typ = str(evt.get("type") or "")
    p = evt.get("payload") or {}
    base = {"seq": int(evt.get("seq") or 0), "ts": evt.get("ts"), "type": typ}
    show = (lambda v: str(v or "")) if full else _clip
    if typ == "inbound_message":
        said = p.get("display_text")
        out = {**base, "session_id": evt.get("session_id"), "channel": p.get("channel"),
               "conversation_key": p.get("conversation_key"), "text": show(p.get("text") if said is None else said),
               "internal": bool(p.get("dispatch_origin")), "attachments": len(p.get("attachments") or [])}
        if full and said is not None:
            out["context_text"] = str(p.get("text") or "")
        return out
    src = _src(evt)
    if not src:
        return None
    base["source_inbound_seq"] = src
    if typ.startswith("task_") and p.get("task_id") and p.get("status"):
        result = p.get("result") if isinstance(p.get("result"), dict) else {}
        return {**base, "task_id": p["task_id"], "node_id": p.get("node_id") or p.get("tool_name"),
                "kind": p.get("kind"), "status": p.get("status"), "caller_task_id": p.get("caller_task_id"),
                "created_at": p.get("created_at"), "updated_at": p.get("updated_at"),
                "error": _clip(result.get("error") or result.get("message"), ERROR_CHARS)
                if p.get("status") == "failed" else ""}
    if typ == "outbound_message":
        return {**base, "task_id": p.get("task_id"), "node_id": p.get("reply_node_id") or p.get("node_id"),
                "llm_request_id": p.get("llm_request_id"), "text": show(p.get("text")),
                "attachments": len(p.get("attachments") or [])}
    if typ == "llm_retry":
        return {**base, "node_id": p.get("node_id"), "llm_request_id": p.get("llm_request_id"),
                "attempt": p.get("attempt"), "status_code": p.get("status_code"),
                "failure_kind": p.get("failure_kind") or p.get("kind"), "delay_sec": p.get("delay_sec"),
                "error": _clip(p.get("error"), ERROR_CHARS)}
    if typ == "delivery_receipt":
        return {**base, "event_seq": int(p.get("event_seq") or 0), "task_id": p.get("task_id"),
                "outcome": p.get("outcome"), "ambiguous": bool(p.get("ambiguous")),
                "attempt": p.get("attempt"), "replay_generation": p.get("replay_generation"),
                "error": _clip(p.get("error"), ERROR_CHARS)}
    return None


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _ms(start: Any, end: Any) -> int | None:
    a, b = _parse_ts(start), _parse_ts(end)
    return None if a is None or b is None else max(0, round((b - a).total_seconds() * 1000))


def _iso(value: Any) -> str | None:
    ts = _parse_ts(value)
    return ts.isoformat() if ts else None


def project_flow(
    events: list[dict[str, Any]], usage_rows: list[dict[str, Any]], audit_index: dict[str, str],
) -> dict[str, Any]:
    """One flow from its slim events (inbound first, then ascending seq), usage rows and audit links."""
    inbound = events[0]
    tasks: dict[str, dict[str, Any]] = {}
    outbounds: list[dict[str, Any]] = []
    retries: list[dict[str, Any]] = []
    receipts: dict[int, list[dict[str, Any]]] = {}
    for e in events[1:]:
        typ = e["type"]
        if "task_id" in e and "status" in e and typ.startswith("task_"):
            tasks[e["task_id"]] = e
        elif typ == "outbound_message":
            outbounds.append(e)
        elif typ == "llm_retry":
            retries.append(e)
        elif typ == "delivery_receipt":
            receipts.setdefault(e["event_seq"], []).append(e)

    task_list = sorted(tasks.values(), key=lambda t: (str(t.get("created_at") or ""), t["seq"]))
    depth: dict[str, int] = {}
    for t in task_list:
        depth[t["task_id"]] = depth.get(str(t.get("caller_task_id") or ""), -1) + 1
    task_out = [{
        "task_id": t["task_id"], "node_id": t.get("node_id"), "kind": t.get("kind"), "status": t["status"],
        "caller_task_id": t.get("caller_task_id"), "depth": depth[t["task_id"]],
        "created_at": t.get("created_at"), "updated_at": t.get("updated_at"),
        "duration_ms": _ms(t.get("created_at"), t.get("updated_at")) if t["status"] in TERMINAL else None,
        "error": t.get("error") or "",
    } for t in task_list]

    llm_calls = [{
        "ts": _iso(r.get("ts")), "task_id": r.get("task_id"), "llm_request_id": r.get("llm_request_id"),
        "node_id": r.get("node_id"), "provider": r.get("provider"), "model": r.get("model"),
        "prompt_tokens": r.get("prompt_tokens") or 0, "completion_tokens": r.get("completion_tokens") or 0,
        "cached_prompt_tokens": r.get("cached_prompt_tokens") or 0, "elapsed_ms": r.get("elapsed_ms") or 0,
        "ok": True, "audit": audit_index.get(str(r.get("llm_request_id") or "")),
    } for r in usage_rows] + [{
        "ts": e["ts"], "task_id": None, "llm_request_id": e.get("llm_request_id"), "node_id": e.get("node_id"),
        "attempt": e.get("attempt"), "status_code": e.get("status_code"), "failure_kind": e.get("failure_kind"),
        "delay_sec": e.get("delay_sec"), "error": e.get("error"), "ok": False,
        "audit": audit_index.get(str(e.get("llm_request_id") or "")),
    } for e in retries]
    llm_calls.sort(key=lambda c: str(c.get("ts") or ""))

    out_list = []
    for o in outbounds:
        rs = receipts.get(o["seq"], [])
        out_list.append({
            "seq": o["seq"], "ts": o["ts"], "task_id": o.get("task_id"), "node_id": o.get("node_id"),
            "llm_request_id": o.get("llm_request_id"), "text": o.get("text"), "attachments": o.get("attachments"),
            "delivery": rs[-1]["outcome"] if rs else "unknown",
            "receipts": [{k: r.get(k) for k in ("seq", "ts", "outcome", "ambiguous", "attempt",
                                                  "replay_generation", "error")} for r in rs],
        })

    statuses = {t["status"] for t in task_out}
    deliveries = {o["delivery"] for o in out_list}
    if "dead_letter" in deliveries:
        status = "dead_letter"
    elif out_list:
        status = "replied"
    elif "failed" in statuses:
        status = "failed"
    elif not task_out or statuses - TERMINAL:
        status = "running"
    elif statuses == {"cancelled"}:
        status = "cancelled"
    else:
        status = "no_reply"
    if not out_list:
        delivery = None
    else:
        delivery = next((d for d in ("dead_letter", "retry", "unknown") if d in deliveries), "sent")

    end_ts = None
    if out_list:
        end_ts = out_list[-1]["ts"]
    elif task_out and not statuses - TERMINAL:
        end_ts = max((t.get("updated_at") for t in task_out if t.get("updated_at")), default=None, key=str)

    timeline = [{"ts": inbound["ts"], "kind": "inbound", "seq": inbound["seq"]}]
    timeline += [{"ts": t["created_at"], "kind": "task", "task_id": t["task_id"], "status": t["status"]}
                 for t in task_out]
    timeline += [{"ts": c["ts"], "kind": "llm" if c["ok"] else "llm_retry",
                  "llm_request_id": c.get("llm_request_id")} for c in llm_calls]
    for o in out_list:
        timeline.append({"ts": o["ts"], "kind": "outbound", "seq": o["seq"]})
        timeline += [{"ts": r["ts"], "kind": "receipt", "seq": r["seq"], "outcome": r["outcome"]}
                     for r in o["receipts"]]
    timeline.sort(key=lambda item: (_parse_ts(item["ts"]) or datetime.max.replace(tzinfo=timezone.utc)))

    return {
        "inbound": {k: inbound.get(k) for k in ("seq", "ts", "session_id", "channel", "conversation_key",
                                                 "text", "context_text", "attachments")},
        "status": status, "delivery": delivery,
        "duration_ms": _ms(inbound["ts"], end_ts) if end_ts else None,
        "tasks": task_out, "llm_calls": llm_calls, "outbounds": out_list, "timeline": timeline,
    }


def summarize(flow: dict[str, Any]) -> dict[str, Any]:
    inbound = flow["inbound"]
    return {
        "inbound_seq": inbound["seq"], "ts": inbound["ts"], "session_id": inbound["session_id"],
        "channel": inbound["channel"], "conversation_key": inbound["conversation_key"],
        "text": inbound["text"], "reply": _clip(flow["outbounds"][-1]["text"]) if flow["outbounds"] else "",
        "status": flow["status"], "delivery": flow["delivery"],
        "duration_ms": flow["duration_ms"], "tasks": len(flow["tasks"]), "outbounds": len(flow["outbounds"]),
    }


def list_flows(eventlog: EventLog, *, limit: int, before_seq: int | None) -> dict[str, Any]:
    """Newest-first entry flows (internal dispatch inbounds excluded) in one reverse scan.

    A reverse scan meets every later event of a flow before its inbound, so the
    bucket for an inbound is complete when the inbound is reached.
    """
    bound = before_seq if before_seq is not None else eventlog.latest_seq + 1
    buckets: dict[int, list[dict[str, Any]]] = {}
    items: list[dict[str, Any]] = []
    truncated = False
    try:
        for evt in eventlog.iter_before():
            s = slim(evt)
            if s is None:
                continue
            if s["type"] == "inbound_message":
                bucket = buckets.pop(s["seq"], [])
                if s["seq"] < bound and not s["internal"]:
                    items.append(summarize(project_flow([s, *reversed(bucket)], [], {})))
                    if len(items) >= limit:
                        break
            elif s["source_inbound_seq"] < bound:
                buckets.setdefault(s["source_inbound_seq"], []).append(s)
    except EventHistoryGap:
        truncated = True
    return {"items": items, "truncated": truncated}


def find_audit(workspace_root: Path, request_id: str) -> Path | None:
    """The audit record of ``request_id`` under data/llm_audits/YYYYMMDD/, newest day first."""
    from engine.llm_audit import audit_dir, record_name

    try:
        days = sorted((d for d in audit_dir(workspace_root).iterdir() if d.is_dir()), reverse=True)
    except OSError:
        return None
    name = record_name(request_id)
    return next((d / name for d in days if (d / name).is_file()), None)


def audit_index(workspace_root: Path, request_ids: Iterable[str]) -> dict[str, str]:
    """request_id -> monitor link for those with an audit record on disk."""
    return {rid: AUDIT_LINK.format(rid) for rid in dict.fromkeys(r for r in request_ids if r)
            if find_audit(workspace_root, rid) is not None}


def flow_detail(eventlog: EventLog, usage_store: Any, workspace_root: Path, inbound_seq: int) -> dict[str, Any] | None:
    """Full projection of one flow; None when the inbound is unknown or beyond the scan limit."""
    events: list[dict[str, Any]] = []
    try:
        for evt in eventlog.iter_after(inbound_seq - 1):
            s = slim(evt, full=True)
            if not events:
                if s is None or s["type"] != "inbound_message" or s["seq"] != inbound_seq:
                    return None
                events.append(s)
            elif s is not None and s.get("source_inbound_seq") == inbound_seq:
                events.append(s)
    except EventHistoryGap:
        return None
    if not events:
        return None
    task_ids = [e["task_id"] for e in events if e["type"].startswith("task_") and "task_id" in e]
    rows = usage_store.rows_for_tasks(task_ids)
    request_ids = [str(r.get("llm_request_id") or "") for r in rows]
    request_ids += [str(e.get("llm_request_id") or "") for e in events if e["type"] == "llm_retry"]
    return project_flow(events, rows, audit_index(workspace_root, request_ids))
