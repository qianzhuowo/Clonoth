"""/v1/admin/monitor/*、/v1/admin/config/changes：监控页数据（都从现有数据源按需投影，见 supervisor/monitor.py）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from .. import monitor
from ..config_audit import list_changes
from ..state import SupervisorState
from ._deps import get_state

router = APIRouter()


@router.get("/v1/admin/config/changes")
def config_changes(
    limit: int = Query(50, ge=1, le=200),
    before_seq: int | None = Query(None, ge=1),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    return list_changes(st.eventlog, limit=limit, before_seq=before_seq)


@router.get("/v1/admin/monitor/flows")
def monitor_flows(
    limit: int = Query(20, ge=1, le=100),
    before_seq: int | None = Query(None, ge=1),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    return monitor.list_flows(st.eventlog, limit=limit, before_seq=before_seq)


@router.get("/v1/admin/monitor/flows/{inbound_seq}")
def monitor_flow(inbound_seq: int, st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    flow = monitor.flow_detail(st.eventlog, st.usage_store, Path(st.workspace_root), inbound_seq)
    if flow is None:
        raise HTTPException(status_code=404, detail="入站不存在或已超出事件日志可扫描范围")
    return flow


@router.get("/v1/admin/monitor/llm-audits/{request_id}")
def monitor_llm_audit(request_id: str, st: SupervisorState = Depends(get_state)) -> Response:
    path = monitor.find_audit(Path(st.workspace_root), request_id)
    if path is None:
        raise HTTPException(status_code=404, detail="审计记录不存在（未开启或已清理）")
    return Response(content=path.read_bytes(), media_type="application/json")
