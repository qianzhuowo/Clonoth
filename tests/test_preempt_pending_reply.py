"""An entry task's undelivered reply yields to user input that arrived while it was generated."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from engine.builtin import plaintext, preempt


class _Rctx:
    def __init__(self, pending: dict[str, Any]) -> None:
        self.pending = pending
        self.events: list[tuple[str, dict]] = []
        self.task_id = "t1"
        self.current_llm_request_id = "r1"
        self.child_session_id = ""
        self.task_context: dict[str, Any] = {}

    async def check_preempted(self) -> dict:
        return dict(self.pending)

    async def emit_event(self, name: str, payload: dict) -> None:
        self.events.append((name, payload))


class _Formatter:
    def format_tool_result(self, call, text):
        return {"role": "tool", "content": text}


def _ls(pending: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        rctx=_Rctx(pending),
        node=SimpleNamespace(id="qq.orchestrator", output_mode="hybrid", tool_mode="native"),
        plugin_data={},
        preempt_inject_info=None,
        preempt_after_step=False,
        messages=[],
        formatter=_Formatter(),
        _cache_warm_fork=True,
    )


WAITING = {"preempted": True, "message": "zmd太坏了", "attachments": []}


def _plaintext(ls, monkeypatch):
    finished: list[str] = []
    monkeypatch.setattr(plaintext, "_build_implicit_finish", lambda ctx, ls, resp, text: finished.append(text) or "FINISH")
    ctx = SimpleNamespace(extra={"loop_state": ls}, response=SimpleNamespace(text="关于抽卡……"), step=0)
    result = asyncio.run(plaintext.PlaintextRetryHandler().handle(ctx))
    return result, finished


def test_waiting_message_discards_draft_and_is_injected_next(monkeypatch: pytest.MonkeyPatch) -> None:
    ls = _ls(WAITING)
    result, finished = _plaintext(ls, monkeypatch)
    assert finished == [] and result.modified and result.action is None
    assert ls.rctx.events == [("llm_request_aborted", {
        "node_id": "qq.orchestrator", "task_id": "t1", "llm_request_id": "r1", "reason": "preempt",
    })]
    # The next before_step reads exactly this message and answers both messages at once.
    assert ls.preempt_inject_info["message"] == "zmd太坏了"
    assert ls.messages == []


@pytest.mark.parametrize("pending", [
    {"preempted": False, "message": "", "attachments": []},
    {"preempted": True, "message": "", "attachments": []},  # soft preempt keeps the finished reply
])
def test_reply_is_delivered_without_waiting_input(monkeypatch: pytest.MonkeyPatch, pending: dict) -> None:
    ls = _ls(pending)
    result, finished = _plaintext(ls, monkeypatch)
    assert finished == ["关于抽卡……"] and result.action == "FINISH"
    assert ls.rctx.events == []


def test_finish_tool_reply_is_intercepted_when_input_waits() -> None:
    call = SimpleNamespace(id="c1", name="finish", arguments={"text": "关于抽卡……"})
    ls = _ls(WAITING)
    ctx = SimpleNamespace(extra={"loop_state": ls, "terminal_call": call}, tool_call=call, step=2)
    result = asyncio.run(preempt.PreemptChecker().handle_terminal(ctx))
    assert result.channels == {"intercepted": True}
    assert ls.messages[-1]["content"].startswith("\u26a0\ufe0f Not delivered")
    assert [name for name, _ in ls.rctx.events] == ["llm_request_aborted", "preempt_finish_intercepted"]

    idle = _ls({"preempted": False, "message": "", "attachments": []})
    ctx = SimpleNamespace(extra={"loop_state": idle, "terminal_call": call}, tool_call=call, step=2)
    assert asyncio.run(preempt.PreemptChecker().handle_terminal(ctx)) is None
