"""/重发：本会话最近一条死信 → force_replay（replay_generation+1）→ 重新投递；不触及其他会话。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from _onebot_runtime import load_runtime as _load_runtime

from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.state import SessionState
from clonoth_sdk.types import Event


class _NonRetryable(RuntimeError):
    retryable = False


class _FakeBot:
    """send_to_channel 替身：第一次不可重试失败（进死信），之后成功。"""

    def __init__(self) -> None:
        self.fail = True
        self.sent: list[tuple[str, str, Any]] = []

    async def send_to_channel(self, conversation_key: str, text: str, attachments: list[Any], **kwargs: Any) -> None:
        if self.fail:
            raise _NonRetryable("napcat ambiguous")
        self.sent.append((conversation_key, text, kwargs["delivery_context"]))

    async def on_delivery_dead_letter(self, *args: Any, **kwargs: Any) -> None:
        return None


def _event(seq: int, conversation_key: str) -> Event:
    return Event(
        seq=seq, event_id=f"evt-{seq}", ts="", run_id="r", session_id=f"s-{conversation_key}",
        component="supervisor", type="outbound_message",
        payload={"task_id": f"t{seq}", "text": f"answer {seq}", "conversation_key": conversation_key},
    )


def test_resend_replays_latest_dead_letter_of_this_conversation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runtime = _load_runtime(monkeypatch, tmp_path)
    bot = _FakeBot()
    router = EventRouter(
        object(), SessionState(), bot,
        BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="n", conversation_key_prefix="qq",
                  outbound_store_path=tmp_path / "outbound.sqlite3"),
    )
    monkeypatch.setattr(runtime.state, "_event_router", router)
    for seq, key in ((10, "qq_group:1"), (11, "qq_group:1"), (12, "qq_group:2")):
        asyncio.run(router._dispatch(_event(seq, key)))
    assert [r.seq for r in router._outbound_store.dead_letters()] == [10, 11, 12]

    resend = runtime.commands._maybe_handle_resend_command
    assert asyncio.run(resend(user_text="你好", conversation_key="qq_group:1")) is None
    assert asyncio.run(resend(user_text="/重发", conversation_key="qq_group:1")) == "🔁 正在重新投递上一条回复。"

    bot.fail = False
    for record in router._outbound_store.due():
        asyncio.run(router._deliver_outbound_record(record))
    assert len(bot.sent) == 1
    key, text, context = bot.sent[0]
    assert (key, text) == ("qq_group:1", "answer 11")
    assert context.replay_generation == 1 and context.force_replay is True
    assert [r.seq for r in router._outbound_store.dead_letters()] == [10, 12]

    # 没有死信时重发本会话最近一条已发送的最终回复。
    assert asyncio.run(resend(user_text="重发", conversation_key="qq_group:3")) == "本会话没有可以重发的回复。"
    router._outbound_store._db.execute("DELETE FROM outbound WHERE status='dead_letter'")
    asyncio.run(resend(user_text="/resend", conversation_key="qq_group:1"))
    replay = router._outbound_store.due()
    assert [(r.seq, r.replay_generation) for r in replay] == [(11, 2)]
