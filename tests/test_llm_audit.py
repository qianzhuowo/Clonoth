"""engine.llm_audit: redaction, size limits, modes, write failures, fallback links, cleanup.

Requests go through a real OpenAIProvider on an httpx.MockTransport client that
carries the audit request hook, exactly as engine.runner sets it up. No network.
"""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from engine import data_cleanup, llm_audit
from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.llm_audit import AuditConfig, LlmAudit, capture_request, fit_record, redact, redact_url
from providers.openai import OpenAIProvider

TOOLS = [{"type": "function", "function": {"name": "lookup", "description": "d", "parameters": {"type": "object", "properties": {}}}}]


class FakeRunContext:
    def __init__(self, root):
        self.workspace_root = root
        self.workspace = None
        self.task_id = "t1"
        self.session_id = "s1"
        self.events: list = []
        self.current_llm_request_id = ""
        self.total_usage: dict = {}
        self._ids = itertools.count(1)

    def begin_llm_request(self):
        self.current_llm_request_id = f"{self.task_id}:llm:{next(self._ids)}"
        return self.current_llm_request_id

    async def emit_event(self, event_type, payload):
        self.events.append((event_type, payload))

    async def check_cancelled(self):
        return False

    async def check_preempted(self):
        return {}


def ok_body(text="hello"):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


class Upstream:
    def __init__(self, *responses, delay=0.0):
        self.responses = list(responses)
        self.delay = delay

    async def handler(self, request):
        await asyncio.sleep(self.delay)
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body)


def provider(http, model="m", scope=""):
    p = OpenAIProvider(http=http, api_key="sk-SECRET-123", base_url=f"http://{model}.invalid/v1", model=model)
    p.cooldown_scope = scope
    p.channel_id = scope.split("|")[0] if scope else ""
    return p


def make_state(tmp_path, prov, mode="errors", **cfg):
    audit = None if mode == "off" else LlmAudit(tmp_path, AuditConfig(mode=mode, **cfg))
    return _LoopState(
        rctx=FakeRunContext(tmp_path), node=SimpleNamespace(id="node", strip_images=False), provider=prov,
        registry=None, run_id="run", context_ref="", runtime_cfg={}, streaming=False,
        messages=[{"role": "user", "content": "hi"}], system_prompt=[], is_block_mode=False,
        openai_tools=TOOLS, history=[], collected_attachments=[], tool_produced_attachments=[],
        retry_max=0, use_stream=False, audit=audit,
    )


def records(tmp_path) -> list[dict]:
    root = tmp_path / "data" / "llm_audits"
    files = sorted(root.rglob("*.json")) if root.exists() else []
    return [json.loads(p.read_text(encoding="utf-8")) for p in files]


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(llm_call, "_POLL_SEC", 0.01)
    monkeypatch.setattr(llm_audit, "_broken_until", 0.0)


def run(coro_fn):
    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(coro_fn.upstream.handler),
                                     event_hooks={"request": [capture_request]}) as http:
            return await coro_fn(http)
    return asyncio.run(main())


def call_once(tmp_path, upstream, mode="errors", task_id="t1", **cfg):
    async def fn(http):
        ls = make_state(tmp_path, provider(http), mode, **cfg)
        ls.rctx.task_id = task_id
        return await llm_call._call_llm_with_retry(ls, 3)
    fn.upstream = upstream
    return run(fn)


# ---------------------------------------------------------------------------
# Redaction and size
# ---------------------------------------------------------------------------

def test_redact_secrets_images_and_long_fields():
    blob = base64.b64encode(os.urandom(900)).decode()
    payload = {
        "api_key": "sk-1", "nested": {"Authorization": "Bearer x", "x-api-key": "k"},
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{blob}"}},
            {"inlineData": {"mimeType": "image/jpeg", "data": blob}},
            {"type": "text", "text": "y" * 50000},
        ]}],
        "max_tokens": 100,
    }
    out = redact(payload, 1000)
    text = json.dumps(out)
    assert "sk-1" not in text and "Bearer" not in text and blob[:40] not in text
    assert out["api_key"] == out["nested"]["Authorization"] == out["nested"]["x-api-key"] == "[REDACTED]"
    parts = out["messages"][0]["content"]
    assert parts[0]["image_url"]["url"]["omitted"] == "image/png"
    assert parts[1]["inlineData"]["data"]["omitted"] == "image/jpeg"
    assert parts[1]["inlineData"]["data"]["bytes"] == len(blob) and len(parts[1]["inlineData"]["data"]["sha256"]) == 16
    clipped = parts[2]["text"]
    assert len(clipped) < 1200 and "truncated 50000 chars, sha256=" in clipped
    assert out["max_tokens"] == 100


def test_redact_url_drops_key_params_and_userinfo():
    url = redact_url("https://user:pw@gen.invalid/v1/models/x:streamGenerateContent?alt=sse&key=AIzaSECRET")
    assert "AIzaSECRET" not in url and "pw" not in url
    assert url.startswith("https://gen.invalid/v1/models/x:streamGenerateContent?alt=sse&key=")


def test_fit_record_folds_oldest_messages_under_limit():
    msgs = [{"role": "user" if i % 2 else "assistant", "content": "z" * 10_000} for i in range(100)]
    record = {"request": {"payload": {"messages": msgs}}, "response": {}}
    fit_record(record, 64 * 1024)
    assert len(json.dumps(record).encode()) <= 64 * 1024
    out = record["request"]["payload"]["messages"]
    assert out[0]["folded"] is True and out[-1]["content"] == "z" * 10_000


# ---------------------------------------------------------------------------
# Modes and the llm_call record point
# ---------------------------------------------------------------------------

