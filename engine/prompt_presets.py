"""Prompt presets: the single source of node system prompts.

A preset is ``config/prompts/<id>.yaml`` (private, written by the UI) falling back
to ``<id>.example.yaml`` (shipped template) via clonoth_runtime.local_or_template;
a plugin-declared preset (engine/faces/prompts.py) wins over both. A node binds
to a preset with ``preset: <id>``; omitted means the preset with the node's id.

Entries are either text entries (``content`` or ``fragment``; each enabled one
becomes its own message, adjacent same-role entries are never merged) or slots
whose body the runtime supplies (``history``, ``section:<name>``). Fragments live
in ``config/prompts/fragments/<name>.md`` (``.example.md`` fallback).

This module is the only parser/validator: engine assembly (engine/prompt.py),
scripts/doctor.py and scripts/migrate_prompts_to_presets.py all call it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clonoth_runtime import example_template_path, load_yaml_dict, local_or_template

from engine.faces.prompts import declared_preset, declared_preset_path

logger = logging.getLogger(__name__)

TARGETS = ("node",)
ROLES = ("system", "user", "assistant")
SCOPES = ("static", "dynamic")
SLOT_HISTORY = "history"
SECTION_SLOT_PREFIX = "section:"
PRESET_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")
ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FRAGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*$")
_ENTRY_KEYS = {"id", "name", "role", "enabled", "content", "fragment", "depth", "scope"}
_SLOT_KEYS = {"slot", "enabled"}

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

    @property
    def is_slot(self) -> bool:
        return bool(self.slot)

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


def prompts_dir(root: Path) -> Path:
    return Path(root) / "config" / "prompts"


def preset_path(root: Path, preset_id: str) -> Path:
    """The private preset file for one id (the UI writes here; template is its .example sibling)."""
    return prompts_dir(root) / f"{preset_id}.yaml"


def fragment_path(root: Path, name: str) -> Path:
    """The private fragment file for one name (template is its .example sibling)."""
    return prompts_dir(root) / "fragments" / f"{name}.md"


def _parse_entry(raw: Any, where: str) -> PresetEntry:
    if not isinstance(raw, dict):
        raise PresetError(f"{where}：条目必须是映射")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PresetError(f"{where}：enabled 必须是 true/false")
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
    target = str(data.get("target") or "node").strip()
    if target not in TARGETS:
        raise PresetError(f"{where}：未知 target {target!r}")
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise PresetError(f"{where}：entries 必须是列表")
    entries = tuple(_parse_entry(raw, f"{where} entries[{i}]") for i, raw in enumerate(raw_entries))
    ids = [e.id for e in entries if not e.is_slot]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise PresetError(f"{where}：条目 id 重复 {dup}")
    history = [i for i, e in enumerate(entries) if e.slot == SLOT_HISTORY]
    if len(history) != 1:
        raise PresetError(f"{where}：slot: history 必须且只能出现一次")
    sections = [e.section for e in entries if e.section]
    if len(sections) != len(set(sections)):
        raise PresetError(f"{where}：同一 section 槽位重复")
    for i, e in enumerate(entries):
        if e.section and i > history[0]:
            raise PresetError(f"{where}：section 槽位 {e.slot} 只能放在 history 之前")
    return Preset(id=pid, name=str(data.get("name") or pid).strip(), target=target, entries=entries, source=source)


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
