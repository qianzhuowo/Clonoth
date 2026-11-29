from types import SimpleNamespace

import pytest

from engine.context_window import tool_catalog
from engine.inference.pseudo_tools import build_node_tool_specs, node_full_tools
from engine.inference.tool_format import create_tool_formatter
from engine.node import Node, ToolAccess


def _spec(name, size, source=""):
    spec = {
        "name": name,
        "description": "First sentence. " + "detail " * size,
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["a", "b"], "description": "x" * 50},
                "big": {"type": "string", "enum": [str(i) for i in range(9)]},
                "opts": {"type": "object", "properties": {"deep": {"type": "string"}}},
            },
            "required": ["action"],
        },
    }
    if source:
        spec["source"] = source
    return spec


def _build(specs, mode="auto", threshold=24000, **node_kw):
    registry = SimpleNamespace(list_specs=lambda: specs, get_spec=None)
    node = Node(id="n", type="ai", tool_access=ToolAccess(mode="all"), **node_kw)
    cfg = {"engine": {"tool_catalog": {"mode": mode, "auto_threshold_chars": threshold}}}
    allowed, tools = build_node_tool_specs(registry=registry, node=node, runtime_cfg=cfg)
    return registry, node, allowed, {t["function"]["name"]: t["function"] for t in tools}


def test_skeleton_keeps_required_and_short_enums():
    fn = tool_catalog.skeleton({"type": "function", "function": {
        "name": "t", "description": "Does a thing. More text.", "parameters": _spec("t", 1)["input_schema"]}})["function"]
    assert fn["description"].startswith("Does a thing.") and "More text" not in fn["description"]
    props = fn["parameters"]["properties"]
    assert props == {"action": {"type": "string", "enum": ["a", "b"]}, "big": {"type": "string"}, "opts": {"type": "object"}}
    assert fn["parameters"]["required"] == ["action"]


def test_auto_threshold_folds_mcp_first_and_is_stable():
    specs = [_spec("local_big", 400), _spec("mcp_x_tool", 300, source="mcp"), _spec("local_small", 10)]
    _, _, allowed, small = _build(specs, threshold=10**6)
    assert "tool_help" not in small  # under the threshold nothing changes
    registry, node, allowed, tools = _build(specs, threshold=4000)
    assert "tool_help" in tools and allowed == {"local_big", "mcp_x_tool", "local_small"}
    assert "tool_help" in tools["mcp_x_tool"]["description"]  # MCP folded first
    assert tools["local_small"]["description"] == specs[2]["description"]
    assert _build(specs, threshold=4000)[3] == tools
    _, _, _, off = _build(specs, mode="off", threshold=0)
    assert "tool_help" not in off
    _, _, _, on = _build(specs, mode="on", tool_catalog_expand=["local_small"])
    assert "tool_help" in on["local_big"]["description"] and "tool_help" not in on["local_small"]["description"]


@pytest.mark.parametrize("tool_mode", ["native", "fake-native", "json"])
def test_skeleton_tools_go_through_every_tool_mode(tool_mode):
    _, _, _, tools = _build([_spec("a", 400)], mode="on")
    openai_tools = [{"type": "function", "function": fn} for fn in tools.values()]
    prompt, api_tools = create_tool_formatter(tool_mode).inject_tool_definitions(openai_tools, "sys")
    assert "tool_help" in prompt + str(api_tools)


def test_tool_help_returns_only_visible_tools(monkeypatch):
    import engine.inference.pseudo_tools as pt

    specs = [_spec("a", 5), _spec("hidden", 5)]
    registry = SimpleNamespace(list_specs=lambda: specs)
    monkeypatch.setattr(pt.tool_visibility_registry, "hidden", lambda node, root: ({"hidden"}, set()))
    node = Node(id="n", type="ai", tool_access=ToolAccess(mode="all"))
    result = tool_catalog.tool_help(node_full_tools(registry, node, None), ["a", "hidden", "nope"])
    assert [t["name"] for t in result["tools"]] == ["a"]
    assert result["tools"][0]["parameters"]["properties"]["action"]["description"] == "x" * 50
    assert result["unknown_names"] == ["hidden", "nope"]
