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


def _assemble(tmp_path: Path, entries: list[dict], **preset_fields) -> list[dict]:
    from engine.faces.prompt_sections import PromptSectionContext, prompt_section_registry
    from engine.inference.message_assembly import assemble_messages_with_injections
    from engine.node import Node
    from engine.prompt import assemble_prompt
    from engine.prompt_segments import flatten, message_text, summarize

    preset = parse_preset({"id": "p", "entries": entries, **preset_fields}, preset_id="p")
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
    segments = flatten(messages)
    for index, message in enumerate(messages):
        ranges = [s.range for s in segments if s.message_index == index]
        assert ranges[0][0] == 0 and ranges[-1][1] == len(message_text(message))
        assert all(a[1] == b[0] for a, b in zip(ranges, ranges[1:]))
    assert summarize(segments)["unknown"] == 0
    return messages


_MERGE_ENTRIES = [
    {"id": "a", "content": "A\n"}, {"id": "dyn", "scope": "dynamic", "content": "D"},
    {"id": "off", "enabled": False, "content": "OFF"}, {"id": "b", "content": "B"},
    {"id": "u1", "role": "user", "content": "U1"}, {"id": "u2", "role": "user", "content": "U2"},
    {"slot": "section:t.placed"}, {"id": "c", "content": "C"}, H,
    {"id": "t1", "content": "T1"}, {"id": "tail", "depth": 1, "content": "TAIL"}, {"id": "t2", "content": "T2"},
]


def test_adjacent_same_role_entries_merge_by_default(tmp_path: Path):
    messages = _assemble(tmp_path, _MERGE_ENTRIES)
    contents = [m["content"] for m in messages]
    # 原文以一个换行连接（A 自带的换行保留）；dynamic、停用、depth 条目不打断合并；槽位与 history 打断合并
    assert contents[:5] == ["A\n\nB", "U1\nU2", "PLACED", "C", "AUTO"]
    assert contents[5:7] == ["h", "q"] and messages[7].get("_dynamic")
    assert contents[8:] == ["TAIL", "T1\nT2"]


def test_merge_can_be_turned_off_per_preset(tmp_path: Path):
    contents = [m["content"] for m in _assemble(tmp_path, _MERGE_ENTRIES, merge_adjacent_roles=False)]
    assert contents[:7] == ["A", "B", "U1", "U2", "PLACED", "C", "AUTO"]
    assert contents[-3:] == ["T1", "TAIL", "T2"]
    with pytest.raises(PresetError, match="merge_adjacent_roles"):
        parse_preset({"id": "p", "entries": [H], "merge_adjacent_roles": "yes"}, preset_id="p")


def test_node_with_legacy_prompt_field_fails_loudly(tmp_path: Path):
    from engine.node import NodeConfigError, load_node

    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / "old.yaml").write_text("id: old\ntype: ai\nprompt: hi\n", encoding="utf-8")
    with pytest.raises(NodeConfigError, match="migrate_prompts_to_presets.py"):
        load_node(tmp_path, "old")
