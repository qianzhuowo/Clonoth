"""提示词来源段（engine/prompt_segments.py）的拼装不变式。

覆盖（节点提示词来自预设，ref 为真实条目 id）：每条消息的段 range 升序、不重叠、覆盖全文；没有 unknown；{{instruction}} 切成
preset_entry / turn_input / preset_entry 三段；发给模型的请求体不含 _segments；
绘图规划消息同样满足；workspace_context section 按工作区绑定去重。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from engine.faces.prompt_sections import PromptSectionContext, prompt_section_registry
from engine.inference.message_assembly import assemble_messages_with_injections
from engine.inference.tool_format import build_llm_messages, create_tool_formatter
from engine.node import Node
from engine.prompt import assemble_prompt
from engine.prompt_segments import SEGMENTS_KEY, flatten, message_text, summarize


def _assert_covering(messages):
    segments = flatten(messages)
    for index, message in enumerate(messages):
        text = message_text(message)
        pos = 0
        for seg in (s for s in segments if s.message_index == index):
            assert seg.range[0] == pos, (index, seg)
            assert seg.range[1] - seg.range[0] == seg.chars
            pos = seg.range[1]
        assert pos == len(text), (index, pos, len(text))
    assert summarize(segments)["unknown"] == 0
    assert not [s for s in segments if s.kind == "unknown"]
    return segments


def _node(**extra):
    return Node(id="seg.node", name="Seg", type="ai", tool_mode="native", extra=extra)


def _preset(root: Path, entries: list[dict], fragments: dict[str, str] | None = None) -> None:
    import yaml

    prompts = root / "config" / "prompts"
    (prompts / "fragments").mkdir(parents=True, exist_ok=True)
    (prompts / "seg.node.yaml").write_text(yaml.safe_dump({"id": "seg.node", "entries": entries}, allow_unicode=True),
                                           encoding="utf-8")
    for name, text in (fragments or {}).items():
        (prompts / "fragments" / name).write_text(text, encoding="utf-8")


def test_preset_assembly_is_fully_attributed(tmp_path: Path):
    _preset(tmp_path, [
        {"id": "persona", "name": "人设", "fragment": "persona"},
        {"id": "main", "content": "Static tail"},
        {"slot": "history"},
        {"id": "dyn", "scope": "dynamic", "content": "Before {{instruction}} after"},
    ], {"persona.example.md": "PERSONA {{node_name}}\n"})
    node = _node()
    system_prompt = assemble_prompt(tmp_path, node, variables={"instruction": "hello"})

    def static_section(_ctx):
        return {"role": "system", "content": "STATIC SECTION"}

    def dynamic_section(_ctx):
        return "DYNAMIC SECTION"

    dispose = [prompt_section_registry.register_section("test.static", static_section, scope="static"),
               prompt_section_registry.register_section("test.dynamic", dynamic_section, scope="dynamic")]
    try:
        history = [{"role": "user", "content": "old", "id": "m1"},
                   {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                       "function": {"name": "x", "arguments": "{}"}}]},
                   {"role": "tool", "content": "result", "tool_call_id": "c1"}]
        messages, _skipped = assemble_messages_with_injections(
            workspace_root=tmp_path, system_prompt=system_prompt, history=history, instruction="hello",
            section_context=PromptSectionContext(workspace_root=tmp_path, node=node, history=history, instruction="hello"),
        )
    finally:
        for d in dispose:
            d()

    segments = _assert_covering(messages)
    kinds = {s.kind for s in segments}
    assert {"preset_entry", "fragment", "slot_section", "history", "turn_input", "dynamic_section",
            "runtime", "separator"} <= kinds
    fragment = next(s for s in segments if s.kind == "fragment")
    assert fragment.ref["fragment"] == "persona" and fragment.ref["private"] is False
    # 相邻同角色条目缺省合并：片段原文（含末尾换行）+ 一个换行分隔符 + 下一条目
    assert fragment.ref["entry_id"] == "persona" and messages[0]["content"] == "PERSONA Seg\n\nStatic tail"
    assert [s.kind for s in segments if s.message_index == 0] == ["fragment", "separator", "preset_entry"]
    entry = next(s for s in segments if s.kind == "preset_entry" and s.message_index == 0)
    assert entry.ref == {"preset": "seg.node", "entry_id": "main"}
    dynamic = next(m for m in messages if m.get("_dynamic"))
    dyn_kinds = [s["kind"] for s in dynamic[SEGMENTS_KEY]]
    cut = dyn_kinds.index("turn_input")
    assert dyn_kinds[cut - 1] == "preset_entry" and dyn_kinds[cut + 1] == "preset_entry"
    assert dynamic[SEGMENTS_KEY][cut - 1]["ref"]["entry_id"] == "dyn"
    start, end = dynamic[SEGMENTS_KEY][cut]["range"]
    assert dynamic["content"][start:end] == "hello"

    body = build_llm_messages(messages, create_tool_formatter("native"))
    assert all(SEGMENTS_KEY not in m for m in body)
    assert SEGMENTS_KEY not in repr(body)


def test_post_history_and_depth_entries_are_attributed(tmp_path: Path):
    _preset(tmp_path, [{"id": "sys", "content": "SYS {{instruction}}"}, {"slot": "history"},
                       {"id": "prefill", "role": "assistant", "content": "PREFILL"}])
    system_prompt = assemble_prompt(tmp_path, _node(), variables={"instruction": "hi"})
    messages, _ = assemble_messages_with_injections(
        workspace_root=tmp_path, system_prompt=system_prompt, history=[], instruction="hi")
    _assert_covering(messages)
    assert [s["kind"] for s in messages[0][SEGMENTS_KEY]] == ["preset_entry", "turn_input"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant"]


def _planner_messages(texts, tool_protocol_text=None):
    """模板预设（target draw.planner）+ 给定阶段文本 → 规划消息链。"""
    from pathlib import Path

    import yaml

    from engine.faces.prompts import PluginPromptsFace, declared_target
    from engine.prompt_presets import parse_preset
    from plugins.draw.planner.assembly import Block, build_planner_messages
    from plugins.draw.planner.preset import TARGET, TARGET_SPEC

    repo = Path(__file__).resolve().parents[1]
    dispose = None if declared_target(TARGET) else PluginPromptsFace().register_target(TARGET, TARGET_SPEC)
    try:
        data = yaml.safe_load((repo / "config/prompts/draw.novelai_planner.example.yaml").read_text(encoding="utf-8"))
        preset = parse_preset(data, preset_id="draw.novelai_planner")
        fragment_refs = {"opening": "novelai/top-system", "content": "novelai/content", "guide": "novelai/tag-guide",
                         "rules": "novelai/scene-rules"}
        blocks = {k: Block(v, "fragment", k, {"fragment": fragment_refs[k]}) if k in fragment_refs else Block(v)
                  for k, v in texts.items()}
        return build_planner_messages(repo, preset, blocks, tool_protocol_text=tool_protocol_text)
    finally:
        if dispose is not None:
            dispose()


def test_draw_planner_messages_are_attributed():
    texts = {"opening": "OPEN", "frame": "FRAME", "content": "CONTENT", "guide": "GUIDE", "rules": "RULES", "limits": "LIM"}
    for protocol in (None, "TOOLS TEXT"):
        messages = _planner_messages(texts, tool_protocol_text=protocol)
        segments = _assert_covering(messages)
        assert any(s.kind == "fragment" and s.ref["fragment"] == "novelai/top-system" for s in segments)
        assert any(s.kind == "slot_section" and s.ref.get("section") == "draw.stage.approval" for s in segments)
        assert any(s.ref.get("section") == "draw.tool_protocol" for s in segments) is bool(protocol)
        # tool 返回是 JSON 包装：包装里仍按块登记，块的 range 切出来是该块的 JSON 转义文本
        guide = next(s for s in segments if s.ref.get("fragment") == "novelai/tag-guide")
        assert messages[guide.message_index]["role"] == "tool"
        assert message_text(messages[guide.message_index])[guide.range[0]:guide.range[1]] == "GUIDE"
        rules = next(s for s in segments if s.ref.get("fragment") == "novelai/scene-rules")
        assert rules.message_index == guide.message_index and rules.range[0] > guide.range[1]


def test_workspace_context_section_dedups_by_binding(tmp_path: Path):
    from engine.builtin.workspace_context import SECTION_NAME, render_workspace_context

    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    node = SimpleNamespace(extra={"workspace_context": True})
    ctx = PromptSectionContext(workspace_root=tmp_path, node=node, workspace=tmp_path, workspace_name="w")
    first = render_workspace_context(ctx)
    assert "a.txt" in first["content"]
    injected = {"role": "user", "content": first["content"], "_dynamic": True,
                "_meta": {"injected_hashes": first["_injected_hashes"]}}
    ctx.history = [injected]
    assert render_workspace_context(ctx) is None
    ctx.workspace_name = "other"
    assert render_workspace_context(ctx)["_injected_hashes"].keys() == {SECTION_NAME}


def test_snapshot_drops_segments_and_restore_attributes_structurally(tmp_path: Path):
    import json

    from engine.context_store import load_context_snapshot, save_context_snapshot
    from engine.prompt_segments import restore_segments

    _preset(tmp_path, [{"id": "sys", "content": "SYS {{instruction}}"}, {"slot": "history"}])
    messages = [m for m in assemble_prompt(tmp_path, _node(), variables={"instruction": "hi"}) if "slot" not in m]
    messages += [{"role": "user", "content": "q"},
                 {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                     "function": {"name": "x", "arguments": "{}"}}]},
                 {"role": "user", "content": "r", "_meta": {"message_type": "tool_result"}}]
    ref = save_context_snapshot(tmp_path, "s1", {"node_id": "n", "messages": messages, "step_count": 1})
    assert SEGMENTS_KEY not in (tmp_path / ref).read_text(encoding="utf-8")
    assert SEGMENTS_KEY in messages[0]  # 不改调用方的 live 消息
    restored = restore_segments(load_context_snapshot(tmp_path, ref)["messages"])
    kinds = [s.kind for s in _assert_covering(restored)]
    assert kinds == ["history", "history", "assistant", "tool_result"]
    assert json.loads(json.dumps(restored))  # 仍可序列化


def test_request_view_and_resume_inserts_are_attributed():
    import asyncio

    from engine.context_window import request_view
    from engine.inference.resume_builder import apply_resume_messages

    tool = {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "x" * 3000}
    folded = request_view._folded_message(tool, "c1", True)
    assert folded["content"] == request_view.folded_content(tool["content"], "c1", True)
    assert [s.kind for s in _assert_covering([folded, request_view.omission_note(2)])] == ["tool_result", "runtime", "runtime"]

    messages: list = []
    asyncio.run(apply_resume_messages(messages=messages, resume_data={"type": "child_failed", "from_node": "n", "error": "e"},
                                      formatter=None, node=None, rctx=None))
    assert [s.kind for s in _assert_covering(messages)] == ["runtime"]
