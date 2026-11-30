"""Bot not connected yet (adapter restart) is transient: the outbox retries instead of dead-lettering."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from _onebot_runtime import load_runtime
from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.state import SessionState, TriggerInfo
from clonoth_sdk.types import Event

KEY = "qq_private:anon"


class _Client:
    def __init__(self) -> None:
        self.receipts: list[tuple[int, str]] = []

    async def post_event(self, session_id: str, event_type: str, payload: dict[str, Any], *, timeout: float | None = None) -> None:
        self.receipts.append((payload["event_seq"], payload["outcome"]))


def _event(seq: int) -> Event:
    return Event(
        seq=seq, event_id=f"evt-{seq}", ts="", run_id="r", session_id="s1", component="shell",
        type="outbound_message",
        payload={"task_id": f"t{seq}", "text": "回复", "conversation_key": KEY, "source_inbound_seq": seq - 1},
    )


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runtime = load_runtime(monkeypatch, tmp_path)
    sent: list[str] = []

    async def fake_send(bot, target, text, *args: Any, **kwargs: Any) -> None:
        sent.append(text)

    monkeypatch.setattr(runtime.send, "_send_text_and_attachments", fake_send)
    monkeypatch.setattr(runtime.state, "_last_bot", None)
    monkeypatch.setattr(runtime.state.ANON, "target_from_conversation_key", lambda key: {"type": "private", "user_id": 5})
    monkeypatch.setattr(runtime.state.ANON, "real_conversation_key", lambda key: "qq_private:5")
    runtime.sent = sent
    return runtime


def test_send_to_channel_before_bot_connects_retries_then_sends(runtime, tmp_path: Path) -> None:
    client = _Client()
    router = EventRouter(
        client, SessionState(), runtime.callbacks.TangQiuCallbacks(),
        BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="n", conversation_key_prefix="qq_group",
                  extra_conversation_key_prefixes=["qq_private"], outbound_store_path=tmp_path / "outbound.sqlite3",
                  outbound_retry_initial=0.05),
    )

    async def scenario() -> None:
        await router._dispatch(_event(10))  # 适配器刚重启，Bot 还没连上
        await router._flush_receipts()
        assert client.receipts == [(10, "retry")] and runtime.sent == []

        runtime.state._last_bot = object()  # Bot 连上，退避到期后重试
        await asyncio.sleep(0.1)
        for record in router._outbound_store.due(time.time()):
            await router._deliver_outbound_record(record)
        await router._flush_receipts()

    asyncio.run(scenario())
    assert client.receipts == [(10, "retry"), (10, "sent")]
    assert runtime.sent == ["回复"]


def test_trigger_paths_raise_the_same_retryable_error(runtime) -> None:
    cb = runtime.callbacks.TangQiuCallbacks()
    trigger = TriggerInfo(
        inbound_seq=9, conversation_key=KEY, session_id="s", is_dm=True,
        platform_data={"type": "private", "user_id": 5, "event": SimpleNamespace(message_id=1)},
    )
    for call in (cb.send_reply(trigger, "回复", []), cb.send_intermediate_reply(trigger, "回复")):
        with pytest.raises(runtime.send.OneBotNotConnectedError) as raised:
            asyncio.run(call)
        assert raised.value.retryable is True
