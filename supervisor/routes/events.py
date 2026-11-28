"""会话事件流：/v1/sessions/{id}/outbound、GET/POST /v1/sessions/{id}/events、/v1/events，以及 WS /v1/sessions/{id}/ws 与全局 WS /v1/ws。"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect

from .. import auth
from ..state import SupervisorState
from ..types import (
    Event,
    HandoffEventIn,
    OutboundMessageIn,
    OutboundMessageOut,
    TaskStatus,
)
from ._deps import get_state
from ._ws import WS_HEARTBEAT_SEC, WS_INITIAL_MESSAGE_TIMEOUT_SEC, send_ws_json

router = APIRouter()


@router.post("/v1/sessions/{session_id}/outbound", response_model=OutboundMessageOut)
async def session_outbound(
    session_id: str,
    body: OutboundMessageIn,
    st: SupervisorState = Depends(get_state),
) -> OutboundMessageOut:
    try:
        st.append_outbound_message(
            session_id=session_id,
            text=str(body.text or ""),
            attachments=body.attachments,
            source_inbound_seq=body.source_inbound_seq,
            llm_request_id=body.llm_request_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="session not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e) or "bad request")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e) or "conflict")
    return OutboundMessageOut(ok=True)


@router.get("/v1/sessions/{session_id}/events", response_model=list[Event])
async def session_events(
    session_id: str,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(5000, ge=1, le=5000),
    st: SupervisorState = Depends(get_state),
) -> list[Event]:
    evts = st.list_events(session_id=session_id, after_seq=after_seq)
    out: list[Event] = []
    for e in evts:
        # Why: session event payloads can include large task snapshots. How:
        # stop conversion once the requested page size is reached. Purpose:
        # keep per-session polling from serializing the whole memory window.
        if len(out) >= limit:
            break
        try:
            out.append(
                Event(
                    schema_version=int(e.get("schema_version", 1)),
                    seq=int(e.get("seq", 0)),
                    event_id=str(e.get("event_id")),
                    ts=datetime.fromisoformat(str(e.get("ts"))),
                    run_id=str(e.get("run_id")),
                    session_id=str(e.get("session_id")),
                    component=str(e.get("component")),
                    type=str(e.get("type")),
                    payload=dict(e.get("payload") or {}),
                )
            )
        except Exception:
            continue
    return out


@router.websocket("/v1/sessions/{session_id}/ws")
async def session_ws(
    websocket: WebSocket,
    session_id: str,
    st: SupervisorState = Depends(get_state),
) -> None:
    """Stream durable EventLog rows for one session over WebSocket."""
    if not await auth.verify_ws(websocket):
        await websocket.close(code=4003, reason="unauthorized")
        return
    if session_id not in st.sessions:
        await websocket.close(code=4004, reason="session not found")
        return
    await websocket.accept()

    # [2026-06-03] Why: replay is removed. WS is a pure live-forward stream.
    # Clients rebuild historical state via GET /v1/sessions/{id}/history.
    # How: consume the optional initial message for backward compat, then go
    # straight to the live event loop. Purpose: eliminate catch-up replay that
    # caused stale events (e.g. old approval_requested) to be re-delivered.
    try:
        await asyncio.wait_for(
            websocket.receive_text(),
            timeout=WS_INITIAL_MESSAGE_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        pass
    except WebSocketDisconnect:
        return
    except Exception:
        pass

    queue = st.eventlog.subscribe(session_id)
    sent_seq = 0
    receive_task: asyncio.Task | None = None
    try:
        receive_task = asyncio.create_task(websocket.receive_text())
        while True:
            event_task = asyncio.create_task(queue.get())
            done, _pending = await asyncio.wait(
                {event_task, receive_task},
                timeout=WS_HEARTBEAT_SEC,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if not done:
                event_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await event_task
                await send_ws_json(websocket, {"type": "ping"})
                continue

            if event_task in done:
                evt = event_task.result()
                try:
                    evt_seq = int(evt.get("seq", 0) or 0)
                except Exception:
                    evt_seq = 0
                if evt_seq > sent_seq:
                    await send_ws_json(websocket, evt)
                    sent_seq = evt_seq
            else:
                event_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await event_task

            if receive_task in done:
                try:
                    receive_task.result()
                except WebSocketDisconnect:
                    break
                except Exception:
                    break
                # [WS events 2026-05-17] Why: clients may send harmless control
                # frames after the initial last_seq. How: consume and ignore the
                # text, then wait for the next client frame. Purpose: a normal
                # client message does not terminate the event stream.
                receive_task = asyncio.create_task(websocket.receive_text())
    except WebSocketDisconnect:
        pass
    finally:
        if receive_task is not None and not receive_task.done():
            receive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await receive_task
        elif receive_task is not None and receive_task.done():
            with contextlib.suppress(Exception):
                receive_task.result()
        st.eventlog.unsubscribe(session_id, queue)


@router.websocket("/v1/ws")
async def global_ws(websocket: WebSocket, st: SupervisorState = Depends(get_state)) -> None:
    """Stream durable EventLog rows for all sessions over WebSocket."""
    if not await auth.verify_ws(websocket):
        await websocket.close(code=4003, reason="unauthorized")
        return
    await websocket.accept()

    # [2026-06-03] Why: replay is removed. WS is a pure live-forward stream.
    # Web frontend rebuilds state via loadSessionHistoryIntoStore(); SDK uses
    # _init_seq() to fast-forward before connecting. No client depends on WS
    # catch-up replay. How: consume the optional initial message for backward
    # compat, then go straight to the live loop. Purpose: eliminate full-history
    # replay that caused 109KB tool_call_end events to blow up browsers and
    # stale approval_requested events to trigger 404 auto-approve errors.
    try:
        await asyncio.wait_for(
            websocket.receive_text(),
            timeout=WS_INITIAL_MESSAGE_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        pass
    except WebSocketDisconnect:
        return
    except Exception:
        pass

    queue = st.eventlog.subscribe_global()
    sent_seq = 0
    receive_task: asyncio.Task | None = None
    try:
        receive_task = asyncio.create_task(websocket.receive_text())
        while True:
            event_task = asyncio.create_task(queue.get())
            done, _pending = await asyncio.wait(
                {event_task, receive_task},
                timeout=WS_HEARTBEAT_SEC,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if not done:
                event_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await event_task
                await send_ws_json(websocket, {"type": "ping"})
                continue

            if event_task in done:
                evt = event_task.result()
                try:
                    evt_seq = int(evt.get("seq", 0) or 0)
                except Exception:
                    evt_seq = 0
                if evt_seq > sent_seq:
                    await send_ws_json(websocket, evt)
                    sent_seq = evt_seq
            else:
                event_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await event_task

            if receive_task in done:
                try:
                    receive_task.result()
                except WebSocketDisconnect:
                    break
                except Exception:
                    break
                # [WS events 2026-05-19] Why: clients may send control frames
                # after the initial last_seq. How: consume and ignore each text
                # frame, then wait for another. Purpose: keep global streaming
                # behavior aligned with the per-session WebSocket endpoint.
                receive_task = asyncio.create_task(websocket.receive_text())
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if receive_task is not None and not receive_task.done():
            receive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await receive_task
        elif receive_task is not None and receive_task.done():
            # [2026-06-03] Why: a finished receive_task whose exception was never
            # retrieved causes 'Task exception was never retrieved' warnings.
            # How: consume the result/exception so Python GC does not warn.
            # Purpose: clean shutdown of the global WS without log noise.
            with contextlib.suppress(Exception):
                receive_task.result()
        st.eventlog.unsubscribe_global(queue)


@router.get("/v1/events", response_model=list[Event])
async def global_events(
    after_seq: int = Query(0, ge=0),
    types: str = Query("", description="comma-separated event types to filter"),
    limit: int = Query(5000, ge=1, le=5000),
    st: SupervisorState = Depends(get_state),
) -> list[Event]:
    evts = st.eventlog.list_all_events(after_seq=after_seq)
    type_filter = {t.strip() for t in types.split(",") if t.strip()} if types else set()
    out: list[Event] = []
    for e in evts:
        if type_filter and str(e.get("type")) not in type_filter:
            continue
        if len(out) >= limit:
            break
        try:
            # Why: /v1/events may contain large task snapshots even with the
            # in-memory ring bounded. How: honor the explicit page limit
            # during conversion instead of materializing every cached Event.
            # Purpose: prevent polling/debug requests from serializing many
            # megabytes when the caller asks for a small page.
            out.append(Event(
                schema_version=int(e.get("schema_version", 1)),
                seq=int(e.get("seq", 0)),
                event_id=str(e.get("event_id")),
                ts=datetime.fromisoformat(str(e.get("ts"))),
                run_id=str(e.get("run_id")),
                session_id=str(e.get("session_id")),
                component=str(e.get("component")),
                type=str(e.get("type")),
                payload=dict(e.get("payload") or {}),
            ))
        except Exception:
            continue
    return out


@router.post("/v1/sessions/{session_id}/events")
async def session_event(
    session_id: str,
    ev: HandoffEventIn,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    if session_id not in st.sessions:
        raise HTTPException(status_code=404, detail="session not found")

    transient = ev.type in {"stream_delta", "stream_end", "tool_call_delta"}
    # [tool-stream 2026-05-19] tool_call_delta 是实时展示事件，不写入 JSONL。
    # 原因：参数片段可能很碎，持久化会膨胀事件日志且与 stream_delta 语义一致。
    # 做法：把它加入 supervisor transient 类型集合。
    # 目的：WebSocket 继续实时广播，但磁盘事件日志只保留稳定状态事件。
    if ev.type == "context_usage":
        transient = True
    evt = st.eventlog.append(
        session_id=session_id,
        component="shell",
        type_=ev.type,
        payload=dict(ev.payload or {}),
        transient=transient,
    )
    if ev.type == "outbound_message":
        st.record_outbound_message_event(evt)
    if ev.type == "context_usage":
        st.update_context_usage(session_id, dict(ev.payload or {}))
    # [AutoC 2026-06-03] Why: scheduler stale-task reaper checks task.updated_at
    # but the engine heartbeat (renew_lease) only refreshes lease_expires_at,
    # causing live tasks to be falsely reaped after 10 min of no state mutation.
    # How: extract task_id from event payload and touch updated_at on running
    # tasks. Purpose: any engine activity (stream_delta, tool events, replies)
    # resets the stale timer so only truly dead tasks get reaped.
    _evt_task_id = str((ev.payload or {}).get("task_id") or "").strip()
    if _evt_task_id:
        with st._lock:
            _evt_task = st.tasks.get(_evt_task_id)
            if _evt_task is not None and _evt_task.status == TaskStatus.running:
                _evt_task.updated_at = datetime.now(timezone.utc)
                # [AutoC 2026-06-09] Activity heartbeat: only real
                # production events update last_activity_at (not lease).
                _evt_task.last_activity_at = datetime.now(timezone.utc)
                # [AutoC 2026-06-04] Why: GET /v1/admin/tasks/active must
                # return the current activity of each task without relying on
                # EventLog or frontend WS inference. How: update current_phase
                # and current_detail on the live Task object whenever a
                # transient event arrives. Purpose: modal shows real-time
                # task state on first open, not just after WS events.
                _ev_type = ev.type
                _payload = ev.payload or {}
                if _ev_type == "stream_delta":
                    _evt_task.current_phase = "thinking" if _payload.get("type") == "thinking" else "generating"
                    _evt_task.current_detail = ""
                elif _ev_type == "stream_end":
                    _evt_task.current_phase = ""
                    _evt_task.current_detail = ""
                elif _ev_type == "tool_call_start":
                    _evt_task.current_phase = "tool_call"
                    _evt_task.current_detail = str(_payload.get("tool_name") or "")
                elif _ev_type == "tool_call_end":
                    _evt_task.current_phase = ""
                    _evt_task.current_detail = ""
                elif _ev_type == "approval_requested":
                    _evt_task.current_phase = "awaiting_approval"
                    _evt_task.current_detail = str(_payload.get("tool_name") or "")
                elif _ev_type == "approval_decided":
                    _evt_task.current_phase = ""
                    _evt_task.current_detail = ""
    return {"ok": True}
