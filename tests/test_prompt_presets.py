"""提示词预设（engine/prompt_presets.py）的校验规则与拼装规则。"""
from __future__ import annotations

from pathlib import Path

import pytest

from engine.prompt_presets import PresetError, parse_preset


def _parse(entries):
    return parse_preset({"id": "p", "entries": entries}, preset_id="p")


H = {"slot": "history"}


@pytest.mark.parametrize("entries, message", [
    ([{"id": "a", "content": "x"}], "history 必须且只能出现一次"),
    ([H, H], "history 必须且只能出现一次"),
    ([H, {"slot": "section:s"}], "只能放在 history 之前"),
    ([{"slot": "history", "enabled": False}], "不能停用"),
    ([{"id": "a", "content": "x", "fragment": "f"}, H], "二选一"),
    ([{"id": "a", "content": "x"}, {"id": "a", "content": "y"}, H], "条目 id 重复"),
    ([{"id": "a", "role": "tool", "content": "x"}, H], "role 必须是"),
    ([{"id": "a", "scope": "dynamic", "depth": 1, "content": "x"}, H], "动态条目不能设 depth"),
    ([{"slot": "worldInfo"}, H], "未知槽位"),
])
def test_preset_validation_rejects(entries, message):
    with pytest.raises(PresetError, match=message):
        _parse(entries)


def test_each_entry_is_its_own_message_and_section_slot_places_section(tmp_path: Path):
    from engine.faces.prompt_sections import PromptSectionContext, prompt_section_registry
    from engine.inference.message_assembly import assemble_messages_with_injections
    from engine.node import Node
    from engine.prompt import assemble_prompt

    preset = _parse([{"id": "a", "content": "A"}, {"slot": "section:t.placed"}, {"id": "b", "content": "B"},
                     {"id": "off", "enabled": False, "content": "OFF"}, H,
                     {"id": "tail", "depth": 1, "content": "TAIL"}])
    node = Node(id="p", type="ai")
    dispose = [prompt_section_registry.register_section("t.placed", lambda _c: {"role": "system", "content": "PLACED"}, scope="static"),
               prompt_section_registry.register_section("t.auto", lambda _c: {"role": "system", "content": "AUTO"}, scope="static")]
    try:
        system_prompt = assemble_prompt(tmp_path, node, preset=preset)
        messages, _ = assemble_messages_with_injections(
            workspace_root=tmp_path, system_prompt=system_prompt, history=[{"role": "user", "content": "h"}],
            instruction="q", section_context=PromptSectionContext(workspace_root=tmp_path, node=node))
    finally:
        for d in dispose:
            d()
    # 相邻同角色条目不合并；未放置的 section 在 history 前；depth 条目倒插
    assert [m["content"] for m in messages] == ["A", "PLACED", "B", "AUTO", "h", "TAIL", "q"]


def test_node_with_legacy_prompt_field_fails_loudly(tmp_path: Path):
    from engine.node import NodeConfigError, load_node

    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / "old.yaml").write_text("id: old\ntype: ai\nprompt: hi\n", encoding="utf-8")
    with pytest.raises(NodeConfigError, match="migrate_prompts_to_presets.py"):
        load_node(tmp_path, "old")
