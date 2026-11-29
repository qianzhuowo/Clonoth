"""/v1/admin/state、/v1/admin/tasks/active、/v1/admin/restart：运维视图与重启。"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request

from clonoth_fs import atomic_write_json

from .._helpers import _now
from ..process_manager import ProcessManager
from ..state import SupervisorState
from ..types import (
    AdminStateOut,
    RestartIn,
    RestartOut,
    TaskStatus,
)
from ._deps import get_process_manager, get_state

router = APIRouter()


@router.get("/v1/admin/state", response_model=AdminStateOut)
async def admin_state(st: SupervisorState = Depends(get_state)) -> AdminStateOut:
    return st.admin_state()


@router.get("/v1/admin/tasks/active")
async def admin_active_tasks(st: SupervisorState = Depends(get_state)) -> list[dict[str, Any]]:
    active_statuses = {TaskStatus.running, TaskStatus.pending, TaskStatus.suspended}
    result: list[dict[str, Any]] = []
    with st._lock:
        for t in st.tasks.values():
            if t.status not in active_statuses:
                continue
            # [AutoC 2026-06-04] Why: the System dashboard modal needs task
            # details, but full Task objects include large input/result and
            # continuation payloads. How: return only identifying metadata and
            # timestamps while holding the state lock during iteration. Purpose:
            # operators can inspect active work without leaking heavy payloads or
            # racing concurrent task updates.
            # [AutoC 2026-06-04] Why: operators need enough context to
            # identify a task in the modal, but returning full Task.input can be
            # large or sensitive. How: extract only text/instruction, normalize it
            # to a trimmed string, and cap it at 200 characters. Purpose: the
            # active-task API supports a safe human-readable input preview.
            input_text = str(t.input.get("text") or t.input.get("instruction") or "").strip()
            result.append({
                "task_id": t.task_id,
                "session_id": t.session_id,
                "node_id": t.node_id,
                "status": t.status.value,
                "kind": t.kind.value,
                "created_at": t.created_at.isoformat(),
                "updated_at": t.updated_at.isoformat(),
                "worker_id": t.worker_id,
                "caller_task_id": t.caller_task_id,
                "input_summary": input_text[:200] if input_text else "",
                "cancel_requested": t.cancel_requested,
                "current_phase": t.current_phase,
                "current_detail": t.current_detail,
                "last_activity_at": t.last_activity_at.isoformat() if t.last_activity_at else None,
            })
    result.sort(key=lambda x: x["created_at"], reverse=True)
    return result


@router.post("/v1/admin/restart", response_model=RestartOut)
async def admin_restart(
    request: Request,
    inp: RestartIn,
    st: SupervisorState = Depends(get_state),
    pm: ProcessManager | None = Depends(get_process_manager),
) -> RestartOut:
    st.eventlog.append(
        session_id="__system__",
        component="supervisor",
        type_="restart_requested",
        payload={
            "target": inp.target,
            "reason": inp.reason,
            "approval_id": inp.approval_id,
            "ts": _now().isoformat(),
        },
    )

    # 2026.4.28: restart engine 暂时禁用，统一走 restart all
    # 原因：engine 子进程终止时会向 supervisor 泄露信号（SIGINT/SIGTERM），
    # 导致 uvicorn 触发优雅退出，supervisor 跟着一起死。
    # 根因是 uvicorn.run() 会覆盖手动设置的信号 handler，
    # 目前未找到稳定的隔离方案，暂时所有重启统一走 restart all。
    if inp.target == "engine_DISABLED":
        # 重新加载 .env，确保修改后的环境变量在 supervisor 进程中生效
        try:
            from dotenv import load_dotenv
            load_dotenv(override=True)
        except Exception:
            pass
        # 先注入 outbound 让 handle_agent 正常闭合（log embed 有终态）
        if inp.session_id:
            # 找到当前 session 活跃任务的 source_inbound_seq，
            # 确保 Bot 端 poller 能匹配到 trigger 并正确关闭 status_msg
            _restart_src_seq = None
            for _rt in st.tasks.values():
                if (_rt.session_id == inp.session_id
                        and _rt.status in (TaskStatus.running, TaskStatus.pending)
                        and _rt.source_inbound_seq):
                    _restart_src_seq = _rt.source_inbound_seq
                    break
            _restart_outbound_payload: dict[str, Any] = {"text": "✅ 已触发 Engine 重启，正在执行..."}
            if _restart_src_seq:
                _restart_outbound_payload["source_inbound_seq"] = _restart_src_seq
            st.eventlog.append(
                session_id=inp.session_id,
                component="supervisor",
                type_="outbound_message",
                payload=_restart_outbound_payload,
            )
        # Deferred engine restart: return HTTP 200 first, then kill+restart.
        # This ensures the tool call in the dying engine receives its response
        # and can shadow_write the tool_result before being terminated.
        _restart_session_id = inp.session_id
        _restart_target = inp.target

        def _deferred_engine_restart() -> None:
            time.sleep(1)  # let HTTP response reach engine first
            pm._restarting_engine = True  # 抑制信号 handler 退出
            try:
                pm.stop_engine()
                time.sleep(1)  # 等待延迟信号消散
                pm.start_engine()
                # Brief health check: verify engine process is alive
                time.sleep(0.5)
                _alive = any(p.popen.poll() is None for p in pm.engines)
                if not _alive:
                    st.eventlog.append(
                        session_id=_restart_session_id or "__system__",
                        component="supervisor",
                        type_="outbound_message",
                        payload={"text": "❌ Engine 重启失败：进程启动后立即退出。"},
                    )
                    return
            except Exception as exc:
                pm._restarting_engine = False
                st.eventlog.append(
                    session_id=_restart_session_id or "__system__",
                    component="supervisor",
                    type_="outbound_message",
                    payload={"text": f"❌ Engine 重启失败：{exc}"},
                )
                return
            # ---- 清理旧 engine 遗留的孤儿 task ----
            _orphan_count = st.cancel_orphaned_tasks()
            if _orphan_count:
                st.eventlog.append(
                    session_id="__system__",
                    component="supervisor",
                    type_="orphan_cleanup",
                    payload={
                        "count": _orphan_count,
                        "trigger": "engine_restart",
                        "ts": _now().isoformat(),
                    },
                )
            st.eventlog.append(
                session_id="__system__",
                component="supervisor",
                type_="restart_completed",
                payload={"target": _restart_target, "ts": _now().isoformat()},
            )
            # Defer restart notification — will be injected in register_engine()
            # after orphan cleanup, so the task won't be reaped.
            if _restart_session_id:
                st._pending_restart_notify = _restart_session_id
            pm._restarting_engine = False  # 清除信号抑制

        threading.Thread(target=_deferred_engine_restart, daemon=True, name="restart-engine").start()
        return RestartOut(scheduled=True, target=_restart_target)

    # 先停 engine，再延迟退出让 HTTP 响应发出去。
    if inp.session_id:
        _pending_path = Path(st.workspace_root) / "data" / "restart_pending.json"
        _all_restart_src_seq = None
        _restart_checkpointed = 0
        with st._lock:
            _si = st.sessions.get(inp.session_id)
            # A user-facing task runs on branch_<inbound_seq>, not on the parent
            # session passed by request_restart. Match through the route session
            # and persist the live branch before Engine shutdown; otherwise the
            # next boot forks from the previous completed turn.
            for _art in st.tasks.values():
                if _art.status not in (TaskStatus.running, TaskStatus.pending):
                    continue
                if st._route_session_id_for_task_locked(_art) != inp.session_id:
                    continue
                _restart_checkpointed += st._checkpoint_branch_task_locked(_art)
                if _all_restart_src_seq is None and _art.source_inbound_seq:
                    _all_restart_src_seq = _art.source_inbound_seq
            atomic_write_json(_pending_path, {
                "session_id": inp.session_id,
                "target": "all",
                "conversation_key": _si.conversation_key if _si else "",
                "channel": _si.channel if _si else "",
                "checkpointed_messages": _restart_checkpointed,
                "ts": _now().isoformat(),
            })
        _all_restart_payload: dict[str, Any] = {"text": "✅ 已触发全量重启，系统即将重启..."}
        if _all_restart_src_seq:
            _all_restart_payload["source_inbound_seq"] = _all_restart_src_seq
        st.eventlog.append(
            session_id=inp.session_id,
            component="supervisor",
            type_="outbound_message",
            payload=_all_restart_payload,
        )

    # [AutoC 2026-06-11] Why: 全量重启会杀掉 supervisor 进程，WS 断开后
    # bot 漏掉 engine_registered 事件导致残留 typing/日志/status_msg。
    # How: 在 WS 还活着时发 engine_restarting 事件让 bot 提前清理。
    # Purpose: 即使 engine_registered 漏掉也不影响清理。
    st.eventlog.append(
        session_id="__system__",
        component="supervisor",
        type_="engine_restarting",
        payload={"target": "all", "ts": _now().isoformat()},
    )

    def _deferred_exit() -> None:
        # [2026-06-07] Why: os._exit(75) skips socket shutdown, atexit
        # handlers, and GC — leaving the port in TIME_WAIT and causing
        # the restart loop. How: stop child processes first, then signal
        # uvicorn to exit gracefully via should_exit. The main thread's
        # run_until_complete returns, main() sees _restart_pending and
        # calls sys.exit(75) which runs atexit (port file cleanup) and
        # closes the server socket properly. Purpose: the restarted
        # process can bind the port immediately.
        time.sleep(1)
        if pm is not None:
            try:
                pm.stop_engine()
            except Exception:
                pass
            for _eng in getattr(pm, 'engines', []):
                try:
                    _eng.popen.wait(timeout=5)
                except Exception:
                    pass
        _server = getattr(request.app.state, '_uvicorn_server', None)
        if _server is not None:
            _server.should_exit = True

    if pm is not None:
        pm._restart_pending = True
    threading.Thread(target=_deferred_exit, daemon=True, name="restart-all").start()
    return RestartOut(scheduled=True, target="all")
