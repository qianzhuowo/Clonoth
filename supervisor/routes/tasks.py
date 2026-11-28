"""/v1/tasks/*：engine 任务领取、完成、取消、抢占、续租、按节点查询与异步派发。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from ..state import SupervisorState
from ..types import (
    Task,
    TaskCompleteIn,
    TaskKind,
    TaskStatus,
)
from ._deps import get_state

router = APIRouter()


@router.get("/v1/tasks/next", response_model=Task)
async def task_next(
    worker_id: str = Query(..., min_length=1),
    lease_sec: float = Query(120.0, ge=1.0, le=3600.0),
    st: SupervisorState = Depends(get_state),
) -> Task:
    st.mark_engine_seen(worker_id=worker_id)
    item = st.assign_next_task(worker_id=worker_id, lease_sec=float(lease_sec))
    if item is None:
        return Response(status_code=204)  # type: ignore[return-value]
    return Task.model_validate(item)


@router.post("/v1/tasks/{task_id}/complete")
async def task_complete(
    task_id: str,
    body: TaskCompleteIn,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    task = st.complete_task(task_id=task_id, worker_id=body.worker_id, result=dict(body.result or {}))
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"ok": True, "task_id": task.task_id, "status": task.status.value}


@router.get("/v1/tasks/{task_id}/cancelled")
async def task_cancelled(task_id: str, st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    return {"cancelled": st.is_task_cancelled(task_id)}


@router.post("/v1/tasks/{task_id}/preempt")
async def task_preempt(
    task_id: str,
    request: Request,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Bot 调用：标记单个 task 为 preempt_requested。"""
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    msg = str(body.get("message", "") or "")
    raw_atts = body.get("attachments", [])
    atts = raw_atts if isinstance(raw_atts, list) else []
    ok = st.preempt_task(task_id, message=msg, attachments=atts)
    if not ok:
        raise HTTPException(status_code=404, detail="task not found or not active")
    return {"ok": True, "task_id": task_id}


