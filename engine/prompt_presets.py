"""Prompt presets: the single source of node system prompts.

A preset is ``config/prompts/<id>.yaml`` (private, written by the UI) falling back
to ``<id>.example.yaml`` (shipped template) via clonoth_runtime.local_or_template;
a plugin-declared preset (engine/faces/prompts.py) wins over both. A node binds
to a preset with ``preset: <id>``; omitted means the preset with the node's id.

Entries are either text entries (``content`` or ``fragment``; adjacent same-role
static entries merge per the preset's ``merge_adjacent_roles``, see
engine.prompt.merge_entry_texts) or slots whose body the runtime supplies.
Fragments live in ``config/prompts/fragments/<name>.md`` (``.example.md`` fallback).

Targets: ``node`` (engine nodes; slots ``history`` / ``section:<name>``) is built
in. Plugins register other targets through engine/faces/prompts.py; their spec
names a fixed, ordered list of slots that must each appear exactly once and
cannot be disabled, and each slot may carry fragment *parts* (``fragments:
{part: name | null}``) for the user-written text the plugin places inside that
slot. Text entries of a registered target are static only (no depth/dynamic).

This module is the only parser/validator: engine assembly (engine/prompt.py),
scripts/doctor.py and the migration scripts all call it.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from clonoth_runtime import example_template_path, load_yaml_dict, local_or_template

from engine.faces.prompts import declared_preset, declared_preset_path, declared_target, iter_declared_presets, iter_declared_targets

logger = logging.getLogger(__name__)

TARGET_NODE = "node"
ROLES = ("system", "user", "assistant")
SCOPES = ("static", "dynamic")
SLOT_HISTORY = "history"
SECTION_SLOT_PREFIX = "section:"
PRESET_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")
ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FRAGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*$")
_ENTRY_KEYS = {"id", "name", "role", "enabled", "content", "fragment", "depth", "scope"}
_SLOT_KEYS = {"slot", "enabled"}
_TARGET_SLOT_KEYS = {"slot", "enabled", "fragments"}

MIGRATE_HINT = "运行 python scripts/migrate_prompts_to_presets.py 迁移（见 docs/configuration.md「提示词预设」）"


class PresetError(ValueError):
    """A preset or fragment is missing or invalid."""


@dataclass(frozen=True)
class PresetEntry:
    id: str = ""
    name: str = ""
    role: str = "system"
    enabled: bool = True
    content: str | None = None
    fragment: str | None = None
    depth: int | None = None
    scope: str = "static"
    slot: str = ""
    # 注册 target 的槽位携带的片段：((part, 片段名或 None=停用), ...)，顺序同 target 声明。
    parts: tuple[tuple[str, str | None], ...] = ()

    @property
    def is_slot(self) -> bool:
        return bool(self.slot)

    def part(self, key: str) -> str | None:
        return dict(self.parts).get(key)

    @property
    def section(self) -> str:
        return self.slot[len(SECTION_SLOT_PREFIX):] if self.slot.startswith(SECTION_SLOT_PREFIX) else ""


@dataclass(frozen=True)
class Preset:
    id: str
    name: str
    target: str
    entries: tuple[PresetEntry, ...]
    source: str = ""
    # 相邻同角色条目合并为一条消息（规则见 engine.prompt.merge_entry_texts）；缺省 true。
    merge_adjacent_roles: bool = True

    def fragment_names(self) -> list[str]:
        """本预设引用的全部片段名（文本条目 + 槽位片段），按出现顺序去重。"""
        names: list[str] = []
        for e in self.entries:
            names.extend([e.fragment] if e.fragment else [n for _k, n in e.parts if n])
        return list(dict.fromkeys(names))


def target_spec(name: str) -> dict[str, Any] | None:
    """target 的词表（JSON 可序列化，给编辑器与校验共用）；未知 target 为 None。"""
    if name == TARGET_NODE:
        return TARGET_SPECS[TARGET_NODE]
    row = declared_target(name)
    return row["spec"] if row is not None else None


def iter_target_specs() -> dict[str, dict[str, Any]]:
    return {TARGET_NODE: TARGET_SPECS[TARGET_NODE], **{name: row["spec"] for name, row in iter_declared_targets()}}


def node_target(node_id: str) -> str:
    """节点应绑定的预设 target：注册 target 在 spec.nodes 里认领的节点用它，其余是 node。"""
    for name, row in iter_declared_targets():
        if node_id in (row["spec"].get("nodes") or ()):
            return name
    return TARGET_NODE


def missing_placeholders(preset: Preset, read_text: Any) -> list[str]:
    """注册 target 的槽位片段声明了必需占位符（spec slots[].parts[].placeholders）时，
    逐个检查引用片段的原文；read_text(name) -> str | None（None = 读不到，跳过）。返回问题描述列表。"""
    spec = target_spec(preset.target) or {}
    problems: list[str] = []
    for slot in spec.get("slots") or ():
        entry = next((e for e in preset.entries if e.slot == slot["slot"]), None)
        for part in slot.get("parts") or ():
            name = entry.part(part["key"]) if entry is not None else None
            need = list(part.get("placeholders") or ())
            if not name or not need:
                continue
            text = read_text(name)
            if text is None:
                continue
            lack = [p for p in need if p not in text]
            if lack:
                problems.append(f"片段 {name}（{slot['label']} · {part['label']}）缺少必需占位符：{', '.join(lack)}")
    return problems

def prompts_dir(root: Path) -> Path:
    return Path(root) / "config" / "prompts"


def preset_path(root: Path, preset_id: str) -> Path:
    """The private preset file for one id (the UI writes here; template is its .example sibling)."""
    return prompts_dir(root) / f"{preset_id}.yaml"


def fragment_path(root: Path, name: str) -> Path:
    """The private fragment file for one name (template is its .example sibling)."""
    return prompts_dir(root) / "fragments" / f"{name}.md"


def _parse_parts(raw: Any, slot_spec: dict[str, Any], where: str) -> tuple[tuple[str, str | None], ...]:
    declared = list(slot_spec.get("parts") or ())
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PresetError(f"{where}：fragments 必须是映射（part: 片段名）")
    keys = [p["key"] for p in declared]
    unknown = sorted(set(raw) - set(keys))
    if unknown:
        raise PresetError(f"{where}：槽位 {slot_spec['slot']} 没有片段位 {unknown}（可用 {keys}）")
    out: list[tuple[str, str | None]] = []
    for part in declared:
        key = part["key"]
        if key not in raw:
            raise PresetError(f"{where}：槽位 {slot_spec['slot']} 缺少片段位 {key}（停用写 null）")
        value = raw[key]
        if value is None:
            if not part.get("optional"):
                raise PresetError(f"{where}：片段位 {slot_spec['slot']}.{key} 必填，不能停用")
            out.append((key, None))
            continue
        name = str(value).strip()
        if not isinstance(value, str) or not FRAGMENT_RE.match(name):
            raise PresetError(f"{where}：片段位 {slot_spec['slot']}.{key} 的片段名 {value!r} 不合法")
        out.append((key, name))
    return tuple(out)


def _parse_entry(raw: Any, where: str, slots: dict[str, dict[str, Any]] | None = None) -> PresetEntry:
    """slots: 注册 target 的槽位声明（slot → spec）；None = node target。"""
    if not isinstance(raw, dict):
        raise PresetError(f"{where}：条目必须是映射")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PresetError(f"{where}：enabled 必须是 true/false")
    if "slot" in raw and slots is not None:
        unknown = set(raw) - _TARGET_SLOT_KEYS
        if unknown:
            raise PresetError(f"{where}：槽位条目不支持字段 {sorted(unknown)}")
        slot = str(raw.get("slot") or "").strip()
        if slot not in slots:
            raise PresetError(f"{where}：未知槽位 {slot!r}（可用 {', '.join(slots)}）")
        if not enabled:
            raise PresetError(f"{where}：槽位 {slot} 不能停用")
        return PresetEntry(slot=slot, enabled=True, parts=_parse_parts(raw.get("fragments"), slots[slot], where))
    if "slot" in raw:
        unknown = set(raw) - _SLOT_KEYS
        if unknown:
            raise PresetError(f"{where}：槽位条目不支持字段 {sorted(unknown)}")
        slot = str(raw.get("slot") or "").strip()
        if slot != SLOT_HISTORY and not (slot.startswith(SECTION_SLOT_PREFIX) and slot[len(SECTION_SLOT_PREFIX):].strip()):
            raise PresetError(f"{where}：未知槽位 {slot!r}（可用 history、section:<name>）")
        if not enabled:
            raise PresetError(f"{where}：槽位 {slot} 不能停用")
        return PresetEntry(slot=slot, enabled=True)
    unknown = set(raw) - _ENTRY_KEYS
    if unknown:
        raise PresetError(f"{where}：文本条目不支持字段 {sorted(unknown)}")
    eid = str(raw.get("id") or "").strip()
    if not ENTRY_ID_RE.match(eid):
        raise PresetError(f"{where}：条目 id {eid!r} 不合法（[A-Za-z0-9_-]{{1,64}}）")
    role = str(raw.get("role") or "system").strip()
    if role not in ROLES:
        raise PresetError(f"{where}（{eid}）：role 必须是 {'/'.join(ROLES)}")
    has_content, has_fragment = "content" in raw, "fragment" in raw
    if has_content == has_fragment:
        raise PresetError(f"{where}（{eid}）：content 与 fragment 必须二选一")
    content = fragment = None
    if has_content:
        if not isinstance(raw["content"], str):
            raise PresetError(f"{where}（{eid}）：content 必须是字符串")
        content = raw["content"]
    else:
        fragment = str(raw.get("fragment") or "").strip()
        if not FRAGMENT_RE.match(fragment):
            raise PresetError(f"{where}（{eid}）：片段名 {fragment!r} 不合法")
    scope = str(raw.get("scope") or "static").strip()
    if scope not in SCOPES:
        raise PresetError(f"{where}（{eid}）：scope 必须是 static/dynamic")
    depth = raw.get("depth")
    if depth is not None:
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
            raise PresetError(f"{where}（{eid}）：depth 必须是非负整数")
        if scope == "dynamic":
            raise PresetError(f"{where}（{eid}）：动态条目不能设 depth")
    if slots is not None and (scope != "static" or depth is not None):
        raise PresetError(f"{where}（{eid}）：该 target 只支持静态条目（不能设 scope: dynamic 或 depth）")
    return PresetEntry(id=eid, name=str(raw.get("name") or eid).strip(), role=role, enabled=enabled,
                       content=content, fragment=fragment, depth=depth, scope=scope)


def parse_preset(data: Any, *, preset_id: str, source: str = "") -> Preset:
    """Validate one preset mapping; raises PresetError with the first problem found."""
    where = source or f"预设 {preset_id}"
    if not isinstance(data, dict):
        raise PresetError(f"{where}：不是 YAML 映射")
    pid = str(data.get("id") or preset_id).strip()
    if pid != preset_id:
        raise PresetError(f"{where}：id {pid!r} 与文件/引用 id {preset_id!r} 不一致")
    target = str(data.get("target") or TARGET_NODE).strip()
    spec = target_spec(target)
    if spec is None:
        raise PresetError(f"{where}：未知 target {target!r}（注册它的插件未加载？）")
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise PresetError(f"{where}：entries 必须是列表")
    merge = data.get("merge_adjacent_roles", True)
    if not isinstance(merge, bool):
        raise PresetError(f"{where}：merge_adjacent_roles 必须是 true/false")
    slots = None if target == TARGET_NODE else {s["slot"]: s for s in spec.get("slots") or ()}
    entries = tuple(_parse_entry(raw, f"{where} entries[{i}]", slots) for i, raw in enumerate(raw_entries))
    ids = [e.id for e in entries if not e.is_slot]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise PresetError(f"{where}：条目 id 重复 {dup}")
    if slots is not None:
        placed = [e.slot for e in entries if e.is_slot]
        if placed != list(slots):
            raise PresetError(f"{where}：槽位必须各出现一次且按 {' → '.join(slots)} 的顺序（现为 {placed}）")
        return Preset(id=pid, name=str(data.get("name") or pid).strip(), target=target, entries=entries,
                      source=source, merge_adjacent_roles=merge)
    history = [i for i, e in enumerate(entries) if e.slot == SLOT_HISTORY]
    if len(history) != 1:
        raise PresetError(f"{where}：slot: history 必须且只能出现一次")
    sections = [e.section for e in entries if e.section]
    if len(sections) != len(set(sections)):
        raise PresetError(f"{where}：同一 section 槽位重复")
    for i, e in enumerate(entries):
        if e.section and i > history[0]:
            raise PresetError(f"{where}：section 槽位 {e.slot} 只能放在 history 之前")
    return Preset(id=pid, name=str(data.get("name") or pid).strip(), target=target, entries=entries, source=source,
                  merge_adjacent_roles=merge)


def load_preset(root: Path, preset_id: str) -> Preset:
    """Plugin declaration > config/prompts/<id>.yaml > <id>.example.yaml."""
    pid = (preset_id or "").strip()
    if not PRESET_ID_RE.match(pid):
        raise PresetError(f"预设 id {pid!r} 不合法")
    decl = declared_preset(pid)
    if decl is not None:
        return parse_preset(decl, preset_id=pid, source=declared_preset_path(pid) or f"插件预设 {pid}")
    requested = preset_path(root, pid)
    found = local_or_template(requested)
    if found is None:
        raise PresetError(f"预设 {pid} 不存在：{requested} 与模板 {example_template_path(requested)} 都没有")
    data = load_yaml_dict(found)
    if not data:
        raise PresetError(f"{found}：无法解析或为空")
    return parse_preset(data, preset_id=pid, source=str(found))


@dataclass(frozen=True)
class FragmentResolution:
    name: str
    requested: Path
    path: Path

    @property
    def from_template(self) -> bool:
        return self.path != self.requested


def resolve_fragment(root: Path, name: str) -> FragmentResolution:
    if not FRAGMENT_RE.match(name or ""):
        raise PresetError(f"片段名 {name!r} 不合法")
    requested = fragment_path(root, name)
    found = local_or_template(requested)
    if found is None:
        raise PresetError(f"片段 {name} 不存在：{requested} 与模板 {example_template_path(requested)} 都没有")
    return FragmentResolution(name, requested, found)


# ---------------------------------------------------------------------------
# 管理面（supervisor/routes/prompts.py）用的只读查询：来源、内容指纹、枚举与引用关系。
# 与引擎加载同一套优先级（插件声明 > 私有 > 模板），所以界面看到的就是引擎会用的。
# ---------------------------------------------------------------------------


def revision_of(text: str | None) -> str:
    """内容指纹；文件不存在为 ""（写入时 revision="" 表示“期望尚不存在”）。"""
    return "" if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def dump_preset(data: dict[str, Any]) -> str:
    """结构化预设 → YAML 原文（多行文本用 | 块，键序保持）。"""
    class _Dumper(yaml.SafeDumper):
        pass

    def _str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
        style = "|" if "\n" in value else None
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)

    _Dumper.add_representer(str, _str)
    return yaml.dump(data, Dumper=_Dumper, allow_unicode=True, sort_keys=False, width=100000)


@dataclass(frozen=True)
class SourceInfo:
    """一个预设或片段当前生效的来源。kind: plugin | private | template | missing。"""

    kind: str
    path: str
    text: str | None
    has_template: bool
    has_private: bool
    owner: str = ""

    @property
    def revision(self) -> str:
        return revision_of(self.text)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def preset_source(root: Path, preset_id: str) -> SourceInfo:
    requested = preset_path(root, preset_id)
    template = example_template_path(requested)
    has_private, has_template = requested.is_file(), template.is_file()
    for row in iter_declared_presets():
        if row["id"] == preset_id:
            text = _read(Path(row["path"])) if row["path"] else None
            return SourceInfo("plugin", row["path"], text if text is not None else dump_preset(row["data"]),
                              has_template, has_private, owner=row["owner"])
    if has_private:
        return SourceInfo("private", str(requested), _read(requested), has_template, True)
    if has_template:
        return SourceInfo("template", str(template), _read(template), True, False)
    return SourceInfo("missing", str(requested), None, False, False)


def fragment_source(root: Path, name: str) -> SourceInfo:
    if not FRAGMENT_RE.match(name or ""):
        raise PresetError(f"片段名 {name!r} 不合法")
    requested = fragment_path(root, name)
    template = example_template_path(requested)
    has_private, has_template = requested.is_file(), template.is_file()
    if has_private:
        return SourceInfo("private", str(requested), _read(requested), has_template, True)
    if has_template:
        return SourceInfo("template", str(template), _read(template), True, False)
    return SourceInfo("missing", str(requested), None, False, False)


def iter_preset_ids(root: Path) -> list[str]:
    """插件声明 + config/prompts/ 下的私有与模板文件（不含 fragments/），按 id 排序去重。"""
    ids = {row["id"] for row in iter_declared_presets()}
    base = prompts_dir(root)
    if base.is_dir():
        for f in base.glob("*.yaml"):
            pid = f.name[: -len(".yaml")].removesuffix(".example")
            if PRESET_ID_RE.match(pid):
                ids.add(pid)
    return sorted(ids)


def iter_fragment_names(root: Path) -> list[str]:
    base = prompts_dir(root) / "fragments"
    names: set[str] = set()
    if base.is_dir():
        for f in base.rglob("*.md"):
            rel = f.relative_to(base).as_posix()[: -len(".md")].removesuffix(".example")
            if FRAGMENT_RE.match(rel):
                names.add(rel)
    return sorted(names)


def fragment_references(root: Path) -> dict[str, list[str]]:
    """片段名 → 引用它的预设 id（只统计能解析的预设）。"""
    refs: dict[str, list[str]] = {}
    for pid in iter_preset_ids(root):
        try:
            preset = load_preset(root, pid)
        except PresetError:
            continue
        for name in preset.fragment_names():
            refs.setdefault(name, []).append(pid)
    return refs


# target 的槽位词表与约束（与 parse_preset 的校验同源，给编辑器用）。
TARGET_SPECS: dict[str, dict[str, Any]] = {
    "node": {
        "label": "引擎节点",
        "roles": list(ROLES),
        "scopes": list(SCOPES),
        "slots": [
            {"slot": SLOT_HISTORY, "label": "会话历史", "required": True, "max": 1, "can_disable": False},
            {"slot": SECTION_SLOT_PREFIX + "<name>", "label": "静态 section", "required": False, "max": 1,
             "can_disable": False, "before": SLOT_HISTORY},
        ],
        "implicit": [
            {"slot": "turn", "label": "本轮输入 + Dynamic", "after": SLOT_HISTORY,
             "note": "固定紧跟 history，不存入文件；dynamic 条目与 dynamic section 放在这里"},
            {"slot": "section:*", "label": "未放置的静态 section", "before": SLOT_HISTORY,
             "note": "按 order 排在 history 前（自动位置）"},
        ],
        "preset_fields": [
            {"key": "merge_adjacent_roles", "label": "合并相邻同角色条目", "type": "bool", "default": True,
             "note": "相邻（中间没有槽位）、同角色的静态条目合并为一条消息，原文以一个换行连接；"
                     "dynamic 条目与 history 后带 depth 的条目不参与也不打断合并"},
        ],
        "entry": {
            "id_pattern": ENTRY_ID_RE.pattern,
            "fields": ["id", "name", "role", "enabled", "content|fragment", "depth", "scope"],
            "rules": ["content 与 fragment 二选一", "depth 为非负整数，只用于 history 之后的静态条目",
                      "scope: dynamic 的条目不能设 depth"],
        },
    },
}


_logged_templates: set[str] = set()


def read_fragment(root: Path, name: str) -> tuple[FragmentResolution, str]:
    res = resolve_fragment(root, name)
    try:
        text = res.path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PresetError(f"读取片段 {res.path} 失败：{exc}") from exc
    if res.from_template and str(res.requested) not in _logged_templates:
        _logged_templates.add(str(res.requested))
        logger.info("片段 %s 没有私有文件 %s，使用模板 %s", name, res.requested, res.path)
    return res, text
