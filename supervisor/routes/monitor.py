"""/v1/admin/config/changes：配置变更记录（EventLog 的 config_changed 事件，按 seq 倒序分页）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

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
