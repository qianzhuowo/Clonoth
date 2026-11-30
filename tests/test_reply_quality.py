"""reply_quality: the host seams it relies on (H1–H4) and the plugin itself.

FakeProvider + _call_llm_with_retry, as in tests/test_llm_call_retry.py; no network.
"""
from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

import pytest

from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.inference.reply_view import final_reply, with_reply_text
from engine.inference.tool_format import create_tool_formatter
from providers.base import BaseProvider, ProviderResponse, ToolCall


class FakeProvider(BaseProvider):
    provider_name = "fake"

    def __init__(self, responses, *, model="m", channel_id="ch"):
        super().__init__(model=model)
        self.responses = list(responses)
        self.requests: list[list[dict]] = []
        self.channel_id = channel_id

    async def chat(self, *, messages, tools=None):
        self.requests.append(messages)
        return self.responses.pop(0)

    async def chat_stream(self, *, messages, tools=None, on_text=None, on_thinking=None, on_tool_delta=None):
        resp = await self.chat(messages=messages, tools=tools)
        if on_text and resp.text:
            await on_text(resp.text)
        return resp


class FakeRunContext:
    def __init__(self, root):
        self.workspace_root = root
        self.workspace = None
        self.task_id = "t1"
        self.session_id = "s1"
        self.events: list[tuple[str, dict]] = []
        self.total_usage: dict = {}
        self.task_context: dict = {}
        self.child_session_id = ""
        self._ids = itertools.count(1)

    current_llm_request_id = ""

    def begin_llm_request(self):
        self.current_llm_request_id = f"r{next(self._ids)}"
        return self.current_llm_request_id

    async def emit_event(self, event_type, payload):
        self.events.append((event_type, payload))

    async def check_cancelled(self):
        return False

    async def check_preempted(self):
        return {}

    def named(self, name):
        return [p for n, p in self.events if n == name]


def make_state(tmp_path, provider, *, tool_mode="native", output_mode="hybrid", **kw):
    fields = dict(
        rctx=FakeRunContext(tmp_path),
        node=SimpleNamespace(id="qq.chat", strip_images=False, output_mode=output_mode, tool_mode=tool_mode),
        provider=provider, registry=None, run_id="run", context_ref="", runtime_cfg={}, streaming=False,
        messages=[{"role": "user", "content": "hi"}], system_prompt=[], is_block_mode=False,
        openai_tools=[], history=[], collected_attachments=[], tool_produced_attachments=[],
        retry_max=0, use_stream=False, formatter=create_tool_formatter(tool_mode),
    )
    fields.update(kw)
    return _LoopState(**fields)


def _ok(text=None, calls=None, **kw):
    return ProviderResponse(ok=True, text=text, tool_calls=calls or [], status_code=200, **kw)


def _finish(text, **args):
    return ToolCall(id="c1", name="finish", arguments={"text": text, **args})


_JSON_FINISH = '<<<TOOL_CALL>>>\n{"name": "finish", "arguments": {"text": "done"}}\n<<<END_TOOL_CALL>>>'


# ── H1: text tool calls parsed once, inside _call_llm_with_retry ────


def test_json_mode_reply_is_parsed_before_after_llm_call(tmp_path):
    ls = make_state(tmp_path, FakeProvider([_ok("thinking aloud\n" + _JSON_FINISH)]),
                    tool_mode="json", use_stream=True, streaming=True)
    resp = asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    assert [(c.name, c.arguments) for c in resp.tool_calls] == [("finish", {"text": "done"})]
    assert "<<<TOOL_CALL>>>" not in (resp.text or "")
    finals = ls.rctx.named("stream_text_final")
    assert len(finals) == 1 and finals[0]["llm_request_id"] == "r1"


def test_replacement_call_is_parsed_the_same_way(tmp_path):
    ls = make_state(tmp_path, FakeProvider([]), tool_mode="json")
    other = FakeProvider([_ok(_JSON_FINISH)])
    resp = asyncio.run(llm_call.call_provider_once(ls, 0, other))
    assert [c.name for c in resp.tool_calls] == ["finish"]


# ── reply_view ──────────────────────────────────────────────────────

HYBRID = SimpleNamespace(output_mode="hybrid")
TOOL_ONLY = SimpleNamespace(output_mode="tool_only")


