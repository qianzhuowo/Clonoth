"""会话查询：GET/POST/DELETE /v1/sessions*、messages、history、pending_approvals、children、running_tasks、tasks/by-node、context_window。"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from .._helpers import _now
from ..state import SupervisorState
from ..types import ApprovalStatus, TaskStatus
from ._deps import get_state

router = APIRouter()


@router.get("/v1/sessions/{session_id}/running_tasks")
async def session_running_tasks(
    session_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Bot 查询当前 session 中 running/pending 状态的 task 列表。
    自动收割 lease 过期超过 grace period 的僵尸 task。
    跳过 session 中存在 pending approval 的 task（等审批不算僵尸）。"""
    if session_id not in st.sessions:
        raise HTTPException(status_code=404, detail="session not found")
    now = _now()
    _GRACE = timedelta(seconds=180)
    tasks: list[dict[str, Any]] = []
    with st._lock:
        # [Fork/Merge 2026-05-12] running_tasks 查询主 session 时也返回入口分支任务。
        # 原因：adapter 以后需要在多个并发 branch 中选择显式 preempt 目标。
        # 做法：把主 session 与 parent→branches 索引合并为查询集合。
        # 目的：端点仍以主 session_id 调用，但能观察所有活跃分支。
        session_ids = {session_id, *st._entry_branch_ids_for_parent_locked(session_id)}
        # 检查该 session 或任一分支是否有 pending approval
        _has_pending_approval = any(
            a.status == ApprovalStatus.pending and a.session_id in session_ids
            for a in st.approvals.values()
        )
        for task in st.tasks.values():
            if task.session_id not in session_ids:
                continue
            if task.status not in (TaskStatus.running, TaskStatus.pending):
                continue
            # 收割僵尸：running + lease 过期超过 grace period
            # 但如果 session 有 pending approval，跳过回收（等审批是合法阻塞）
            # fix: lease_expires_at 为 None 时也视为僵尸，避免无 lease 的 running 任务永远无法被收割
            if (task.status == TaskStatus.running
                    and (not task.lease_expires_at or task.lease_expires_at + _GRACE < now)
                    and not _has_pending_approval):
                task.status = TaskStatus.failed
                task.updated_at = now
                task.lease_expires_at = None
                task.result = {"action": "fail", "error": "lease expired (zombie reaped)"}
                # 写事件，使 events.jsonl 与内存状态一致
                st.eventlog.append(
                    session_id=task.session_id,
                    component="supervisor",
                    type_="task_completed",
                    payload=task.model_dump(mode="json"),
                )
                # [Fork/Merge 2026-05-12] 僵尸回收是 fail 终态，也必须走统一路由。
                # 原因：入口分支被回收时需要 merge 回主 session，并输出错误事件。
                # 做法：复用 task_router 的 fail 路由。目的：避免 reaped branch 永久悬挂。
                st._route_completed_task_locked(task)
                continue
            _is_async = bool(task.input.get("_async_dispatch"))
            _is_system = bool(task.input.get("_system_task"))
            _is_scheduled = bool(task.input.get("schedule_id"))
            branch_session_id = str(task.input.get("branch_session_id") or "")
            if not branch_session_id and task.session_id != session_id:
                branch_session_id = task.session_id
            tasks.append({
                "task_id": task.task_id,
                "node_id": task.node_id or "",
                "status": task.status.value,
                "created_at": task.created_at.isoformat() if task.created_at else "",
                "caller_task_id": task.caller_task_id or "",
                "is_user_entry": bool(not task.caller_task_id and not _is_async and not _is_system and not _is_scheduled),
                "source_inbound_seq": task.source_inbound_seq,
                "branch_session_id": branch_session_id,
                "parent_session_id": str(task.input.get("parent_session_id") or (session_id if branch_session_id else "")),
            })
    return {"tasks": tasks}


