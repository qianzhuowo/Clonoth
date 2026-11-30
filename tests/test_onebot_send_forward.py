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