@pytest.mark.parametrize("resp,node,expected", [
    (_ok("hello"), HYBRID, ("plain", "hello")),
    (_ok("hello"), TOOL_ONLY, None),
    (_ok(None, [_finish("bye")]), TOOL_ONLY, ("finish", "bye")),
    (_ok(None, [ToolCall(id="a", name="ask", arguments={"text": "why?"})]), HYBRID, ("ask", "why?")),
    (_ok(None, [ToolCall(id="a", name="read_file", arguments={"path": "x"})]), HYBRID, None),
    (_ok(None, [_finish("bye"), ToolCall(id="b", name="intermediate_reply", arguments={"text": "x"})]), HYBRID, None),
    (_ok(None, [_finish("bye", attachment_paths=["a.png"])]), HYBRID, None),
    (_ok("hello", inline_data=[{"mimeType": "image/png", "data": "x"}]), HYBRID, None),
    (ProviderResponse(ok=False, text="hello"), HYBRID, None),
])
def test_final_reply(resp, node, expected):
    view = final_reply(resp, node)
    assert (view.kind, view.text) == expected if expected else view is None


@pytest.mark.parametrize("resp", [
    _ok("hello", provider_meta={"raw_parts": [{"text": "hello"}], "k": 1}),
    _ok(None, [_finish("bye")], provider_meta={"raw_parts": [{"text": "x"}], "k": 1}),
])
def test_with_reply_text_copies(resp):
    view = final_reply(resp, HYBRID)
    new = with_reply_text(resp, view, "fixed")
    assert final_reply(new, HYBRID).text == "fixed"
    assert final_reply(resp, HYBRID).text == view.text          # original untouched
    assert new.provider_meta == {"k": 1} and "raw_parts" in resp.provider_meta


# ── H4: usage counted per actual request ────────────────────────────

_U = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}


def test_usage_of_every_request_is_counted(tmp_path, monkeypatch):
    async def no_sleep(sec):
        return None
    monkeypatch.setattr(llm_call, "_sleep", no_sleep)
    failed = ProviderResponse(ok=False, status_code=503, error="overloaded", usage=dict(_U))
    ls = make_state(tmp_path, FakeProvider([failed, _ok("first", usage=dict(_U))]), retry_max=1)
    asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    # A replacement call (fallback, or a reply rejected and asked again) adds its own.
    asyncio.run(llm_call.call_provider_once(ls, 0, FakeProvider([_ok("second", usage=dict(_U))])))
    assert ls.rctx.total_usage == {"prompt_tokens": 30, "completion_tokens": 6, "total_tokens": 36}


# ── H2/H3: the host voids replaced requests; call_provider carries the reason ──

from contextlib import nullcontext  # noqa: E402

from engine.hooks import HookRegistry  # noqa: E402
from engine.inference import ai_step  # noqa: E402


class FakeAudit:
    def __init__(self):
        self.records: list[dict] = []

    def attempt(self, **fields):
        self.records.append(fields)
        return SimpleNamespace(observing=nullcontext, finish=self._finish)

    async def _finish(self, resp, failure, **kw):
        return None


def _fire(tmp_path, monkeypatch, handlers, first=None):
    registry = HookRegistry()
    for priority, fn in handlers:
        registry.register("after_llm_call", fn, priority=priority)
    monkeypatch.setattr(ai_step, "hook_registry", registry)
    ls = make_state(tmp_path, FakeProvider([]), audit=FakeAudit())
    ls.rctx.begin_llm_request()
    ctx, _ = asyncio.run(ai_step._fire_after_llm_call(ls, 0, first or _ok("orig")))
    aborted = [(p["llm_request_id"], p["reason"]) for p in ls.rctx.named("llm_request_aborted")]
    return ls, ctx, aborted


def _replacing(reason, text):
    async def handler(ctx):
        new = await ctx.extra["call_provider"](FakeProvider([_ok(text)]), reason=reason)
        ctx.response = new
    handler.name = f"replace_{reason}"  # the registry keys handlers by name
    return handler


def test_untouched_response_voids_nothing(tmp_path, monkeypatch):
    async def look(ctx):
        return None
    ls, ctx, aborted = _fire(tmp_path, monkeypatch, [(0, look)])
    assert aborted == [] and ls.rctx.current_llm_request_id == "r1"


def test_replaced_request_is_voided_with_the_call_reason(tmp_path, monkeypatch):
    ls, ctx, aborted = _fire(tmp_path, monkeypatch, [(-30, _replacing("reply_quality", "again"))])
    assert ctx.response.text == "again"
    assert aborted == [("r1", "reply_quality")]
    assert ls.rctx.current_llm_request_id == "r2"
    # H3: the replacement's first attempt records why, linked to the request it replaces.
    assert ls.audit.records[-1]["replace_reason"] == "reply_quality"
    assert ls.audit.records[-1]["from_request_id"] == "r1"