# [2026-05-28] 按 node_id 查找 session 中活跃任务。
# 为什么：preempt_task 原本只接受 task_id（UUID），调用者需知道精确 ID 才能操作。
# 怎么改：新增端点，遍历 session 内所有活跃 task，按 node_id 匹配返回第一个。
# 目的：允许 engine 侧用 node_id（如 "bob"）定位子节点任务再执行 preempt。
@router.get("/v1/sessions/{session_id}/tasks/by-node/{node_id}")
async def session_task_by_node(
    session_id: str,
    node_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """按 node_id 查找 session 中活跃（running/pending）的 task。"""
    if session_id not in st.sessions:
        raise HTTPException(status_code=404, detail="session not found")
    with st._lock:
        # 与 running_tasks 端点一致，查询主 session 及其入口分支
        session_ids = {session_id, *st._entry_branch_ids_for_parent_locked(session_id)}
        for task in st.tasks.values():
            if task.session_id not in session_ids:
                continue
            if task.node_id != node_id:
                continue
            if task.status not in (TaskStatus.running, TaskStatus.pending):
                continue
            return {"task_id": task.task_id, "status": task.status.value}
    raise HTTPException(status_code=404, detail=f"no active task for node '{node_id}'")


@router.get("/v1/sessions")
async def list_sessions(
    channel: str = Query("", description="Filter by channel (e.g. 'web')"),
    type: str = Query("", description="Session type filter; 'web' is shorthand for channel='web'"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, description="Pagination offset applied after filtering and sorting"),
    st: SupervisorState = Depends(get_state),
) -> list[dict[str, Any]]:
    """List sessions, optionally filtered by channel/type and paginated."""
    # [2026-09-02] Why: the frontend sidebar only wants web sessions and the
    # system panel needs the true total count. How: 'type' maps the semantic
    # session kind to a channel filter, and 'offset' lets clients page past
    # the limit cap without losing older rows. Purpose: callers no longer
    # silently truncate when total sessions exceed the page limit.
    if not channel and str(type or "").strip().lower() == "web":
        channel = "web"
    results = []
    # [2026-06-06] Why: the frontend needs parent_session_id to distinguish
    # dispatch child sessions from top-level conversations without relying
    # on conversation_key string prefixes. How: look up the session registry
    # for parent_session_id and include it in the response. Purpose: sidebar
    # filtering uses structured metadata instead of fragile naming conventions.
    registry = getattr(st._session_store, "_registry", {})
    for sid, si in st.sessions.items():
        if channel and si.channel != channel:
            continue
        raw = registry.get(sid) if isinstance(registry, dict) else None
        parent_sid = str(raw.get("parent_session_id") or "").strip() if isinstance(raw, dict) else ""
        ws_name = ""
        if isinstance(si.workspace, dict):
            ws_name = str(si.workspace.get("name") or "").strip()
        results.append({
            "session_id": si.session_id,
            "conversation_key": si.conversation_key,
            "channel": si.channel,
            "parent_session_id": parent_sid,
            "workspace_name": ws_name,
            "created_at": si.created_at.isoformat() if si.created_at else "",
            "updated_at": si.updated_at.isoformat() if si.updated_at else "",
        })
    # Sort by updated_at desc, most recent first
    results.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return results[offset:offset + limit]


@router.post("/v1/sessions/get_or_create")
async def get_or_create_session(
    body: dict[str, Any] = Body(...),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Get or create a session by channel + conversation_key. No task created."""
    channel = str(body.get("channel") or "").strip()
    conv_key = str(body.get("conversation_key") or "").strip()
    if not conv_key:
        raise HTTPException(status_code=400, detail="conversation_key is required")
    if not channel:
        channel = conv_key.split(":", 1)[0] if ":" in conv_key else "unknown"
    with st._lock:
        session_id = st.get_or_create_session(channel=channel, conversation_key=conv_key)
    return {"session_id": session_id, "conversation_key": conv_key}


@router.delete("/v1/sessions/{session_id}")
async def delete_session(
    session_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Delete a session and its conversation store."""
    if session_id not in st.sessions:
        raise HTTPException(status_code=404, detail="session not found")
    si = st.sessions[session_id]
    # Remove from sessions and conversation_map
    with st._lock:
        del st.sessions[session_id]
        conv_key = si.conversation_key
        if conv_key and st.conversation_map.get(conv_key) == session_id:
            del st.conversation_map[conv_key]
    # Delete ConversationStore JSONL
    try:
        from pathlib import Path
        from engine.conversation_store import ConversationStore
        conv_store = ConversationStore(Path(st.workspace_root) / "data" / "conversations")
        conv_store.delete(session_id)
    except Exception:
        pass
    # Clean up node contexts
    try:
        from engine.context_store import cleanup_session_contexts
        cleanup_session_contexts(st.workspace_root, session_id)
    except Exception:
        pass
    # Mark as reset in sessions.json
    try:
        st._session_store.on_session_reset(session_id)
    except Exception:
        pass
    return {"ok": True, "session_id": session_id}


@router.get("/v1/sessions/{session_id}/messages")
async def session_messages(
    session_id: str,
    limit: int = Query(50, ge=0, le=500),
    st: SupervisorState = Depends(get_state),
) -> list[dict[str, Any]]:
    return st.session_messages(session_id=session_id, limit=limit)


@router.get("/v1/sessions/{session_id}/history")
async def session_history(
    session_id: str,
    limit: int = Query(0, ge=0, le=10000, description="Max messages to return (0=all). Applied after all processing as a tail slice."),
    offset: int = Query(0, ge=0, le=100000, description="Offset from the end. 0=latest page. offset=50,limit=50 returns messages 50-99 from the end."),
    task_id: str = Query("", description="Filter messages by source_task_id"),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Structured message history from ConversationStore (for web frontend).

    Returns {messages: [...], total: N, has_more: bool}.
    When limit>0, returns a tail-slice window: the last `limit` messages
    starting from `offset` from the end.
    """
    all_messages = st.session_history_structured(session_id=session_id, limit=0, task_id=task_id.strip() or None)
    total = len(all_messages)
    if limit > 0:
        # offset=0, limit=50 → last 50 messages (all_messages[-50:])
        # offset=50, limit=50 → messages [-100:-50]
        end_index = total - offset
        start_index = max(0, end_index - limit)
        if end_index <= 0:
            return {"messages": [], "total": total, "has_more": False}
        page = all_messages[start_index:end_index]
        return {"messages": page, "total": total, "has_more": start_index > 0}
    return {"messages": all_messages, "total": total, "has_more": False}


@router.get("/v1/sessions/{session_id}/pending_approvals")
async def session_pending_approvals(
    session_id: str,
    st: SupervisorState = Depends(get_state),
) -> list[dict[str, Any]]:
    """Pending approvals for a session (including entry branches)."""
    with st._lock:
        session_ids = {session_id, *st._entry_branch_ids_for_parent_locked(session_id)}
        results = []
        for a in st.approvals.values():
            if a.status == ApprovalStatus.pending and a.session_id in session_ids:
                results.append(a.model_dump(mode='json'))
    return results


@router.get("/v1/sessions/{session_id}/children")
async def session_children(
    session_id: str,
    st: SupervisorState = Depends(get_state),
) -> list[dict[str, Any]]:
    """Child sessions for a parent session, used by the web frontend refresh path."""
    # [2026-06-03] Why: frontend childNodes is memory-only and cannot be rebuilt
    # from /history. How: expose the supervisor's durable child-session registry
    # through a small read-only endpoint. Purpose: page refresh restores child
    # status rows and can navigate to each child session's own /history stream.
    return st.session_children(session_id=session_id)


@router.get("/v1/sessions/{session_id}/context_window")
async def session_context_window(
    session_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """获取 session 当前上下文窗口的 token 用量信息。"""
    with st._lock:
        # [Fork/Merge 2026-05-17] Why: context_usage events are emitted on the
        # parent route session while branch sessions are temporary storage.
        # How: normalize entry branches to the parent for this read endpoint.
        # Purpose: get_context_window reports real session usage.
        route_session_id = st._route_session_id_for_session_locked(session_id)
        if route_session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")
    return st.get_session_context_usage(route_session_id)
