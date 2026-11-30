"""/v1/inbound*：适配器入站消息投递、领取与确认。"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from ..state import SupervisorState
from ..types import (
    InboundAckIn,
    InboundAckOut,
    InboundMessageIn,
    InboundMessageOut,
    InboundWorkItem,
)
from ._deps import get_state

router = APIRouter()


@router.post("/v1/inbound", response_model=InboundMessageOut)
async def inbound(
    msg: InboundMessageIn,
    st: SupervisorState = Depends(get_state),
) -> InboundMessageOut:
    # 外部指定入口节点时按与 switch_node 同一条规则校验，不合规就拒绝（不建会话、不改用默认）。
    # 委派消息（dispatch_origin）由调用方精确指定子节点，不受此限。
    entry_node = str(msg.entry_node_id or "").strip()
    if entry_node and not msg.dispatch_origin:
        entry_error = st.entry_node_error(entry_node)
        if entry_error:
            raise HTTPException(status_code=400, detail=entry_error)
    direct_session_id = str(msg.session_id or "").strip()
    if direct_session_id:
        # [AutoC 2026-06-18] Direct session inbound is reserved for authenticated
        # web operators. Why: session_id bypasses the normal channel + conversation
        # key lookup and can address internal sessions. How: /v1/inbound is behind
        # the auth middleware (admin token); verify the session still exists.
        # Purpose: the System session browser can
        # send into a selected session without exposing a public session-id write API.
        with st._lock:
            if direct_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
        session_id = direct_session_id
    else:
        session_id = st.get_or_create_session(channel=msg.channel, conversation_key=msg.conversation_key)

    # [2026-06-06] Why: engine dispatch creates agent sessions via /v1/inbound
    # as independent top-level sessions, so session_children() cannot find them
    # and the frontend sidebar loses child nodes after refresh. How: when
    # dispatch_origin carries a parent_session_id, register the newly created
    # agent session as a child of the resolved parent. Purpose: /children API
    # and sidebar child-node tree stay consistent.
    if msg.dispatch_origin and isinstance(msg.dispatch_origin, dict):
        _dispatch_parent = str(msg.dispatch_origin.get("parent_session_id") or "").strip()
        if _dispatch_parent and session_id != _dispatch_parent:
            with st._lock:
                # Resolve entry branch to durable parent
                _resolved_parent = st._route_session_id_for_session_locked(_dispatch_parent)
                if not _resolved_parent:
                    _resolved_parent = _dispatch_parent
                st.parent_children.setdefault(_resolved_parent, set()).add(session_id)
                # Ensure parent_session_id, is_child, node_id are set on the
                # registry entry. Unlike get_or_create_child_session which
                # creates via on_child_session_created, inbound dispatch reuses
                # sessions created by get_or_create_session. Patch the existing
                # registry entry in place to avoid overwriting channel/ck.
                _entry_node = str(msg.entry_node_id or "").strip()
                _ctx_mode = str(msg.dispatch_context_mode or "").strip()
                _reg = st._session_store._registry.get(session_id)
                if isinstance(_reg, dict):
                    _reg.setdefault("is_child", True)
                    _reg["parent_session_id"] = _resolved_parent
                    # [2026-09-14] Why: 该条目由 get_or_create_session 创建，
                    # 不走 on_child_session_created，可能缺 last_active_at，
                    # 导致 24h TTL 与 session_children 的宽限判定只能退回
                    # created_at。How: 缺失时补当前时间，后续由终态写回刷新。
                    # Purpose: registry 字段与正常子会话保持一致。
                    _reg.setdefault("last_active_at", datetime.now(timezone.utc).isoformat())
                    if _entry_node:
                        _reg["node_id"] = _entry_node
                    if _ctx_mode:
                        _reg["context_mode"] = _ctx_mode
                    st._session_store._flush()

                # [AutoC 2026-09-13] Inherit parent workspace for dispatch children.
                # Why: spawn_worker and dispatch create child sessions via /v1/inbound
                # but never copy the parent's workspace binding, so children fall back
                # to the engine install directory and operate on production files.
                # How: when the child session has no workspace and the resolved parent
                # does, copy it before any task is created. Purpose: child agents work
                # in the same workspace as their parent without a race window.
                _parent_info = st.sessions.get(_resolved_parent)
                _child_info = st.sessions.get(session_id)
                if (
                    _parent_info is not None
                    and _child_info is not None
                    and getattr(_parent_info, "workspace", None)
                    and not getattr(_child_info, "workspace", None)
                ):
                    _child_info.workspace = dict(_parent_info.workspace)
                    st._session_store.update_workspace(session_id, _child_info.workspace)

    # [2026-05-28] 异步 dispatch 统一走 inbound：透传新增的 dispatch 字段到 payload。
    # 为什么：model_dump() 已包含这些字段，但 record_inbound_message_event 依赖
    #   payload dict 来传递给 _create_entry_task_for_inbound_locked。
    # 怎么改：无需额外处理，Pydantic model_dump 已包含新字段。
    # 目的：确保 dispatch_origin/dispatch_context_mode/dispatch_fork_from_session
    #   能通过 event payload 传递到 task 创建逻辑。
    # [2026-06-16] Why: welcome-page model selection must be persisted before
    # the entry task is created so the worker reads the correct provider on the
    # first run. How: apply the optional provider_override right after session
    # creation and before record_inbound_message_event. Purpose: no race between
    # setting the override and the task picking it up.
    if msg.provider_override and isinstance(msg.provider_override, dict):
        st.set_session_provider_override(session_id, msg.provider_override)

    evt = st.eventlog.append(
        session_id=session_id,
        component="shell",
        type_="inbound_message",
        payload=msg.model_dump(),
    )
    st.record_inbound_message_event(evt)
    inbound_seq = int(evt.get("seq", 0) or 0)
    return InboundMessageOut(session_id=session_id, inbound_seq=inbound_seq, accepted=True)


@router.get("/v1/inbound/next", response_model=InboundWorkItem)
async def inbound_next(
    worker_id: str = Query(..., min_length=1),
    lease_sec: float = Query(30.0, ge=1.0, le=600.0),
    st: SupervisorState = Depends(get_state),
) -> InboundWorkItem:
    st.mark_engine_seen(worker_id=worker_id)
    item = st.assign_next_inbound(worker_id=worker_id, lease_sec=float(lease_sec))
    if item is None:
        return Response(status_code=204)  # type: ignore[return-value]
    return InboundWorkItem.model_validate(item)


@router.post("/v1/inbound/{inbound_seq}/ack", response_model=InboundAckOut)
async def inbound_ack(
    inbound_seq: int,
    body: InboundAckIn,
    st: SupervisorState = Depends(get_state),
) -> InboundAckOut:
    ok = st.ack_inbound(inbound_seq=int(inbound_seq), worker_id=body.worker_id)
    if not ok:
        raise HTTPException(status_code=404, detail="inbound item not found")
    return InboundAckOut(ok=True)