def test_chained_replacements_void_each_superseded_request(tmp_path, monkeypatch):
    failed = ProviderResponse(ok=False, status_code=503, error="down")
    ls, ctx, aborted = _fire(tmp_path, monkeypatch, [
        (-20, _replacing("fallback", "from backup")), (-30, _replacing("reply_quality", "better"))], first=failed)
    assert aborted == [("r1", "fallback"), ("r2", "reply_quality")]
    assert ls.rctx.current_llm_request_id == "r3"


def test_kept_original_voids_only_the_rejected_retry(tmp_path, monkeypatch):
    async def retry_but_keep(ctx):
        await ctx.extra["call_provider"](FakeProvider([_ok("still bad")]), reason="reply_quality")
    ls, ctx, aborted = _fire(tmp_path, monkeypatch, [(-30, retry_but_keep)])
    assert ctx.response.text == "orig"
    assert aborted == [("r2", "reply_quality")]
    assert ls.rctx.current_llm_request_id == "r1"


def test_hook_built_response_gets_a_fresh_request_id(tmp_path, monkeypatch):
    async def rewrite(ctx):
        ctx.response = with_reply_text(ctx.response, final_reply(ctx.response, HYBRID), "rewritten")
    ls, ctx, aborted = _fire(tmp_path, monkeypatch, [(0, rewrite)])
    assert aborted == [("r1", "replaced")]
    assert ls.rctx.current_llm_request_id == "r2"


# ── plugins/reply_quality ───────────────────────────────────────────

import logging  # noqa: E402

import yaml  # noqa: E402
from pathlib import Path  # noqa: E402

from engine.protocol import TaskAction  # noqa: E402
from plugins import reply_quality as rq  # noqa: E402

_RULE = {"label": "leak", "match": "contains", "pattern": "TODO"}


def _run_plugin(tmp_path, monkeypatch, first, retries, *, config=None, node="qq.chat",
                output_mode="hybrid", task_context=None, state=None):
    if config is not None:
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "config" / "reply_quality.yaml").write_text(
            config if isinstance(config, str) else yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    registry = HookRegistry()
    registry.register("after_llm_call", rq.ReplyQualityHandler().handle, priority=-30)
    monkeypatch.setattr(ai_step, "hook_registry", registry)
    retry_provider = FakeProvider(list(retries))
    ls = make_state(tmp_path, retry_provider, output_mode=output_mode)
    ls.node.id = node
    ls.rctx.task_context = task_context or {}
    if state is not None:
        ls.plugin_data["reply_quality"] = state
    ls.rctx.begin_llm_request()
    ctx, result = asyncio.run(ai_step._fire_after_llm_call(ls, 0, first))
    return ls, ctx, result, retry_provider


def _cfg(**kw):
    return {"rules": [_RULE], **kw}


@pytest.mark.parametrize("config", [None, {"rules": []}])
def test_no_rules_means_no_check(tmp_path, monkeypatch, config):
    first = _ok("TODO")
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, first, [], config=config)
    assert ctx.response is first and p.requests == []


def test_plain_hit_retries_once_with_feedback_and_voids_the_rejected_card(tmp_path, monkeypatch):
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, _ok("TODO later"), [_ok("fine")], config=_cfg())
    assert ctx.response.text == "fine"
    sent = p.requests[0]
    assert sent[:-1] == ls.messages and sent[-1]["role"] == "user" and "leak" in sent[-1]["content"]
    assert ls.messages == [{"role": "user", "content": "hi"}]  # neither feedback nor rejected text in history
    assert [(e["llm_request_id"], e["reason"]) for e in ls.rctx.named("llm_request_aborted")] == [("r1", "reply_quality")]
    assert [e["action"] for e in ls.rctx.named("reply_quality_rejected")] == ["retry"]


def test_finish_reply_is_checked_but_real_tool_calls_are_not(tmp_path, monkeypatch):
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, _ok(None, [_finish("TODO")]),
                                [_ok(None, [_finish("ok")])], config=_cfg(), output_mode="tool_only")
    assert ctx.response.tool_calls[0].arguments["text"] == "ok"
    tool = _ok("TODO", [ToolCall(id="a", name="read_file", arguments={"path": "TODO"})])
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, tool, [], config=_cfg())
    assert ctx.response is tool and p.requests == []


