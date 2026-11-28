"""/v1/admin/usage/*：用量统计与价格表。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from ..state import SupervisorState
from ._deps import get_state

router = APIRouter()


@router.get("/v1/admin/usage/stats")
async def usage_stats(
    range: str = Query("today", pattern="^(today|7d|30d|all)$"),
    tz_offset: int = Query(480, ge=-1439, le=1439),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    return st.usage_store.get_stats(range, tz_offset)


@router.get("/v1/admin/usage/pricing")
async def usage_pricing(st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    return st.usage_store.get_pricing()


@router.post("/v1/admin/usage/pricing")
async def update_usage_pricing(
    body: dict[str, Any] = Body(...),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    store = st.usage_store
    try:
        if "overrides" in body:
            store.replace_overrides(body["overrides"])
        elif "model" in body and "pricing" in body:
            store.set_pricing(body["model"], body["pricing"])
        else:
            raise ValueError("provide model and pricing, or overrides")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return store.get_pricing()