@router.get("/v1/tasks/{task_id}/preempted")
async def task_preempted(task_id: str, st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    """Engine 查询：task 是否被请求 preempt。"""
    return st.is_task_preempted(task_id)


@router.post("/v1/tasks/{task_id}/preempt_consumed")
async def task_preempt_consumed(
    task_id: str, body: dict[str, Any] | None = Body(default=None),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Engine 读取完 preempt message 后调用，清空 message 防止重复注入。

    [2026-09-13] 可选 body 携带实际消费内容。Why: 无条件全清会丢失消费期间
    并发追加的消息（异步工具结果/子任务回调）。How: engine 传 consumed_message
    与 consumed_attachment_count，旧调用不带 body 时退化为全清保持兼容。
    """
    body = body or {}
    # None denotes the legacy call; an explicit empty string acknowledges
    # an interrupt without consuming text appended while the engine worked.
    consumed_message = str(body.get("consumed_message") or "") if "consumed_message" in body else None
    try:
        consumed_attachment_count = int(body.get("consumed_attachment_count", 0))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "consumed_attachment_count must be an integer") from exc
    result = st.consume_preempt_message(
        task_id,
        consumed_message=consumed_message,
        consumed_attachment_count=consumed_attachment_count,
    )
    return {"ok": True, **result}


# [2026-05-28] 全局按 node_id 查找活跃任务（跨 session）。
# 为什么：dispatch 到持久节点的任务运行在独立 session 上，调用方不知道目标 session_id。
# 怎么改：新增端点，遍历所有活跃 task，按 node_id 匹配返回第一个。
# 目的：支持 preempt_task 跨 session 查找持久节点任务。
@router.get("/v1/tasks/active-by-node/{node_id}")
async def global_task_by_node(
    node_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """[2026-05-28] 全局查找指定 node_id 的活跃任务（running/pending）。

    遍历所有任务，不限定 session。用于跨 session 定位持久节点任务。
    """
    with st._lock:
        for task in st.tasks.values():
            if task.node_id != node_id:
                continue
            if task.status not in (TaskStatus.running, TaskStatus.pending):
                continue
            return {
                "task_id": task.task_id,
                "session_id": task.session_id,
                "status": task.status.value,
            }
    raise HTTPException(status_code=404, detail=f"no active task for node '{node_id}'")


@router.post("/v1/tasks/{task_id}/renew_lease")
async def renew_lease(
    task_id: str,
    body: dict[str, Any],
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    worker_id = str(body.get("worker_id") or "").strip()
    lease_sec = float(body.get("lease_sec", 120.0))
    ok = st.renew_lease(task_id, worker_id, lease_sec)
    return {"ok": ok}


@router.post("/v1/tasks/{task_id}/cancel")
async def task_cancel(task_id: str, st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    """取消单个 task 及其所有子任务链。"""
    result = st.cancel_single_task(task_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error", "cancel failed"))
    return result


# ---- 异步委派 API ----
@router.post("/v1/tasks/dispatch-async")
async def dispatch_async(
    request: Request,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """异步委派子节点：创建子任务后立即返回 task_id，父任务不挂起。"""
    body = await request.json()

    session_id = str(body.get("session_id") or "").strip()
    session_generation = int(body.get("session_generation", 1))
    node_id = str(body.get("node_id") or "").strip()
    instruction = str(body.get("instruction") or "").strip()
    context_mode = str(body.get("context_mode") or "accumulate").strip()
    context_key = str(body.get("context_key") or "").strip() or None
    source_inbound_seq = body.get("source_inbound_seq")
    caller_node_id = str(body.get("caller_node_id") or "").strip()
    # [Fork/Merge 2026-05-17] Why: newer engine workers include the parent
    # route session when an async dispatch is requested from a branch. How:
    # read it as a fallback for branch index recovery. Purpose: async children
    # are anchored to the durable conversation even if branch indexes are stale.
    parent_session_id = str(body.get("parent_session_id") or "").strip()
    # [2026-04-22] 读取父节点传来的附件列表，透传到 input_data 供 runner.py 消费
    attachments = body.get("attachments")

    if not session_id or not node_id:
        raise HTTPException(status_code=400, detail="session_id and node_id required")
    if session_id not in st.sessions:
        raise HTTPException(status_code=404, detail="session not found")

    input_data: dict[str, Any] = {
        "instruction": instruction,
        "_async_dispatch": True,
        "_caller_node_id": caller_node_id,
    }
    # [2026-04-22] 将附件列表注入 input_data，runner.py L594 已支持读取 input_data["attachments"]
    if attachments and isinstance(attachments, list):
        input_data["attachments"] = attachments
    if context_key:
        input_data["_context_key"] = context_key

    src_seq: int | None = None
    if source_inbound_seq is not None:
        try:
            src_seq = int(source_inbound_seq)
        except (ValueError, TypeError):
            pass

    with st._lock:
        # [2026-05-14] 异步子任务应挂到 parent session 而非 caller 的 branch。
        # 问题：caller 跑在 entry branch 上，caller finish 后 branch 被清理，
        # 导致异步子任务被连带 cancelled。
        # 修复：如果 session_id 是 entry branch，追溯到 parent session。
        # 子任务完成后 _inject_async_dispatch_result_locked 会往 parent 注入
        # inbound 并 fork 新 branch 处理结果，路径不受影响。
        st._ensure_entry_branch_indexes_locked()
        _task_session_id = session_id
        _task_generation = session_generation
        _parent_of_branch = st.entry_branch_parents.get(session_id)
        if not _parent_of_branch and parent_session_id:
            # [Fork/Merge 2026-05-17] Why: a restarted supervisor may have to
            # infer branch ancestry from the request payload or sessions.json.
            # How: trust parent_session_id only when the supplied session is an
            # entry branch for that parent. Purpose: avoid misrouting ordinary
            # child sessions while recovering branch async dispatch routing.
            if st._is_entry_branch_session_locked(session_id, parent_session_id=parent_session_id):
                _parent_of_branch = parent_session_id
        if _parent_of_branch:
            _task_session_id = _parent_of_branch
            _task_generation = st._current_session_generation_locked(_task_session_id) or 1

        # Child Session 隔离（Phase B）：async dispatch 也走 child session
        _child_sid, _is_new = st.get_or_create_child_session(
            _task_session_id, node_id, context_key or "", context_mode,
        )
        input_data["child_session_id"] = _child_sid
        input_data["context_mode"] = context_mode
        input_data["use_context"] = False
        if context_mode == "fork":
            input_data["fork_from_session_id"] = _task_session_id
        # 审计报告 Step 1（2026-04-16）：删除 async dispatch 的 accumulate fallback。
        # engine/runner.py:514 在 child_session_id 非空时会无条件清空 context_ref，
        # 此 fallback 注入永远不会被消费，属于兼容期死代码。

        task = st._create_task_locked(
            session_id=_task_session_id,
            session_generation=_task_generation,
            kind=TaskKind.node,
            node_id=node_id,
            input_data=input_data,
            continuation={},
            source_inbound_seq=src_seq,
            caller_task_id=None,
        )

    return {"ok": True, "task_id": task.task_id}