def test_tool_only_plain_text_is_not_checked(tmp_path, monkeypatch):
    first = _ok("TODO")
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, first, [], config=_cfg(), output_mode="tool_only")
    assert ctx.response is first and p.requests == []


def test_exhausted_keep_delivers_the_retry(tmp_path, monkeypatch):
    ls, ctx, _, _ = _run_plugin(tmp_path, monkeypatch, _ok("TODO a"), [_ok("TODO b")], config=_cfg())
    assert ctx.response.text == "TODO b"
    assert [e["action"] for e in ls.rctx.named("reply_quality_rejected")] == ["retry", "keep"]


def test_exhausted_fail_hands_a_failure_to_the_host(tmp_path, monkeypatch):
    ls, ctx, _, _ = _run_plugin(tmp_path, monkeypatch, _ok("TODO a"), [_ok("TODO b")],
                                config=_cfg(on_exhausted="fail", fail_message="no luck"))
    assert not ctx.response.ok and ctx.response.error == "no luck"
    # both shown cards are void; the failure gets its own request id
    assert {e["llm_request_id"] for e in ls.rctx.named("llm_request_aborted")} == {"r1", "r2"}


@pytest.mark.parametrize("first,retry,read", [
    (_ok("TODO a"), _ok("TODO b"), lambda r: r.text),
    (_ok(None, [_finish("TODO a")]), _ok(None, [_finish("TODO b")]), lambda r: r.tool_calls[0].arguments["text"]),
])
def test_exhausted_replace(tmp_path, monkeypatch, first, retry, read):
    ls, ctx, _, _ = _run_plugin(tmp_path, monkeypatch, first, [retry],
                                config=_cfg(on_exhausted="replace", replacement_text="稍后再聊"))
    assert read(ctx.response) == "稍后再聊"


def test_failed_retry_keeps_the_original_without_fallback(tmp_path, monkeypatch):
    first = _ok("TODO a")
    ls, ctx, _, _ = _run_plugin(tmp_path, monkeypatch, first,
                                [ProviderResponse(ok=False, status_code=503, error="down")], config=_cfg())
    assert ctx.response is first
    assert [(e["llm_request_id"], e["reason"]) for e in ls.rctx.named("llm_request_aborted")] == [("r2", "reply_quality")]


def test_preempted_and_cancelled_retries_propagate(tmp_path, monkeypatch):
    async def none(*a, **k):
        return None
    monkeypatch.setattr(ai_step, "call_provider_once", none)
    _, _, result, _ = _run_plugin(tmp_path, monkeypatch, _ok("TODO"), [], config=_cfg())
    assert result.skip_step
    stop = TaskAction(action="cancel", node_id="qq.chat")

    async def cancel(*a, **k):
        return stop
    monkeypatch.setattr(ai_step, "call_provider_once", cancel)
    _, _, result, _ = _run_plugin(tmp_path, monkeypatch, _ok("TODO"), [], config=_cfg())
    assert result.action is stop


def test_per_task_budget(tmp_path, monkeypatch):
    first = _ok("TODO")
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, first, [], config=_cfg(max_retries_per_task=1),
                                state={"retries": 1})
    assert ctx.response is first and p.requests == []


@pytest.mark.parametrize("kw", [
    {"task_context": {"is_system_task": True}},
    {"task_context": {"caller_task_id": "t0"}},
    {"node": "web.main"},
])
def test_scope(tmp_path, monkeypatch, kw):
    first = _ok("TODO")
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, first, [], config=_cfg(nodes=["qq.*"]), **kw)
    assert ctx.response is first and p.requests == []


def test_matching_rules():
    cfg = rq.parse_config({"max_chars": 20, "rules": [
        {"label": "q", "match": "contains", "pattern": "坏词", "ignore_quoted": True},
        {"label": "re", "match": "regex", "pattern": r"^\s*好的[。！]?\s*$"},
        {"label": "ex", "match": "exact", "pattern": "嗯"},
    ]})
    assert cfg.first_hit("他说「坏词」“坏词”\"坏词\"") is None
    assert cfg.first_hit("真的坏词").label == "q"
    assert cfg.first_hit(" 好的。").label == "re"
    assert cfg.first_hit(" 嗯 ").label == "ex" and cfg.first_hit("嗯嗯") is None
    assert cfg.first_hit("x" * 20 + "坏词") is None  # beyond max_chars


