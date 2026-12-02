"""SillyTavern（酒馆）Chat Completion 预设 JSON → A 的预设映射：只在导入时一次性转换，运行时不认酒馆格式。

纯函数：不读写文件、不校验（调用方用 engine.prompt_presets.parse_preset 校验转换结果）。

酒馆行为（按 SillyTavern 1.19.0 public/scripts/openai.js / PromptManager.js 核实）：
- prompt_order：Chat Completion 的 Prompt Manager 用 global 策略，dummyId = 100001，所以取
  character_id 100001 的一组；没有时取条目最多的一组；旧格式是平铺的 [{identifier, enabled}]；
  Prompt Manager 导出文件（{version, type, data: {prompts, prompt_order}}）先解开 data。
- injection_position 0 = 相对位置（按 prompt_order 排）；1 = 绝对位置：按 injection_depth 插进聊天记录，
  同深度先按 injection_order 从小到大、再按角色 assistant → user → system（时间顺序），同深度同 order
  同角色的多条用一个换行合成一条消息。
- squash_system_messages 默认 false；为 true 时只合并相邻、无 name 的 system 消息（单换行），
  而且包括聊天记录和注入的 system 消息。

映射到 A：
- 文本条目 → 文本条目（id 规范化、name、role、enabled、content）；chatHistory → slot: history；
  chatHistory 之后的相对条目 = history 之后（本轮输入之后）的条目；绝对位置条目 → history 之后带 depth。
- A 没有对应内容的标记位（世界书、角色卡、persona、示例对话等）不转换，只在报告里列出。
- 宏：{{char}} → {{node_name}}、{{input}} → {{instruction}}；{{newline}} → 换行、{{noop}} → 空、
  {{// 注释}} → 删除；其余原样保留并逐条列出（A 渲染时不认识的 {{…}} 原样发给模型）。
- merge_adjacent_roles 按源 squash_system_messages 写，缺省写 false。
- 采样参数等其余顶层字段不导入，列在报告里。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from engine.prompt_presets import ENTRY_ID_RE, ROLES, SLOT_HISTORY, TARGET_NODE

ST_DUMMY_CHARACTER_ID = 100001
ST_DEFAULT_DEPTH = 4
ST_DEFAULT_ORDER = 100
HISTORY_MARKER = "chatHistory"

# A 没有对应内容的酒馆标记位（世界书 / 角色卡 / 用户人设 / 示例对话）
ST_MARKERS = {
    "worldInfoBefore": "世界书（角色定义前）",
    "worldInfoAfter": "世界书（角色定义后）",
    "charDescription": "角色卡：描述",
    "charPersonality": "角色卡：性格",
    "scenario": "角色卡：场景",
    "personaDescription": "用户人设（Persona）",
    "dialogueExamples": "角色卡：示例对话",
}

MACRO_MAP = {"char": "{{node_name}}", "input": "{{instruction}}"}
MACRO_CONST = {"newline": "\n", "noop": ""}

# 酒馆会在生成里发出的预设级文本字段（A 不导入）：普通生成就会发的非空时警告，只在特定场景发的合并成一条说明。
ST_TEXT_FIELDS = {
    "assistant_prefill": "作为最后一条 assistant 消息预填",
    "new_chat_prompt": "插在聊天记录开头",
}
ST_SCENE_TEXT_FIELDS = {
    "new_group_chat_prompt": "群聊开头",
    "new_example_chat_prompt": "示例对话前",
    "group_nudge_prompt": "群聊末尾",
    "continue_nudge_prompt": "「继续」",
    "impersonation_prompt": "「代写」",
    "assistant_impersonation": "「代写」预填",
    "send_if_empty": "输入为空时",
}
_HANDLED_TOP = {"prompts", "prompt_order", "squash_system_messages"}
_ROLE_RANK = {"assistant": 0, "user": 1, "system": 2}  # 同深度同 order 时的时间顺序
_MACRO_RE = re.compile(r"\{\{(.*?)\}\}", re.S)
_MACRO_KEY_RE = re.compile(r"\s*(//|[A-Za-z_][\w-]*)")


@dataclass
class StImport:
    preset: dict[str, Any]
    order_source: str = ""
    merge_note: str = ""
    skipped_markers: list[dict[str, Any]] = field(default_factory=list)
    macros_mapped: list[dict[str, Any]] = field(default_factory=list)
    macros_unmapped: list[dict[str, Any]] = field(default_factory=list)
    ignored_fields: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        return {"order_source": self.order_source, "merge_note": self.merge_note,
                "skipped_markers": self.skipped_markers, "macros_mapped": self.macros_mapped,
                "macros_unmapped": self.macros_unmapped, "ignored_fields": self.ignored_fields,
                "notes": self.notes, "warnings": self.warnings}


class StImportError(ValueError):
    """源 JSON 不是酒馆 Chat Completion 预设（没有 prompts 列表）。"""


def _pick_order(data: dict[str, Any], prompts: list[dict[str, Any]], out: StImport) -> list[dict[str, Any]]:
    raw = data.get("prompt_order")
    if isinstance(raw, list) and raw and all(isinstance(g, dict) and "order" in g for g in raw):
        groups = [g for g in raw if isinstance(g.get("order"), list)]
        ids = [str(g.get("character_id")) for g in groups]
        chosen = next((g for g in groups if str(g.get("character_id")) == str(ST_DUMMY_CHARACTER_ID)), None)
        if chosen is not None:
            out.order_source = (f"prompt_order 中 character_id {ST_DUMMY_CHARACTER_ID} 的一组（酒馆 Chat Completion "
                                f"全局顺序所用的 id；文件中共有 {', '.join(ids)}）")
        else:
            chosen = max(groups, key=lambda g: len(g["order"]))
            out.order_source = (f"没有 character_id {ST_DUMMY_CHARACTER_ID}，取条目最多的 character_id "
                                f"{chosen.get('character_id')}（文件中共有 {', '.join(ids)}）")
            out.warnings.append(out.order_source)
        return [o for o in chosen["order"] if isinstance(o, dict)]
    if isinstance(raw, list) and raw and all(isinstance(o, dict) and "identifier" in o for o in raw):
        out.order_source = "旧格式平铺的 prompt_order"
        return raw
    out.order_source = "没有 prompt_order：按 prompts 列表顺序，全部启用"
    out.warnings.append(out.order_source)
    return [{"identifier": p.get("identifier"), "enabled": True} for p in prompts]


def _entry_id(identifier: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]", "_", identifier or "")[:64].strip("_") or "entry"
    eid, n = base, 2
    while eid in used:
        suffix = f"_{n}"
        eid, n = base[: 64 - len(suffix)] + suffix, n + 1
    used.add(eid)
    return eid


def _convert_macros(text: str, eid: str, out: StImport) -> str:
    mapped: dict[str, list[Any]] = {}   # 原宏 → [替换说明, 次数]
    unmapped: dict[str, int] = {}

    def sub(m: re.Match[str]) -> str:
        whole, inner = m.group(0), m.group(1)
        km = _MACRO_KEY_RE.match(inner)
        name = inner.strip().lower()
        if km and km.group(1) == "//":
            replacement, label = "", "（删除注释）"
        elif name in MACRO_MAP:
            replacement = label = MACRO_MAP[name]
        elif name in MACRO_CONST:
            replacement, label = MACRO_CONST[name], {"newline": "（换行）", "noop": "（空）"}[name]
        else:
            unmapped[whole] = unmapped.get(whole, 0) + 1
            return whole
        mapped.setdefault(whole, [label, 0])[1] += 1
        return replacement

    result = _MACRO_RE.sub(sub, text)
    for macro, (label, count) in mapped.items():
        out.macros_mapped.append({"entry_id": eid, "macro": macro, "to": label, "count": count})
    for macro, count in unmapped.items():
        out.macros_unmapped.append({"entry_id": eid, "macro": macro, "count": count})
    return result


def convert_st_preset(source: Any, *, preset_id: str, name: str = "", target: str = TARGET_NODE,
                      target_slots: list[dict[str, Any]] | None = None) -> StImport:
    """source：解析后的酒馆预设 JSON。target 非 node 时传入该 target 词表的 slots（按顺序放到 chatHistory 处）。"""
    if not isinstance(source, dict):
        raise StImportError("不是 JSON 对象")
    data = source
    if not isinstance(data.get("prompts"), list) and isinstance(data.get("data"), dict):
        data = data["data"]
        wrapper = "Prompt Manager 导出文件（已解开 data）"
    else:
        wrapper = ""
    prompts = [p for p in data.get("prompts") or [] if isinstance(p, dict)] if isinstance(data.get("prompts"), list) else None
    if prompts is None:
        raise StImportError("没有 prompts 列表：不是酒馆 Chat Completion 预设或 Prompt Manager 导出文件")
    out = StImport(preset={})
    if wrapper:
        out.notes.append(wrapper)
    by_id = {str(p.get("identifier")): p for p in prompts if p.get("identifier")}
    order = _pick_order(data, prompts, out)

    squash = data.get("squash_system_messages")
    merge = squash if isinstance(squash, bool) else False
    out.merge_note = (f"merge_adjacent_roles = {str(merge).lower()}（源 squash_system_messages = "
                      f"{str(squash).lower() if isinstance(squash, bool) else '默认'}；酒馆默认 false）。差异：酒馆只合并相邻、"
                      "无 name 的 system 消息，且也合并聊天记录与注入的 system 消息；A 合并相邻同角色（system / user / "
                      "assistant）的静态条目，槽位打断合并，带 depth 的条目不参与，聊天记录不合并。两边都用一个换行连接。")

    used: set[str] = set()
    pre: list[dict[str, Any]] = []
    post: list[dict[str, Any]] = []
    absolute: list[tuple[int, int, int, int, dict[str, Any]]] = []
    seen_history = False
    ordered = set()
    is_node = target == TARGET_NODE
    for index, item in enumerate(order):
        ident = str(item.get("identifier") or "")
        ordered.add(ident)
        enabled = item.get("enabled", True) is not False
        prompt = by_id.get(ident)
        if ident == HISTORY_MARKER:
            if seen_history:
                continue
            seen_history = True
            if not enabled:
                out.warnings.append("酒馆里 Chat History 被停用（不发聊天记录）；A 的 history 槽位不能停用，已保留为启用")
            continue
        if prompt is None:
            out.warnings.append(f"prompt_order 引用了不存在的条目 {ident!r}，已跳过")
            continue
        if prompt.get("marker") is True or ident in ST_MARKERS:
            out.skipped_markers.append({"identifier": ident, "name": str(prompt.get("name") or ident),
                                        "meaning": ST_MARKERS.get(ident, "酒馆扩展 / 未知标记位"), "enabled": enabled})
            continue
        eid = _entry_id(ident, used)
        role = str(prompt.get("role") or "system")
        if role not in ROLES:
            out.warnings.append(f"条目 {eid} 的 role {role!r} 不合法，改为 system")
            role = "system"
        content = prompt.get("content")
        if content is None:
            content = ""
        if isinstance(content, str):
            content = _convert_macros(content, eid, out)
        entry: dict[str, Any] = {"id": eid, "name": str(prompt.get("name") or ident), "role": role}
        if not enabled:
            entry["enabled"] = False
        entry["content"] = content  # 非字符串原样交给校验报告
        if eid != ident:
            out.notes.append(f"条目 id {ident!r} → {eid!r}（A 的 id 只能是 [A-Za-z0-9_-]{{1,64}}）")
        if isinstance(content, str) and not content.strip():
            out.notes.append(f"条目 {eid}（{entry['name']}）内容为空：两边都不发送，保留以便填写")
        trigger = prompt.get("injection_trigger")
        if isinstance(trigger, list) and trigger:
            out.warnings.append(f"条目 {eid} 只在酒馆的生成类型 {trigger} 时发送（injection_trigger）；A 没有生成类型，总是发送")
        if prompt.get("forbid_overrides"):
            out.notes.append(f"条目 {eid} 的 forbid_overrides（禁止角色卡覆盖）在 A 无意义，已忽略")
        if int(prompt.get("injection_position") or 0) == 1:
            depth = prompt.get("injection_depth", ST_DEFAULT_DEPTH)
            depth = depth if isinstance(depth, int) and not isinstance(depth, bool) and depth >= 0 else ST_DEFAULT_DEPTH
            order_no = prompt.get("injection_order", ST_DEFAULT_ORDER)
            order_no = order_no if isinstance(order_no, (int, float)) and not isinstance(order_no, bool) else ST_DEFAULT_ORDER
            if is_node:
                entry["depth"] = depth
            else:
                out.warnings.append(f"条目 {eid} 在酒馆是深度 {depth} 的注入；target {target} 没有聊天记录，"
                                    "已作为普通条目放在末尾")
            absolute.append((-depth, int(order_no), _ROLE_RANK.get(role, 2), index, entry))
            continue
        (post if seen_history else pre).append(entry)

    # 同深度：order 小的先、assistant → user → system、再按 prompt_order 顺序（与酒馆的时间顺序一致）
    absolute.sort(key=lambda t: t[:4])
    groups: dict[tuple[int, int, int], list[str]] = {}
    for d, o, r, _i, e in absolute:
        if e.get("enabled", True) and isinstance(e.get("content"), str) and e["content"].strip():
            groups.setdefault((d, o, r), []).append(e["id"])
    for (d, o, _r), ids in groups.items():
        if len(ids) > 1 and is_node:
            out.notes.append(f"条目 {', '.join(ids)}：酒馆把同深度 {-d}、同 order {o}、同角色的注入用换行合成一条消息；"
                             "A 中各自成一条（相邻，顺序相同）")
    if absolute and is_node:
        out.notes.append("绝对位置（injection_position = 1）的条目已放在 history 之后并带 depth："
                         "A 从整个消息列表末尾倒数（含本轮输入与 history 后条目），酒馆只在聊天记录里倒数")
    if not seen_history:
        out.warnings.append("prompt_order 里没有 Chat History：酒馆不发聊天记录；A 需要 history 槽位，已放在末尾")

    entries: list[dict[str, Any]] = list(pre)
    if is_node:
        entries.append({"slot": SLOT_HISTORY})
    else:
        for spec in target_slots or []:
            slot: dict[str, Any] = {"slot": spec["slot"]}
            parts = spec.get("parts") or []
            if parts:
                slot["fragments"] = {p["key"]: p.get("default") for p in parts}
            entries.append(slot)
        if target_slots:
            out.notes.append(f"target {target} 的槽位（{' → '.join(s['slot'] for s in target_slots)}）放在原 Chat History 处，"
                             "片段位用默认片段")
    entries += post
    entries += [e for *_k, e in absolute]

    unused = [str(p.get("identifier")) for p in prompts
              if p.get("identifier") and str(p.get("identifier")) not in ordered and not p.get("marker")]
    if unused:
        out.notes.append(f"未出现在所选 prompt_order 中的条目不导入（酒馆也不发送）：{', '.join(unused)}")
    out.ignored_fields = sorted(k for k in data if k not in _HANDLED_TOP)
    for key, meaning in ST_TEXT_FIELDS.items():
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            out.warnings.append(f"预设字段 {key}（酒馆{meaning}）非空，A 不导入：{value.strip()[:80]}")
    scene = [f"{key}（{meaning}）" for key, meaning in ST_SCENE_TEXT_FIELDS.items()
             if isinstance(data.get(key), str) and data[key].strip()]
    if scene:
        out.notes.append("酒馆只在特定场景发送的文本字段未导入：" + "、".join(scene))

    preset: dict[str, Any] = {"id": preset_id, "name": name or preset_id}
    if target != TARGET_NODE:
        preset["target"] = target
    preset["merge_adjacent_roles"] = merge
    preset["entries"] = entries
    out.preset = preset
    return out


__all__ = ["HISTORY_MARKER", "MACRO_CONST", "MACRO_MAP", "ST_DUMMY_CHARACTER_ID", "ST_MARKERS", "StImport",
           "StImportError", "convert_st_preset"]
