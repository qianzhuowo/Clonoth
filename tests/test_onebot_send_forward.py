"""send.send_forward is the single merged-forward exit: images and commands both go through it, idempotent."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from _onebot_runtime import load_runtime
from clonoth_sdk.types import DeliveryContext


class _Bot:
    self_id = "42"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_api(self, name: str, **kwargs: Any) -> Any:
        self.calls.append((name, kwargs))
        return {"message_id": 7}


def test_send_forward_sends_once_per_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    bot = _Bot()
    target = {"type": "private", "user_id": 5}
    nodes = [runtime.send.forward_node(bot, "", [{"type": "text", "data": {"text": "a"}}])]
    ctx = DeliveryContext(event_id="e", idempotency_key="id:e")
    first = asyncio.run(runtime.send.send_forward(bot, target, nodes, send_context=ctx, identity="x"))
    again = asyncio.run(runtime.send.send_forward(bot, target, nodes, send_context=ctx, identity="x"))
    assert first == "7" and again.startswith("idempotent:")
    assert [name for name, _ in bot.calls] == ["send_private_forward_msg"]
    assert bot.calls[0][1]["messages"][0]["data"]["user_id"] == "42"


def test_images_and_commands_route_through_send_forward(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    seen: list[str] = []

    async def fake_forward(bot, target, nodes, *, send_context, identity):
        seen.append(identity.split(":", 1)[0])
        return "1"

    monkeypatch.setattr(runtime.send, "send_forward", fake_forward)
    images = []
    for name in ("a.png", "b.png"):
        (tmp_path / name).write_bytes(name.encode())
        images.append({"path": str(tmp_path / name)})
    assert asyncio.run(runtime.send._try_send_images_as_forward(
        _Bot(), {"type": "group", "group_id": 1}, images, nickname="",
    ))
    target = runtime.state.ProactiveTarget(target_type="group", target_id=1, label="g")
    asyncio.run(runtime.commands._send_forward_nodes(_Bot(), target, [{"type": "node", "data": {}}]))
    assert seen == ["forward", "forward-nodes"]


def _long_cfg():
    import clonoth_qq_behavior as qqb
    return qqb.parse({"forward": {"segment_threshold": 2}}, strict=True)


def test_long_reply_goes_out_as_one_forward(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    bot = _Bot()
    sent: list = []

    async def fake_send(*args, **kwargs):
        sent.append(args)
        return "1"

    monkeypatch.setattr(runtime.send, "_send_qq_message", fake_send)
    ok = asyncio.run(runtime.send._send_split_text(
        bot, {"type": "group", "group_id": 9}, "a[SPLIT]b[SPLIT]c",
        send_context=DeliveryContext(event_id="e", idempotency_key="id:e"), cfg=_long_cfg(),
    ))
    assert ok and sent == []
    [(name, kwargs)] = bot.calls
    assert name == "send_group_forward_msg" and len(kwargs["messages"]) == 3


@pytest.mark.parametrize(("error", "falls_back"), [
    ("permanent", True), ("ambiguous", False), ("retryable", False),
])
def test_forward_failure_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: str, falls_back: bool) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    contract = runtime.send_contract
    errors = {
        "permanent": contract.OneBotSendError("unsupported", retryable=False),
        "ambiguous": contract.OneBotAmbiguousAckError("timeout"),
        "retryable": contract.OneBotSendError("reset", retryable=True),
    }

    async def failing_forward(*args, **kwargs):
        raise errors[error]

    identities: list[str] = []

    async def fake_send(bot, target, message, *, content_identity="", **kwargs):
        identities.append(content_identity)
        return "1"

    monkeypatch.setattr(runtime.send, "send_forward", failing_forward)
    monkeypatch.setattr(runtime.send, "_send_qq_message", fake_send)
    monkeypatch.setattr(runtime.send._Pacer, "wait_turn", lambda self: asyncio.sleep(0))
    run = runtime.send._send_split_text(
        _Bot(), {"type": "private", "user_id": 5}, "a[SPLIT]b[SPLIT]c", cfg=_long_cfg(),
    )
    if falls_back:
        assert asyncio.run(run)
        assert len(identities) == 3 and all(i.startswith("fallback:") for i in identities)
    else:
        with pytest.raises(type(errors[error])):
            asyncio.run(run)
        assert identities == []