def test_rule_limits():
    cfg = rq.parse_config({"rules": [{"pattern": f"p{i}"} for i in range(40)] + []})
    assert len(cfg.rules) == rq.MAX_RULES
    cfg = rq.parse_config({"rules": [{"pattern": "a" * 300}]})
    assert len(cfg.rules[0].pattern) == rq.MAX_PATTERN


@pytest.mark.parametrize("text", [
    "rules: {}", "rules: [{match: fuzzy, pattern: x}]", "rules: [{match: regex, pattern: '('}]",
    "on_exhausted: replace\nrules: [{pattern: x}]", "- not a mapping", "rules: [{pattern: x}\n",
])
def test_invalid_config_passes_and_logs_once(tmp_path, monkeypatch, caplog, text):
    first = _ok("x TODO")
    with caplog.at_level(logging.WARNING, logger=rq.__name__):
        for _ in range(2):
            ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, first, [], config=None if _ else text)
            assert ctx.response is first and p.requests == []
    assert len([r for r in caplog.records if "invalid" in r.getMessage()]) == 1


def test_example_config_is_valid():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    cfg = rq.parse_config(yaml.safe_load((root / "config" / "reply_quality.example.yaml").read_text(encoding="utf-8")))
    assert cfg.rules and cfg.on_exhausted == "keep"


# ── production thought leaks (events seq 7376, abridged, and seq 6943; face names neutralised) ──

from engine.thinking_leak import split_leaked_thinking  # noqa: E402

# Model-written thinking under a header, no closing marker: thought and reply share a line.
LEAK_7376 = ("思考过程：\n老大说“今天抽卡快到大保底了”。这是日常闲聊/抽卡吐槽。\n用亲近活泼的语气安慰老大，"
             "顺便给老大加点欧气（比如祝下一发双黄回本），用 `[SPLIT]` 分段，穿插1~2个可用表情（比如 `摸摸头`、"
             "`抽卡嘛重在参与`）。摸摸老大，先别慌，大保底在手说明马上就能稳稳把老婆/老公接回家了 "
             "[表情:摸摸头][SPLIT]老大这是在抽哪个池子呀，还差几发够大保底 [表情:抽卡嘛重在参与]")
LEAK_6943 = "思考过程\n阿巴阿巴，玛卡巴卡[表情:打招呼][SPLIT]老大晚上好呀，这是在测试我有没有睡着吗~"
OTHER_LEAKS = (
    "🧠 **Thought Process:**\n\nThe NovelAI planner generated the image.画好啦老大",
    "🧠Thinking Process:\n\nLet's reply directly without outputting any thought process!",
    "思考: Let's immediately reply without leaking any thought text in the final output!\n\n呜，我错了",
    "🧠💭\n好家伙，昨天晚饭手撕鸡",
)
CLEAN = (
    "原来是炸酱面，是我眼拙 [表情:思考失败][SPLIT]不过二少你自己说全炫完了",
    "思考一下再告诉你",
    "老大，思考过程不用发给你看啦",
    "Thinking about it, the answer is 42.",
)


def _example_config():
    root = Path(__file__).resolve().parents[1]
    return rq.parse_config(yaml.safe_load((root / "config" / "reply_quality.example.yaml").read_text(encoding="utf-8")))


@pytest.mark.parametrize("text", [LEAK_7376, LEAK_6943, *OTHER_LEAKS])
def test_production_thought_leaks_hit_the_example_rule_and_are_not_cut(text):
    assert _example_config().first_hit(text).label == "思考过程外泄"
    # No closing marker: the deterministic splitter must not guess a boundary.
    assert split_leaked_thinking(text) is None


@pytest.mark.parametrize("text", CLEAN)
def test_ordinary_replies_do_not_hit_the_example_rule(text):
    assert _example_config().first_hit(text) is None


@pytest.mark.parametrize("first", [_ok(LEAK_7376), _ok(None, [_finish(LEAK_6943)])])
def test_leaked_reply_is_regenerated_with_the_example_config(tmp_path, monkeypatch, first):
    root = Path(__file__).resolve().parents[1]
    config = (root / "config" / "reply_quality.example.yaml").read_text(encoding="utf-8")
    ls, ctx, _, p = _run_plugin(tmp_path, monkeypatch, first, [_ok("摸摸老大，大保底稳了 [表情:摸摸头]")], config=config)
    assert ctx.response.text == "摸摸老大，大保底稳了 [表情:摸摸头]"
    assert "思考过程外泄" in p.requests[0][-1]["content"]
