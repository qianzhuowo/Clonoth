"""engine 协议：/v1/engine/register、/v1/async_tools*、/v1/admin/async_tools*、/v1/tools/reload*。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from ..state import SupervisorState
from ._deps import get_state

router = APIRouter()


@router.post("/v1/engine/register")
async def engine_register(
    body: dict[str, Any],
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Engine worker registers itself with a generation ID on startup.

    Direction 2: triggers cleanup of orphaned tasks from previous generations.
    Direction 2: triggers cleanup of orphaned tasks from previous generations.
    """
    worker_id = str(body.get("worker_id") or "").strip()
    generation_id = str(body.get("generation_id") or "").strip()
    if not worker_id or not generation_id:
        raise HTTPException(status_code=400, detail="worker_id and generation_id required")
    result = st.register_engine(worker_id, generation_id)
    return result


@router.post("/v1/async_tools")
async def async_tool_register(
    body: dict[str, Any],
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Engine 调用：登记一个异步工具启动。"""
    return st.register_async_tool(body)


@router.post("/v1/async_tools/{async_id}/finish")
async def async_tool_finish(
    async_id: str,
    body: dict[str, Any],
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Engine 调用：标记异步工具完成或失败。"""
    return st.finish_async_tool(async_id, body)


@router.get("/v1/admin/async_tools")
async def admin_async_tools(st: SupervisorState = Depends(get_state)) -> list[dict[str, Any]]:
    """Admin 查询：当前全部异步工具条目（含 running/lost/done/failed/cancelled）。"""
    return st.list_async_tools()


@router.post("/v1/admin/async_tools/{async_id}/cancel")
async def admin_async_tool_cancel(
    async_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Admin 请求取消一个 running 的异步工具；engine 轮询消费。"""
    result = st.cancel_async_tool(async_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "unknown"))
    return result


@router.get("/v1/async_tools/pending_cancels")
async def async_tools_pending_cancels(
    worker_id: str,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Engine 轮询：拉取并清空该 worker 的待消费取消队列。内部端点，不鉴权。"""
    return {"ok": True, "async_ids": st.pull_pending_cancels(worker_id)}


@router.get("/v1/tools/reload-seq")
async def tools_reload_seq(st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    return {"seq": st.tools_reload_seq()}


@router.post("/v1/tools/reload")
async def tools_reload_trigger(st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    seq = st.bump_tools_reload()
    return {"ok": True, "seq": seq}
