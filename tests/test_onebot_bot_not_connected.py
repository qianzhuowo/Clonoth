"""Bot offline (adapter restart / NapCat disconnect) is transient: retry without sending, send once after reconnect."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from _onebot_runtime import connect_bot, disconnect_bot, load_runtime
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
    sent: list[tuple[Any, str]] = []

    async def fake_send(bot, target, text, *args: Any, **kwargs: Any) -> None:
        sent.append((bot, text))

    monkeypatch.setattr(runtime.send, "_send_text_and_attachments", fake_send)
    monkeypatch.setattr(runtime.state.ANON, "target_from_conversation_key", lambda key: {"type": "private", "user_id": 5})
    monkeypatch.setattr(runtime.state.ANON, "real_conversation_key", lambda key: "qq_private:5")
    runtime.sent = sent
    return runtime


def _router(runtime, tmp_path: Path, client: _Client) -> EventRouter:
    return EventRouter(
        client, SessionState(), runtime.callbacks.TangQiuCallbacks(),
        BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="n", conversation_key_prefix="qq_group",
                  extra_conversation_key_prefixes=["qq_private"], outbound_store_path=tmp_path / "outbound.sqlite3",
                  outbound_retry_initial=0.05),
    )


async def _retry_due(router: EventRouter) -> None:
    await asyncio.sleep(0.1)  # 退避到期
    for record in router._outbound_store.due(time.time()):
        await router._deliver_outbound_record(record)
    await router._flush_receipts()


def test_send_before_bot_connects_retries_then_sends(runtime, tmp_path: Path) -> None:
    client = _Client()
    router = _router(runtime, tmp_path, client)

    async def scenario() -> None:
        await router._dispatch(_event(10))  # 适配器刚重启，Bot 还没连上
        await router._flush_receipts()
        assert client.receipts == [(10, "retry")] and runtime.sent == []
        connect_bot()
        await _retry_due(router)

    asyncio.run(scenario())
    assert client.receipts == [(10, "retry"), (10, "sent")]
    assert [text for _bot, text in runtime.sent] == ["回复"]


def test_stale_bot_after_disconnect_is_never_used_and_reconnect_sends_with_new_bot(runtime, tmp_path: Path) -> None:
    client = _Client()
    router = _router(runtime, tmp_path, client)
    old = connect_bot()
    runtime.state._conversation_bots[KEY] = old  # 断线前记下的 Bot

    async def scenario() -> None:
        disconnect_bot()  # NapCat 断线：旧对象还在会话表里
        await router._dispatch(_event(10))
        await router._flush_receipts()
        assert client.receipts == [(10, "retry")] and runtime.sent == []
        new = connect_bot()  # 重连是新对象，同一个账号
        await _retry_due(router)
        assert runtime.sent == [(new, "回复")]

    asyncio.run(scenario())
    assert client.receipts == [(10, "retry"), (10, "sent")]


def test_trigger_paths_raise_the_same_retryable_error(runtime) -> None:
    cb = runtime.callbacks.TangQiuCallbacks()
    stale = connect_bot()
    disconnect_bot()
    trigger = TriggerInfo(
        inbound_seq=9, conversation_key=KEY, session_id="s", is_dm=True,
        platform_data={"bot": stale, "type": "private", "user_id": 5, "event": SimpleNamespace(message_id=1)},
    )
    for call in (cb.send_reply(trigger, "回复", []), cb.send_intermediate_reply(trigger, "回复")):
        with pytest.raises(runtime.send.OneBotNotConnectedError) as raised:
            asyncio.run(call)
        assert raised.value.retryable is True
    assert runtime.sent == []


class ApiNotAvailable(Exception):
    """Same name as nonebot.adapters.onebot.v11.exception.ApiNotAvailable (connection gone)."""


class WebSocketClosed(Exception):
    """Same name as nonebot.exception.WebSocketClosed (socket closed while sending the frame)."""


@pytest.mark.parametrize("error", [ApiNotAvailable(), WebSocketClosed("1006")])
def test_connection_loss_during_send_releases_claim_and_retry_sends_once(runtime, error: Exception) -> None:
    calls: list[str] = []

    class _Bot:
        self_id = "10001"

        async def send_private_msg(self, *, user_id: int, message: Any) -> dict[str, int]:
            calls.append(str(message))
            if len(calls) == 1:
                raise error
            return {"message_id": 42}

    bot, target = _Bot(), {"type": "private", "user_id": 5}

    async def scenario() -> None:
        with pytest.raises(runtime.send_contract.OneBotNotConnectedError) as raised:
            await runtime.send._send_qq_message(bot, target, "hi", idempotency_key="k1")
        assert raised.value.retryable is True and raised.value.ambiguous_ack is False
        assert await runtime.send._send_qq_message(bot, target, "hi", idempotency_key="k1") == "42"
        assert (await runtime.send._send_qq_message(bot, target, "hi", idempotency_key="k1")).startswith("idempotent:")

    asyncio.run(scenario())
    assert len(calls) == 2
