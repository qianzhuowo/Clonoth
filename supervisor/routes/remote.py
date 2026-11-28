"""/v1/remote/*、/v1/admin/remote/workers、WS /v1/ws/worker：远程 worker 接入与远程工具调用。"""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from ..remote_workers import (
    RemoteCallNotFound,
    RemoteToolNotFound,
    RemoteWorkerBusy,
    RemoteWorkerManager,
    RemoteWorkerUnavailable,
)
from ..types import (
    RemoteCallCancelIn,
    RemoteCallCancelOut,
    RemoteCallCreateIn,
    RemoteCallCreateOut,
    RemoteCallResultOut,
    RemoteToolsOut,
    RemoteWorkerInfo,
)
from ._deps import get_remote_workers
from ._ws import send_worker_ws_json

logger = logging.getLogger(__name__)

router = APIRouter()


@router.websocket("/v1/ws/worker")
async def worker_ws(
    websocket: WebSocket,
    mgr: RemoteWorkerManager = Depends(get_remote_workers),
) -> None:
    """Remote worker protocol WebSocket endpoint."""
    token = ""
    auth_header = str(websocket.headers.get("authorization") or "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = str(websocket.query_params.get("token") or "").strip()

    await websocket.accept()
    connection_id = ""
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
        hello = json.loads(raw)
        if not isinstance(hello, dict):
            hello = {}
    except Exception:
        await send_worker_ws_json(websocket, {"type": "hello_ack", "accepted": False, "error": "invalid hello"})
        await websocket.close(code=4003, reason="invalid hello")
        return

    ack = await mgr.register_worker(websocket=websocket, token=token, hello=hello)
    await send_worker_ws_json(websocket, ack)
    if not ack.get("accepted"):
        await websocket.close(code=4003, reason=str(ack.get("error") or "worker rejected")[:120])
        return
    connection_id = str(ack.get("connection_id") or "")

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("invalid remote worker json: connection_id=%s", connection_id)
                continue
            if isinstance(message, dict):
                await mgr.handle_worker_message(connection_id, message)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("remote worker websocket failed: connection_id=%s", connection_id)
    finally:
        if connection_id:
            await mgr.unregister_worker(connection_id, reason="websocket_closed")


@router.get("/v1/remote/tools", response_model=RemoteToolsOut)
async def remote_tools(mgr: RemoteWorkerManager = Depends(get_remote_workers)) -> RemoteToolsOut:
    return RemoteToolsOut(tools=await mgr.list_tools_async())


@router.post("/v1/remote/calls", response_model=RemoteCallCreateOut)
async def remote_call_create(
    body: RemoteCallCreateIn,
    mgr: RemoteWorkerManager = Depends(get_remote_workers),
) -> RemoteCallCreateOut:
    try:
        call = await mgr.create_call(
            registered_name=body.registered_name,
            arguments=body.arguments,
            context=body.context,
            timeout_sec=body.timeout_sec,
        )
    except RemoteToolNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RemoteWorkerBusy as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RemoteWorkerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return RemoteCallCreateOut(call_id=call.call_id, worker_id=call.worker_id, status=call.status)


@router.get("/v1/remote/calls/{call_id}/result", response_model=RemoteCallResultOut)
async def remote_call_result(
    call_id: str,
    wait_sec: float = Query(0.0, ge=0.0, le=30.0),
    mgr: RemoteWorkerManager = Depends(get_remote_workers),
) -> Response | RemoteCallResultOut:
    try:
        result = await mgr.wait_call_result(call_id, wait_sec)
    except RemoteCallNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if result is None:
        status = await mgr.call_status(call_id)
        return Response(
            content=json.dumps({"ok": True, "call_id": call_id, "worker_id": status.get("worker_id"), "status": status.get("status", "running")}, ensure_ascii=False),
            status_code=202,
            media_type="application/json",
        )
    return RemoteCallResultOut.model_validate(result)


@router.post("/v1/remote/calls/{call_id}/cancel", response_model=RemoteCallCancelOut)
async def remote_call_cancel(
    call_id: str,
    body: RemoteCallCancelIn,
    mgr: RemoteWorkerManager = Depends(get_remote_workers),
) -> RemoteCallCancelOut:
    reason = str(body.reason or "task cancelled")
    try:
        await mgr.cancel_call(call_id, reason)
        status = await mgr.call_status(call_id)
    except RemoteCallNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RemoteWorkerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return RemoteCallCancelOut(call_id=call_id, status=str(status.get("status", "cancel_requested")))


@router.get("/v1/admin/remote/workers", response_model=list[RemoteWorkerInfo])
async def admin_remote_workers(
    mgr: RemoteWorkerManager = Depends(get_remote_workers),
) -> list[RemoteWorkerInfo]:
    return [RemoteWorkerInfo.model_validate(item) for item in await mgr.list_workers()]