def test_errors_mode_records_failed_attempt_with_real_request(tmp_path):
    resp = call_once(tmp_path, Upstream((400, {"error": {"message": "bad tool schema"}})))
    assert not resp.ok
    [rec] = records(tmp_path)
    raw = json.dumps(rec)
    assert "sk-SECRET-123" not in raw and "Bearer" not in raw
    assert rec["request_id"] == "t1:llm:1" and rec["attempt"] == 1 and rec["step"] == 3
    assert rec["task_id"] == "t1" and rec["session_id"] == "s1" and rec["node_id"] == "node"
    assert rec["outcome"]["ok"] is False and rec["outcome"]["failure_kind"] == "invalid_request"
    assert rec["outcome"]["status_code"] == 400 and "bad tool schema" in rec["outcome"]["error"]
    assert rec["http"]["url"] == "http://m.invalid/v1/chat/completions"
    # The body as sent, including the tools, not a reconstruction.
    assert rec["request"]["payload"]["tools"][0]["function"]["name"] == "lookup"
    assert rec["request"]["payload"]["messages"][-1] == {"role": "user", "content": "hi"}


def test_errors_mode_skips_success_and_all_mode_records_it(tmp_path):
    assert call_once(tmp_path / "a", Upstream((200, ok_body()))).ok
    assert records(tmp_path / "a") == []
    assert call_once(tmp_path / "b", Upstream((200, ok_body("hello there"))), mode="all").ok
    [rec] = records(tmp_path / "b")
    assert rec["outcome"]["ok"] is True and rec["outcome"]["failure_kind"] == ""
    assert rec["response"]["text_head"] == "hello there" and rec["response"]["usage"]["total_tokens"] == 4


def test_off_mode_writes_nothing(tmp_path):
    assert not call_once(tmp_path, Upstream((500, {"error": "x"})), mode="off").ok
    assert not (tmp_path / "data" / "llm_audits").exists()


def test_write_failure_does_not_affect_the_call(tmp_path, caplog):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "llm_audits").write_text("not a directory")
    resp = call_once(tmp_path, Upstream((500, {"error": {"message": "boom"}})))
    assert not resp.ok and "boom" in resp.error
    assert "llm audit write failed" in caplog.text


def test_daily_file_limit(tmp_path):
    for i in range(3):
        call_once(tmp_path, Upstream((500, {"error": "x"})), task_id=f"t{i}", max_files_per_day=2)
    assert len(records(tmp_path)) == 2


def test_fallback_chain_records_each_attempt_with_scope_and_link(tmp_path):
    async def fn(http):
        ls = make_state(tmp_path, provider(http, "primary", "ch-a|primary"))
        first = await llm_call._call_llm_with_retry(ls, 0)
        second = await llm_call.call_provider_once(ls, 0, provider(http, "backup", "ch-b|backup"))
        return first, second
    fn.upstream = Upstream((429, {"error": {"message": "slow down"}}), (503, {"error": "down"}))
    first, second = run(fn)
    assert not first.ok and not second.ok
    a, b = records(tmp_path)
    assert (a["channel_scope"], a["channel_id"], a["model"]) == ("ch-a|primary", "ch-a", "primary")
    assert (b["channel_scope"], b["channel_id"], b["model"]) == ("ch-b|backup", "ch-b", "backup")
    assert a["from_request_id"] == "" and b["from_request_id"] == a["request_id"]
    assert b["http"]["url"].startswith("http://backup.invalid/")


def test_concurrent_attempts_do_not_mix_requests(tmp_path):
    async def fn(http):
        one = make_state(tmp_path, provider(http, "one"))
        two = make_state(tmp_path, provider(http, "two"))
        two.rctx.task_id = "t2"
        return await asyncio.gather(llm_call._call_llm_with_retry(one, 0), llm_call._call_llm_with_retry(two, 0))
    fn.upstream = Upstream((500, {"error": "x"}), (500, {"error": "y"}), delay=0.05)
    run(fn)
    recs = records(tmp_path)
    assert len(recs) == 2
    for rec in recs:
        assert rec["http"]["url"] == f"http://{rec['model']}.invalid/v1/chat/completions"
        assert rec["request"]["payload"]["model"] == rec["model"]


# ---------------------------------------------------------------------------
# Cleanup (engine.data_cleanup)
# ---------------------------------------------------------------------------

def _file(path: Path, size: int, age_hours: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    t = time.time() - age_hours * 3600
    os.utime(path, (t, t))


def test_purge_llm_audits_by_age_then_total_size(tmp_path):
    root = tmp_path / "llm_audits"
    _file(root / "20261120" / "old.json", 100, 100)
    _file(root / "20261127" / "a.json", 4000, 10)
    _file(root / "20261127" / "b.json", 4000, 5)
    _file(root / "20261128" / "c.json", 4000, 1)
    data_cleanup.purge_llm_audits(root, max_age_hours=72, max_total_mb=9000 / 1024 / 1024)
    left = sorted(p.name for p in root.rglob("*.json"))
    assert left == ["b.json", "c.json"]
    assert not (root / "20261120").exists()


def test_purge_llm_audits_reads_runtime_config(tmp_path, monkeypatch):
    root = tmp_path / "data" / "llm_audits"
    _file(root / "20261127" / "a.json", 10, 5)
    monkeypatch.setattr(data_cleanup, "DATA_DIR", tmp_path / "data")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "runtime.yaml").write_text("engine:\n  audit:\n    max_age_hours: 2\n", encoding="utf-8")
    data_cleanup.purge_llm_audits(root)
    assert list(root.rglob("*.json")) == []
