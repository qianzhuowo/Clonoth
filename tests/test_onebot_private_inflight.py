"""Private chat: a message that arrives before the previous one was answered joins that task."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from _onebot_runtime import load_runtime
from clonoth_qq_behavior import Debounce, QQBehavior
from clonoth_sdk import InboundResult, RunningTask, SessionState

CFG = QQBehavior(debounce=Debounce(private_seconds=3.0))


class _Client:
    def __init__(self) -> None:
        self.submitted: list[str] = []
        self.preempted: list[tuple[str, str]] = []
        self.running: list[RunningTask] = []

    async def submit_inbound(self, **kw):
        self.submitted.append(kw["text"])
        seq = len(self.submitted) * 10
        self.running = [RunningTask(task_id=f"t{seq}", node_id=kw["entry_node_id"], status="running",
                                    created_at="", caller_task_id="", is_user_entry=True, source_inbound_seq=seq)]
        return InboundResult(session_id="s1", inbound_seq=seq)

    async def get_running_tasks(self, session_id: str):
        return list(self.running)

    async def preempt_task(self, task_id: str, *, message: str, attachments=None) -> bool:
        if not any(t.task_id == task_id for t in self.running):
            return False
        self.preempted.append((task_id, message))
        return True


def _item(runtime, text: str, message_id: int, entry: str = ""):
    event = SimpleNamespace(user_id=5, message_id=message_id, sender=SimpleNamespace(nickname="u", card=""))
    return runtime.state.InboundItem(
        bot=object(), event=event, channel="qq_private", real_conversation_key="qq_private:5",
        stable_conversation_key="k", text=text, attachments=[], is_dm=True,
        platform_updates={"type": "private", "user_id": 5, "event": event}, user_text=text,
        behavior=CFG, entry_node_id=entry, block=text,
    )


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runtime = load_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(runtime.state, "_client", _Client())
    monkeypatch.setattr(runtime.state, "_session_state", SessionState())
    return runtime


def test_message_before_reply_joins_running_task_then_reply_starts_new_round(runtime) -> None:
    client, sessions, routing = runtime.state._client, runtime.state._session_state, runtime.routing
    assert routing.private_wait_seconds("k", CFG) == 3.0
    assert asyncio.run(routing.submit_inbound_item(_item(runtime, "今天抽卡快到大保底了", 1)))

    # 4 秒后第二条：上一条还没回复，不再等防抖窗口，直接并入正在运行的任务。
    assert routing.private_wait_seconds("k", CFG) == 0.0
    assert asyncio.run(routing.submit_inbound_item(_item(runtime, "zmd太坏了", 2)))
    assert client.submitted == ["今天抽卡快到大保底了"]
    assert client.preempted == [("t10", "zmd太坏了")]
    # 唯一的那次回复引用最新一条消息。
    assert sessions.get_trigger(10).platform_data["event"].message_id == 2

    # 最终回复发完（trigger 被消费）且任务结束后再来的消息是新一轮。
    sessions.consume_trigger(10)
    client.running = []
    assert routing.private_wait_seconds("k", CFG) == 3.0
    assert asyncio.run(routing.submit_inbound_item(_item(runtime, "再抽一次", 3)))
    assert client.submitted == ["今天抽卡快到大保底了", "再抽一次"]
    assert len(client.preempted) == 1


def test_reply_already_sent_while_task_still_running_is_not_joined(runtime) -> None:
    client, sessions, routing = runtime.state._client, runtime.state._session_state, runtime.routing
    asyncio.run(routing.submit_inbound_item(_item(runtime, "第一条", 1)))
    sessions.consume_trigger(10)  # 回复已发出，任务还没收尾
    asyncio.run(routing.submit_inbound_item(_item(runtime, "第二条", 2)))
    assert client.preempted == [] and client.submitted == ["第一条", "第二条"]


def test_direct_draw_is_never_merged_into_chat(runtime) -> None:
    client, routing = runtime.state._client, runtime.routing
    asyncio.run(routing.submit_inbound_item(_item(runtime, "聊天", 1)))
    asyncio.run(routing.submit_inbound_item(_item(runtime, "画一只猫", 2, entry=runtime.state.DRAW_NODE_ID)))
    assert client.preempted == [] and client.submitted == ["聊天", "画一只猫"]
