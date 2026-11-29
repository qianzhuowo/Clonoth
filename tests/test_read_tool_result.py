import asyncio
from types import SimpleNamespace

from engine.context_window import readback
from engine.conversation_store import ConversationStore, Message, MessageType


def _tool_row(call_id, content, task="t1"):
    return Message(id=call_id + "-row", role="tool", content=content, message_type=MessageType.TOOL_RESULT,
                   tool_call_id=call_id, name="grep", source_task_id=task)


def _store(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    store.append("child", _tool_row("in-child", "child text"))
    store.append("sess", _tool_row("in-session", "abc" * 10000))
    store.append("parent", _tool_row("in-parent", "parent text"))
    store.append("other", _tool_row("in-other", "secret"))
    return store


def test_lookup_order_and_isolation(tmp_path):
    store = _store(tmp_path)
    sessions = ["child", "sess", "parent"]
    for call_id, text in [("in-child", "child text"), ("in-parent", "parent text")]:
        assert readback.read_tool_result(store, sessions, call_id)["content"] == text
    running = [{"role": "tool", "tool_call_id": "in-child", "content": "running copy"}]
    assert readback.read_tool_result(store, sessions, "in-child", messages=running)["content"] == "running copy"
    missing = readback.read_tool_result(store, sessions, "in-other")
    assert not missing["ok"] and "secret" not in str(missing)


def test_offset_paging_query_and_task_budget(tmp_path):
    store = _store(tmp_path)
    state: dict = {}

    def read(**kw):
        return readback.read_tool_result(store, ["sess"], "in-session", state=state, **kw)

    first = read()
    assert first["total_chars"] == 30000 and len(first["content"]) == 12000 and first["next_offset"] == 12000
    assert read(offset=12000, limit=50000)["content"] == ("abc" * 10000)[12000:24000]
    assert "already returned" in read()["note"]  # same range again: pointer, not text
    hits = read(query="CAB", limit=2000)
    assert hits["matches"] > 1 and len(hits["content"]) <= 2000 + 20 and hits["next_offset"] is not None
    assert len(read(offset=1)["content"]) == 12000
    rest = read(offset=2)  # only what is left of the 48000-char task budget
    assert 0 < len(rest["content"]) < 12000
    assert state["chars"] == readback.TASK_BUDGET
    assert not read(offset=99)["ok"]


def test_compacted_results_report_the_summary(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    store.append("sess", Message(id="s", role="user", content="[summary]", message_type=MessageType.SUMMARY,
                                 source_task_id="compact_summary"))
    assert readback.read_tool_result(store, ["sess"], "gone") == {"ok": False, "error": "replaced by compact summary"}


def test_artifact_pointer_depends_on_whether_the_file_still_exists(tmp_path):
    ref = "data/artifacts/tool_results/t1/001_00_grep_c1.txt"
    running = [{"role": "tool", "tool_call_id": "c1", "content": f"head...\n[full output: {ref}]"}]
    gone = readback.read_tool_result(None, [], "c1", messages=running, workspace_root=tmp_path)
    assert "no longer retained" in gone["full_output"]
    (tmp_path / ref).parent.mkdir(parents=True)
    (tmp_path / ref).write_text("full", encoding="utf-8")
    kept = readback.read_tool_result(None, [], "c1", messages=running, workspace_root=tmp_path, state={})
    assert ref in kept["full_output"]


def test_tool_is_offered_only_after_this_task_folds(tmp_path):
    from engine.context_window.meter import estimate, factor
    from engine.inference import llm_call
    from providers.base import ProviderResponse
    from test_llm_call_retry import FakeProvider, make_state
    from test_request_view import _history

    def names(ls):
        return [t["function"]["name"] for t in ls.openai_tools]

    ok = lambda: ProviderResponse(ok=True, text="ok", status_code=200)  # noqa: E731
    quiet = make_state(tmp_path, FakeProvider([ok()]), messages=_history(), allowed_pseudo_tools=set())
    asyncio.run(llm_call._call_llm_with_retry(quiet, 0))
    assert readback.TOOL_NAME not in names(quiet)

    messages = _history()
    cfg = {"engine": {"context": {"request_max_tokens": int(estimate(messages) * factor("x") * 0.7)}}}
    folding = make_state(tmp_path, FakeProvider([ok()]), messages=messages, runtime_cfg=cfg, allowed_pseudo_tools=set())
    asyncio.run(llm_call._call_llm_with_retry(folding, 0))
    assert names(folding) == [readback.TOOL_NAME] and readback.TOOL_NAME in folding.allowed_pseudo_tools

    off = make_state(tmp_path, FakeProvider([ok()]), messages=_history(), runtime_cfg=cfg, allowed_pseudo_tools=set(),
                     node=SimpleNamespace(id="node", strip_images=False, control_tools="none"))
    asyncio.run(llm_call._call_llm_with_retry(off, 0))
    assert names(off) == []
    assert not any("read_tool_result(" in str(m.get("content")) for m in off.messages)
