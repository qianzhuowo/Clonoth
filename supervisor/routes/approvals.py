"""/v1/approvals*、/v1/ops/request：审批请求、查询、裁决与运维操作申请。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from ..state import SupervisorState
from ..types import (
    Approval,
    ApprovalDecisionIn,
    ApprovalRequestIn,
    OpRequestIn,
    OpRequestOut,
)
from ._deps import get_state

router = APIRouter()


@router.post("/v1/approvals/request", response_model=Approval)
async def approval_request(
    inp: ApprovalRequestIn,
    st: SupervisorState = Depends(get_state),
) -> Approval:
    # [AutoC 2026-05-31] Why: direct approval API callers may know which tool
    # produced the request. How: forward optional identity fields accepted by
    # ApprovalRequestIn. Purpose: both direct and policy-created approvals can
    # render inside ToolCallCard when possible.
    return st.create_approval(
        session_id=inp.session_id,
        operation=inp.operation,
        details=inp.details,
        tool_call_id=inp.tool_call_id,
        node_id=inp.node_id,
        task_id=inp.task_id,
    )


@router.get("/v1/approvals/{approval_id}", response_model=Approval)
async def approval_get(approval_id: str, st: SupervisorState = Depends(get_state)) -> Approval:
    if approval_id not in st.approvals:
        raise HTTPException(status_code=404, detail="approval not found")
    return st.approvals[approval_id]


@router.post("/v1/approvals/{approval_id}", response_model=Approval)
async def approval_decide(
    approval_id: str,
    body: ApprovalDecisionIn,
    st: SupervisorState = Depends(get_state),
) -> Approval:
    # A terminal approval (timed out / reset / already answered) must not be
    # reported as a fresh success: 409 lets the SDK and adapters say "未生效".
    try:
        a = st.decide_approval(
            approval_id=approval_id, decision=body.decision, comment=body.comment,
            require_pending=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if a is None:
        raise HTTPException(status_code=404, detail="approval not found")
    return a


@router.post("/v1/ops/request", response_model=OpRequestOut)
async def ops_request(inp: OpRequestIn, st: SupervisorState = Depends(get_state)) -> OpRequestOut:
    # [AutoC 2026-05-31] Why: ops/request is the policy path used by tools.
    # How: pass optional tool_call_id/node_id/task_id through to the supervisor
    # state layer. Purpose: approval_requested events can update the active tool
    # card instead of creating a detached approval card.
    return st.request_operation(
        session_id=inp.session_id,
        op=inp.op,
        parameters=inp.parameters,
        tool_call_id=inp.tool_call_id,
        node_id=inp.node_id,
        task_id=inp.task_id,
        workspace=inp.workspace,
    )
