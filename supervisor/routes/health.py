"""/v1/health：运行状态；带合法凭据时才返回 workspace_root。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from .. import auth
from .._helpers import _now
from ..state import SupervisorState
from ..types import HealthOut
from ._deps import get_state

router = APIRouter()


@router.get("/v1/health", response_model=HealthOut)
async def health(request: Request, st: SupervisorState = Depends(get_state)) -> HealthOut:
    uptime = (_now() - st.started_at).total_seconds()
    is_authed = auth.is_authenticated(request)
    return HealthOut(
        run_id=st.eventlog.run_id, started_at=st.started_at,
        uptime_seconds=uptime,
        workspace_root=str(st.workspace_root) if is_authed else "",
    )
