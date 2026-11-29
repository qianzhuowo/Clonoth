"""engine.channel_probe + POST /v1/config/channels/{id}/test: one real provider call, offline.

The provider is the real registered class (OpenAI format here); only the HTTP layer
is an httpx.MockTransport. Covers success, 401/400 classification, timeout, the
streaming switch, key masking and that a test neither waits on nor writes cooldown.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from engine import channel_probe
from engine.channel_cooldown import DB_NAME, ChannelCooldowns
from supervisor.config_store import ConfigStore
from supervisor.routes.channels import check_channel
from supervisor.types import ChannelTestIn

SECRET = "sk-probe-secret-9876"

_CFG = f"""\
version: 1
channels:
  - {{id: main, name: 主模型, type: openai, base_url: https://relay.test/v1, api_key: {SECRET}, model: m1}}
  - {{id: nokey, name: 无密钥, type: openai, base_url: https://relay.test/v1, api_key: "", model: m1}}
"""


def _completion(text: str) -> dict:
    return {"id": "c1", "object": "chat.completion", "model": "m1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


def _reply(request: httpx.Request, text: str) -> httpx.Response:
    """A completion in whichever mode the request asked for (route tests use the default runtime.yaml)."""
    if not json.loads(request.content).get("stream"):
        return httpx.Response(200, json=_completion(text))
    chunk = {"id": "c1", "object": "chat.completion.chunk", "model": "m1",
             "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}
    return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
                          headers={"content-type": "text/event-stream"})


def _channel(**kw):
    import clonoth_channels as chn
    base = dict(id="main", name="主模型", type="openai", base_url="https://relay.test/v1",
                api_key=SECRET, model="m1")
    return chn.Channel(**{**base, **kw})


def _probe(handler, *, runtime_cfg=None, timeout_sec=5.0, **ch):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await channel_probe.probe_channel(_channel(**ch), runtime_cfg=runtime_cfg or {},
                                                     http=http, timeout_sec=timeout_sec)
    return asyncio.run(go())


def test_success_uses_real_provider_request_and_hides_key():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_completion("pong"))

    out = _probe(handler)
    assert out["ok"] is True and out["reply"] == "pong" and out["stream"] is False
    assert out["channel"] == "main" and out["model"] == "m1" and isinstance(out["elapsed_ms"], int)
    assert "failure_kind" not in out
    assert SECRET not in json.dumps(out, ensure_ascii=False)
    (req,) = seen
    assert str(req.url) == "https://relay.test/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {SECRET}"
    body = json.loads(req.content)
    assert body["model"] == "m1" and not body.get("stream") and "ping" in body["messages"][-1]["content"]


@pytest.mark.parametrize("status,kind", [(401, "auth"), (400, "invalid_request")])
def test_http_failures_are_classified_and_key_masked(status, kind):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": f"bad request for key {SECRET}"}})

    out = _probe(handler)
    assert out["ok"] is False and out["failure_kind"] == kind and out["status_code"] == status
    assert out["error"] and SECRET not in json.dumps(out, ensure_ascii=False)


def test_timeout():
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=_completion("late"))

    out = _probe(handler, timeout_sec=0.05)
    assert out["ok"] is False and out["failure_kind"] == "timeout"


def test_follows_engine_streaming_switch():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _reply(request, "pong")

    out = _probe(handler, runtime_cfg={"engine": {"streaming": True}})
    assert seen[0]["stream"] is True
    assert out["ok"] is True and out["stream"] is True and out["reply"] == "pong"


# ---- route: saved channel only, no cooldown read or write ----

def _route_setup(tmp_path, monkeypatch, handler):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.yaml").write_text(_CFG, encoding="utf-8")
    cs = ConfigStore(path=tmp_path / "data" / "config.yaml")
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(channel_probe.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(recording), **kw))
    return cs, seen


def test_route_ignores_and_keeps_existing_cooldown(tmp_path, monkeypatch):
    cs, seen = _route_setup(tmp_path, monkeypatch, lambda r: _reply(r, "pong"))
    store = ChannelCooldowns(tmp_path / "data" / DB_NAME)
    store.record("main/m1", "daily_quota")
    out = asyncio.run(check_channel("main", None, cs=cs))
    assert len(seen) == 1 and out["ok"] is True  # not skipped while cooling down
    assert store.remaining("main/m1") > 800       # a success does not clear it either


def test_route_failure_writes_no_cooldown_and_model_override(tmp_path, monkeypatch):
    cs, seen = _route_setup(tmp_path, monkeypatch,
                            lambda r: httpx.Response(402, json={"error": {"message": "insufficient balance"}}))
    out = asyncio.run(check_channel("main", ChannelTestIn(model="m2"), cs=cs))
    assert out["ok"] is False and out["failure_kind"] == "billing" and out["model"] == "m2"
    assert json.loads(seen[0].content)["model"] == "m2"
    assert not (tmp_path / "data" / DB_NAME).exists()


def test_route_rejects_unknown_or_keyless_channel(tmp_path, monkeypatch):
    cs, seen = _route_setup(tmp_path, monkeypatch, lambda r: _reply(r, "x"))
    for cid in ("missing", "nokey"):
        with pytest.raises(HTTPException) as err:
            asyncio.run(check_channel(cid, None, cs=cs))
        assert err.value.status_code == 400
    assert seen == []
