from __future__ import annotations

import logging

# [AutoC 2026-08-28] supervisor 端点路由所需。engine 进程同样可导入（与 mcp
# 插件一致），routes face 缺席时不注册任何端点。关键约束：本文件启用
# from __future__ import annotations，全部注解是字符串，FastAPI 在模块
# globals 中解析——Request 与 payload 模型必须 import/定义在模块层。此前
# 它们在 _register_admin_routes 函数体内，注解解析失败，request/payload 被
# 当作必填 query 参数，所有端点 422。
from fastapi import APIRouter, Request
from pydantic import BaseModel


class RawContent(BaseModel):
    content: str


class CreatePayload(BaseModel):
    id: str
    content: str


class SkillPinsPayload(BaseModel):
    session_id: str
    pinned: list[str] = []
import hashlib
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from clonoth_fs import atomic_write_json, atomic_write_text, atomic_write_yaml
from clonoth_runtime import get_int, load_yaml_dict, local_or_template
from engine.node import Node
from engine.conversation_store import is_dynamic_context
from engine.faces.prompt_sections import content_sha1
from engine.inference.message_assembly import (
    collect_active_injected_hashes,
    collect_summarized_injected_hashes,
    conversational_history,
)
from toolbox._common import request_guard, resolve_under_allowed_roots
from toolbox.builtins import SKILL_NAME_RE
from toolbox.context import ToolContext

logger = logging.getLogger(__name__)


# Why: skill and memory injection are now declarative prompt sections instead
# of a before_prompt_build rebuild handler. How: PLUGIN_META declares no hook
# points; the handler class registers its sections on the prompt_sections face
# at construction. Purpose: the plugin contributes content; the core assembles.
PLUGIN_META = {
    "handler_class": "KnowledgeInjector",
    "hook_points": [
        # [AutoC 2026-08-28] Dream memory router: redirect save_memory/delete_memory
        # writes from system.dream to the original source node directory.
        ("before_tool_call", "_dream_route"),
    ],
    "priority": 50,
    "wants_context": True,
    "description": "知识与记忆插件：skill/memory 声明式 prompt section 注入、六个 CRUD 元工具（engine）、skills admin/config 端点与设置面板（supervisor）",
    "author": "core",
    "web": {
        "panels": [
            {
                "id": "settings",
                "slot": "settings",
                "order": 30,
                "title": "技能",
                "icon": "menu_book",
                "entry": "/v1/plugins/knowledge_inject/web/",
            },
            {
                "id": "memory",
                "slot": "settings",
                "order": 40,
                "title": "记忆",
                "icon": "psychology",
                "entry": "/v1/plugins/knowledge_inject/web/memory.html",
            }
        ],
        "slots": [
            {
                # 输入框上方：当前工作区的 skill 挂载 chip，点击展开管理浮层。
                "slot_id": "knowledge.skill_pins",
                "slot": "input_above",
                "priority": 30,
                "mode": "append",
                "script": {"file": "web/skill_pins.js"},
            },
        ],
    },
    # Why: the six skill and memory CRUD tools now belong to the knowledge
    # plugin rather than toolbox.registry.py. How: the concrete declarations are
    # attached after their functions are defined below. Purpose: keep one source
    # of truth for knowledge behavior and tool registration metadata.
    "tools": [],
}



# ---------------------------------------------------------------------------
#  Keyword matching
# ---------------------------------------------------------------------------

_GENERIC_STOP_KEYWORDS = {
    "入口", "换行", "事件", "预设", "安装", "继续", "部署", "日志", "路由", "分离",
    "测试", "接口", "配置", "问题", "报错", "设置", "消息", "代码", "文件", "目录",
    "系统", "服务", "功能", "模块", "参数", "返回", "请求", "响应", "状态", "结果",
    "数据", "格式", "内容", "列表", "默认", "当前", "历史", "上下文", "指令", "回复", "时间",
}

_ASCII_STOP_KEYWORDS = {
    "in", "on", "at", "to", "by", "or", "is", "it", "be", "as", "do", "go",
    "no", "so", "up", "if", "my", "me", "we", "he", "us", "an", "of", "id",
    "ok", "ip", "os", "ui", "io", "db", "js", "py", "ts", "sh", "fs",
}

def _ascii_boundary_pattern(term: str) -> str:
    esc = re.escape(term.lower())
    if re.fullmatch(r"[a-zA-Z0-9_]+", term):
        return rf"(?<![a-z0-9_]){esc}(?![a-z0-9_])"
    return esc


# 关键词别名表是部署方的领域词汇，不写在代码里：config/knowledge_aliases.yaml（私有，不入库），
# 缺失时用入库模板 config/knowledge_aliases.example.yaml（格式见模板注释）。
ALIASES_CONFIG = Path("config") / "knowledge_aliases.yaml"


@dataclass(frozen=True)
class KeywordAliases:
    """别名组（同组叫法互相等价、合并为一个概念）与佐证词（多概念共现过滤的辅助词）。"""

    patterns: dict[str, re.Pattern[str]] = field(default_factory=dict)
    term_group: dict[str, str] = field(default_factory=dict)
    corroborate: tuple[str, ...] = ()

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> "KeywordAliases":
        raw = raw if isinstance(raw, dict) else {}
        groups_raw = raw.get("groups") if isinstance(raw.get("groups"), dict) else {}
        groups = {
            str(name): terms
            for name, items in groups_raw.items()
            if (terms := [str(t).strip() for t in (items or []) if str(t).strip()])
        }
        corroborate = raw.get("corroborate") if isinstance(raw.get("corroborate"), list) else []
        return cls(
            patterns={
                name: re.compile(
                    "|".join(_ascii_boundary_pattern(t) for t in sorted(terms, key=len, reverse=True)),
                    re.IGNORECASE,
                )
                for name, terms in groups.items()
            },
            term_group={t.lower(): name for name, terms in groups.items() for t in terms},
            corroborate=tuple(str(t).strip().lower() for t in corroborate if str(t).strip()),
        )

    def group_of(self, raw_kw: str) -> str | None:
        return self.term_group.get(raw_kw.lower().strip())


_aliases_cache: dict[Path, tuple[int, KeywordAliases]] = {}


def load_keyword_aliases(workspace_root: Path) -> KeywordAliases:
    """本地 config/knowledge_aliases.yaml 优先、缺失用模板；都没有则没有别名。按 mtime 缓存。"""
    path = local_or_template(Path(workspace_root) / ALIASES_CONFIG)
    if path is None:
        return KeywordAliases()
    mtime = path.stat().st_mtime_ns
    cached = _aliases_cache.get(path)
    if cached is None or cached[0] != mtime:
        cached = (mtime, KeywordAliases.parse(load_yaml_dict(path)))
        _aliases_cache[path] = cached
    return cached[1]


_ID_BOILERPLATE_TOKENS = {
    "and", "the", "for", "with", "from", "into", "over", "under", "via",
    "fix", "fixes", "setup", "spec", "rule", "rules", "note", "notes", "user",
    "default", "project", "projects", "channel", "channels", "model", "models",
    "system", "prompt", "prompts", "guide", "workflow", "config", "update",
    "status", "check", "test", "plan", "mode", "only", "full", "pure", "new",
    "old", "raw", "api", "bot", "web", "app", "cli", "sdk", "doc", "docs",
}


def _extract_compound_subtokens(
    entry_id: str, keywords: list[str], aliases: KeywordAliases,
) -> list[tuple[str, re.Pattern[str]]]:
    """Extract atomic ASCII/alphanumeric technical sub-tokens from snake_case id and compound keywords."""
    seen: set[str] = {k.lower().strip() for k in keywords}
    tokens: list[tuple[str, re.Pattern[str]]] = []
    sources = [entry_id, *[k for k in keywords if not k.startswith("/")]]
    for src in sources:
        for raw_tok in re.findall(r"[A-Za-z][A-Za-z0-9]*|\d+[A-Za-z]+", src):
            tok = raw_tok.lower()
            if len(tok) < 2 or tok in seen or tok in _ASCII_STOP_KEYWORDS or tok in _ID_BOILERPLATE_TOKENS:
                continue
            if len(tok) == 2 and tok not in aliases.term_group:
                continue
            if re.fullmatch(r"v\d+", tok):
                continue
            seen.add(tok)
            group = aliases.group_of(tok)
            pat = (
                aliases.patterns[group]
                if group
                else re.compile(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", re.IGNORECASE)
            )
            tag = f"group:{group}" if group else f"sub:{tok}"
            tokens.append((tag, pat))
    return tokens


def is_valid_keyword(kw: str, aliases: KeywordAliases) -> bool:
    """Reject broad literal triggers while preserving explicit regex and domain slang."""
    kw = kw.strip()
    if not kw:
        return False
    if kw.startswith("/") and kw.rfind("/") > 0:
        return bool(kw[1:kw.rfind("/")])
    if re.fullmatch(r"[\d\W_]+", kw):
        return False
    kw_low = kw.lower()
    if kw_low in aliases.term_group:
        return True
    if kw.isascii():
        if len(kw) <= 1 or kw_low in _ASCII_STOP_KEYWORDS:
            return False
        return True
    return kw not in _GENERIC_STOP_KEYWORDS


def compile_keyword(kw: str, aliases: KeywordAliases) -> re.Pattern[str] | str:
    """Compile a skill or memory keyword entry with alias expansion and short-ASCII boundaries."""
    kw = (kw or "").strip()
    if not is_valid_keyword(kw, aliases):
        return ""
    if kw.startswith("/"):
        last_slash = kw.rfind("/")
        if last_slash > 0:
            pattern = kw[1:last_slash]
            alias_group = aliases.group_of(pattern)
            if alias_group and not re.search(r"[\\.*+?^$|{}\[\]()]", pattern):
                return aliases.patterns[alias_group]
            flags_str = kw[last_slash + 1:]
            flags = 0
            if "i" in flags_str:
                flags |= re.IGNORECASE
            if "s" in flags_str:
                flags |= re.DOTALL
            if "m" in flags_str:
                flags |= re.MULTILINE
            try:
                return re.compile(pattern, flags)
            except re.error:
                pass
    alias_group = aliases.group_of(kw)
    if alias_group:
        return aliases.patterns[alias_group]
    if re.fullmatch(r"[a-zA-Z0-9_]+", kw):
        return re.compile(_ascii_boundary_pattern(kw), re.IGNORECASE)
    return kw.lower()


def match_keywords(compiled: list[re.Pattern[str] | str], text: str) -> bool:
    """Return True when any compiled keyword matches text."""
    # Why: both skill and memory entries use the same activation semantics. How:
    # run regex entries against original text and literal entries against lowered
    # text, matching the old helper exactly. Purpose: prevent behavior drift while
    # the duplicated matcher files are removed.
    if not compiled or not text:
        return False
    text_lower = text.lower()
    for kw in compiled:
        if not kw:
            continue
        if isinstance(kw, re.Pattern):
            if kw.search(text):
                return True
        elif kw in text_lower:
            return True
    return False


def _strip_discord_wrapper_for_scan(text: str) -> str:
    """Scan the user's command, never the quoted bot response or channel log."""
    marker = "【当前用户指令】"
    if marker not in text:
        return text
    command = text[text.rfind(marker) + len(marker):].lstrip()
    command = re.sub(r"\n*请根据以上上下文，执行当前用户的指令并给出回复。\s*$", "", command)
    command = re.sub(r"\n*【Discord 回复方式提示】[\s\S]*$", "", command)
    return re.sub(r"^([^\n（(]{1,80})(?:（身份组:\s*[^）\n]*）|\([^)\n]*\))\s*:\s*", r"\1: ", command)


_NON_SCAN_USER_MESSAGE_TYPES = frozenset({
    "summary", "output_rejected", "retry_hint", "dispatch_result", "async_tool_result",
    "system_notice", "tool_result", "tool_result_attachment", "dynamic_context",
})
_NON_SCAN_USER_PREFIXES = (
    "[Below is a structured summary", "[Task summary — original messages snipped]",
    "reject by ", "reject: ", "<dispatch_result", "[Async tool", "[SYSTEM REJECTED]",
    "[Execution Warning]", "[Important Reminder]", "The tool executions above produced the following image results:",
)
_ATTACHMENT_TEXT_PREFIXES = ("[Attached file:", "[File:", "[Invalid image attachment:")
_ATTACHED_IMAGES_SUFFIX_RE = re.compile(r"\n\[Attached images: [^\n]*\]\s*$")


def _extract_user_text_for_scan(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        _ATTACHED_IMAGES_SUFFIX_RE.sub("", part.get("text", ""))
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
        and not part.get("text", "").lstrip().startswith(_ATTACHMENT_TEXT_PREFIXES)
    )


def _is_scannable_user_message(message: dict[str, Any]) -> bool:
    meta = message.get("_meta") or message.get("meta") or {}
    return bool(
        message.get("role") == "user" and not is_dynamic_context(message)
        and (message.get("message_type") or meta.get("message_type")) not in _NON_SCAN_USER_MESSAGE_TYPES
        and not meta.get("rejected_draft") and not meta.get("is_rejection")
        and not _extract_user_text_for_scan(message.get("content")).lstrip().startswith(_NON_SCAN_USER_PREFIXES)
    )


def _scan_text_of(message: dict[str, Any]) -> str:
    return _strip_discord_wrapper_for_scan(_extract_user_text_for_scan(message.get("content")))


def build_scan_text(instruction_text: str, history: list[dict[str, Any]] | None, scan_depth: int) -> str:
    """Count genuine user rounds; current instruction is not charged to history depth."""
    instruction = _strip_discord_wrapper_for_scan(instruction_text or "")
    parts = [instruction]
    if history and scan_depth > 0:
        scan_end = len(history)
        if instruction:
            for j in range(len(history) - 1, -1, -1):
                if is_dynamic_context(history[j]):
                    continue
                if _is_scannable_user_message(history[j]) and _scan_text_of(history[j]).strip() == instruction.strip():
                    scan_end = j
                break
        starts = []
        for i in range(scan_end - 1, -1, -1):
            if _is_scannable_user_message(history[i]) and not (i > 0 and _is_scannable_user_message(history[i - 1])):
                starts.append(i)
                if len(starts) >= scan_depth:
                    break
        if starts:
            parts.extend(_scan_text_of(message) for message in history[starts[-1]:scan_end] if _is_scannable_user_message(message))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
#  Skill frontmatter, catalog loading, and legacy skill builder
# ---------------------------------------------------------------------------

def parse_skill_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from SKILL.md content."""
    # Why: skill CRUD and skill injection now share this module after deleting
    # the old separate skill runtime file. How: keep the same frontmatter delimiter
    # and YAML fallback behavior. Purpose: preserve SKILL.md compatibility during
    # the move.
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    head = text[4:end]
    body = text[end + 5:]
    try:
        meta = yaml.safe_load(head) or {}
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, body


class _SkillCache:
    """Per-workspace skill catalog cache keyed on file mtimes."""

    # Why: skill catalog scans can happen several times in one prompt build. How:
    # keep the old short time-based cache in the merged plugin. Purpose: avoid
    # extra filesystem reads without changing cache lifetime.
    _lock = threading.Lock()
    _entries: dict[str, tuple[float, list[dict[str, Any]]]] = {}
    _mtimes: dict[str, dict[str, float]] = {}
    _TTL = 2.0

    @classmethod
    def get(cls, workspace_root: Path) -> list[dict[str, Any]] | None:
        key = str(workspace_root)
        with cls._lock:
            entry = cls._entries.get(key)
            if entry is None:
                return None
            ts, items = entry
            if time.monotonic() - ts > cls._TTL:
                return None
            return items

    @classmethod
    def put(cls, workspace_root: Path, items: list[dict[str, Any]]) -> None:
        key = str(workspace_root)
        with cls._lock:
            cls._entries[key] = (time.monotonic(), items)

    @classmethod
    def invalidate(cls, workspace_root: Path) -> None:
        """Drop the cached catalog after a skill CRUD write.

        Why: create/delete endpoints mutated skills/ but called a method that
        did not exist (AttributeError → 500); the catalog then also served stale
        data for the remaining TTL. How: mirror _MemoryCache.invalidate and
        also drop the unused mtime bookkeeping. Purpose: CRUD is visible to the
        next prompt build immediately.
        """
        key = str(workspace_root)
        with cls._lock:
            cls._entries.pop(key, None)
            cls._mtimes.pop(key, None)


def load_skill_catalog(workspace_root: Path, *, _use_cache: bool = True) -> list[dict[str, Any]]:
    """Scan ``skills/*/SKILL.md`` and return metadata + body for each skill."""
    # Why: skill scanning is now owned by the knowledge plugin. How: move the
    # former skill catalog loader here byte-for-byte except for local matcher
    # references. Purpose: keep skill injection output stable while removing the
    # old runtime module.
    if _use_cache:
        cached = _SkillCache.get(workspace_root)
        if cached is not None:
            return cached

    skills_dir = workspace_root / "skills"
    if not skills_dir.exists() or not skills_dir.is_dir():
        return []

    aliases = load_keyword_aliases(workspace_root)
    items: list[dict[str, Any]] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            text = skill_md.read_text(encoding="utf-8")
            meta, body = parse_skill_frontmatter(text)
            name = str(meta.get("name") or skill_md.parent.name).strip() or skill_md.parent.name
            description = str(meta.get("description") or "").strip()
            enabled = bool(meta.get("enabled", True))

            strategy = str(meta.get("strategy") or "normal").strip().lower()
            if strategy not in ("constant", "normal"):
                strategy = "normal"

            raw_kw = meta.get("keywords")
            raw_keywords: list[str] = []
            if isinstance(raw_kw, list):
                raw_keywords = [str(k).strip() for k in raw_kw if isinstance(k, str) and str(k).strip()]
            elif isinstance(raw_kw, str) and raw_kw.strip():
                raw_keywords = [raw_kw.strip()]
            keywords = [k for k in raw_keywords if is_valid_keyword(k, aliases)]

            order = 0
            if isinstance(meta.get("order"), (int, float)):
                order = int(meta["order"])
            priority = 0
            if isinstance(meta.get("priority"), (int, float)):
                priority = int(meta["priority"])
            scan_depth = 0
            if isinstance(meta.get("scan_depth"), (int, float)):
                scan_depth = max(0, int(meta["scan_depth"]))

            # [2026-09-04] Skill visibility: "private" skills are never injected
            # automatically (constant/keyword/INDEX) and only enter the prompt
            # when the user pins them to a workspace. Default "public" keeps the
            # historical behavior.
            visibility = str(meta.get("visibility") or "public").strip().lower()
            if visibility not in ("public", "private"):
                visibility = "public"

            raw_node_ids = meta.get("node_ids")
            node_ids: list[str] = []
            if isinstance(raw_node_ids, list):
                node_ids = [str(n).strip() for n in raw_node_ids if isinstance(n, str) and str(n).strip()]
            elif isinstance(raw_node_ids, str) and raw_node_ids.strip():
                node_ids = [raw_node_ids.strip()]

            items.append({
                "name": name,
                "description": description,
                "enabled": enabled,
                "path": skill_md.relative_to(workspace_root).as_posix(),
                "strategy": strategy,
                "keywords": keywords,
                "compiled_keywords": [compile_keyword(k, aliases) for k in keywords],
                "order": order,
                "priority": priority,
                "scan_depth": scan_depth,
                "visibility": visibility,
                "body": body.strip(),
                "node_ids": node_ids,
            })
        except Exception:
            continue
    _SkillCache.put(workspace_root, items)
    return items


# ---------------------------------------------------------------------------
#  Workspace skill pins
# ---------------------------------------------------------------------------

# [2026-09-04] Workspace-scoped manual skill mounting.
# Why: constant skills inject for every session of a node and keyword skills
# only fire on matches; users need a middle tier where a skill stays mounted
# for one workspace regardless of keywords. How: pins live in
# data/knowledge_inject/skill_pins.yaml ({workspace_name: [skill_id]}), private to this plugin
# so no core session state is touched. Both engine (injection) and supervisor
# (admin endpoints) read the same file, guarded by an mtime cache. Purpose:
# mounting is a user decision stored beside other plugin data, and a deleted
# session never destroys the mapping.
_skill_pins_cache: dict[str, Any] = {"mtime": -1.0, "data": {}}


def load_skill_pins(workspace_root: Path) -> dict[str, list[str]]:
    """Read data/knowledge_inject/skill_pins.yaml → {workspace_name: [skill_id, ...]}."""
    p = workspace_root / "data" / "knowledge_inject" / "skill_pins.yaml"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        _skill_pins_cache["mtime"] = -1.0
        _skill_pins_cache["data"] = {}
        return {}
    if mtime == _skill_pins_cache["mtime"]:
        return _skill_pins_cache["data"]
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    data: dict[str, list[str]] = {}
    if isinstance(raw, dict):
        for ws, ids in raw.items():
            if isinstance(ids, list):
                data[str(ws)] = [str(i).strip() for i in ids if str(i).strip()]
    _skill_pins_cache["mtime"] = mtime
    _skill_pins_cache["data"] = data
    return data


def save_skill_pins(workspace_root: Path, data: dict[str, list[str]]) -> None:
    """Atomically write data/knowledge_inject/skill_pins.yaml and drop the read cache."""
    atomic_write_yaml(workspace_root / "data" / "knowledge_inject" / "skill_pins.yaml", data)
    _skill_pins_cache["mtime"] = -1.0


def build_skill_messages(
    workspace_root: Path,
    *,
    node_id: str = "",
    instruction_text: str = "",
    history: list[dict[str, Any]] | None = None,
    skill_mode: str = "all",
    skill_allow: list[str] | None = None,
    max_budget_chars: int = 0,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Build system messages for skill injection through the unified pipeline."""
    # Why: legacy callers need a compatible skill message builder after the old
    # runtime module is removed. How: delegate to the unified knowledge pipeline
    # with memory disabled. Purpose: preserve the public behavior while keeping
    # one injection implementation.
    skill_static, skill_dynamic, _memory_static, _memory_dynamic = build_knowledge_messages(
        workspace_root,
        normalize_skill_entries(load_skill_catalog(workspace_root), load_keyword_aliases(workspace_root)),
        node_id=node_id,
        instruction_text=instruction_text,
        history=history,
        skill_mode=skill_mode,
        skill_allow=skill_allow,
        memory_mode="none",
        memory_allow=None,
        skill_max_budget_chars=max_budget_chars,
        memory_max_budget_chars=0,
        knowledge_max_budget_chars=0,
    )
    return skill_static, skill_dynamic


# ---------------------------------------------------------------------------
#  Memory catalog loading, hit tracking, and legacy memory builder
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
#  In-memory hit timestamp cache (replaces per-call YAML read/write)
# ---------------------------------------------------------------------------
# [2026-05-24] Why: _update_last_hit_bg was yaml.safe_load-ing 660KB+ files
# on every LLM call, eating 45% CPU. How: track hits in a memory dict,
# flush to a lightweight JSON sidecar every 10 min or at shutdown.
# Purpose: zero-IO hot path, dream reads the JSON when it runs.

import atexit as _atexit
import json as _json

_hit_cache: dict[str, str] = {}          # {entry_id: iso_timestamp}
_hit_cache_dirty: bool = False
_hit_cache_lock = threading.Lock()
_hit_cache_last_flush: float = 0.0
_HIT_CACHE_FLUSH_INTERVAL = 600          # 10 minutes


def _hit_cache_path(workspace_root: Path) -> Path:
    return workspace_root / "data" / "memory" / ".hit_cache.json"


def _load_hit_cache(workspace_root: Path) -> None:
    """Load hit cache from disk on first access."""
    global _hit_cache, _hit_cache_last_flush
    p = _hit_cache_path(workspace_root)
    if p.exists():
        try:
            _hit_cache = _json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            _hit_cache = {}
    _hit_cache_last_flush = time.monotonic()


def _flush_hit_cache(workspace_root: Path | None = None) -> None:
    """Write dirty hit cache to disk."""
    global _hit_cache_dirty, _hit_cache_last_flush
    with _hit_cache_lock:
        if not _hit_cache_dirty:
            return
        if workspace_root is None:
            return
        try:
            atomic_write_json(_hit_cache_path(workspace_root), _hit_cache)
            _hit_cache_dirty = False
            _hit_cache_last_flush = time.monotonic()
        except Exception:
            pass


def _record_hits(workspace_root: Path, entries: list[dict[str, Any]]) -> None:
    """Record keyword hits in memory. No YAML, no threads."""
    global _hit_cache_dirty
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat()
    with _hit_cache_lock:
        if not _hit_cache and _hit_cache_last_flush == 0.0:
            _load_hit_cache(workspace_root)
        for e in entries:
            eid = e.get("id", "")
            if eid:
                _hit_cache[eid] = now_iso
                _hit_cache_dirty = True
        # Periodic flush
        if _hit_cache_dirty and (time.monotonic() - _hit_cache_last_flush) > _HIT_CACHE_FLUSH_INTERVAL:
            threading.Thread(target=_flush_hit_cache, args=(workspace_root,), daemon=True).start()


class _MemoryCache:
    """Per-workspace memory catalog cache keyed on time."""

    # Why: memory catalog scans are now in this plugin, but prompt builds still
    # need the same short cache. How: preserve the old cache API including
    # invalidate(). Purpose: keep memory extraction and CRUD invalidation working.
    # [2026-05-28] cache key 从 str(workspace_root) 改为 (str(workspace_root), memory_book)。
    # 为什么：记忆 namespace 隔离后，不同 memory_book 的 catalog 互不相同。
    # 怎么改：所有方法增加 keyword-only memory_book 参数，cache key 改为元组。
    # 目的：不同 namespace 各自独立缓存，互不污染。
    _lock = threading.Lock()
    _entries: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
    _TTL = 2.0

    @classmethod
    def get(cls, workspace_root: Path, *, memory_book: str = "") -> list[dict[str, Any]] | None:
        key = (str(workspace_root), memory_book)
        with cls._lock:
            entry = cls._entries.get(key)
            if entry is None:
                return None
            ts, items = entry
            if time.monotonic() - ts > cls._TTL:
                return None
            return items

    @classmethod
    def put(cls, workspace_root: Path, items: list[dict[str, Any]], *, memory_book: str = "") -> None:
        key = (str(workspace_root), memory_book)
        with cls._lock:
            cls._entries[key] = (time.monotonic(), items)

    @classmethod
    def invalidate(cls, workspace_root: Path, *, memory_book: str = "") -> None:
        key = (str(workspace_root), memory_book)
        with cls._lock:
            cls._entries.pop(key, None)


def memory_dir(workspace_root: Path, memory_book: str = "") -> Path:
    """Return the memory storage directory path.

    [2026-05-28] 增加 memory_book 参数支持 namespace 隔离。
    为什么：持久化子节点的记忆应隔离到独立子目录，避免互相污染。
    怎么改：memory_book 非空时返回 data/memory/{memory_book}/，否则返回 data/memory/。
    目的：save_memory 和 load_memory_catalog 共用此路径计算。
    """
    base = workspace_root / "data" / "memory"
    if memory_book:
        return base / memory_book
    return base


# Conversations whose memories are strictly private to that chat (one namespace
# per group / private chat, no shared or root memories). runtime.yaml
# memory.isolate_conversation_prefixes overrides this list.
DEFAULT_ISOLATED_CONVERSATION_PREFIXES = ("qq_group", "qq_private")
ISOLATED_MEMORY_NS_PREFIX = "conv_"


def _isolated_prefixes(runtime_cfg: dict | None) -> tuple[str, ...]:
    mem_cfg = (runtime_cfg or {}).get("memory") if isinstance(runtime_cfg, dict) else None
    raw = mem_cfg.get("isolate_conversation_prefixes") if isinstance(mem_cfg, dict) else None
    if isinstance(raw, list):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return DEFAULT_ISOLATED_CONVERSATION_PREFIXES


def isolated_conversation_key(conversation_key: Any, runtime_cfg: dict | None = None) -> str:
    """Return the user-facing isolated key ("qq_group:<id>") inside *conversation_key*.

    Dispatch children use agent:{node}:...:{parent_key}[:uuid]; they belong to
    the same chat as their parent, so the first "<isolated prefix>:<id>" pair
    found in the key is the chat identity. Returns "" when not isolated.
    """
    parts = str(conversation_key or "").strip().split(":")
    prefixes = set(_isolated_prefixes(runtime_cfg))
    for i, part in enumerate(parts[:-1]):
        if part in prefixes and parts[i + 1]:
            return f"{part}:{parts[i + 1]}"
    return ""


def conversation_memory_namespace(conversation_key: Any) -> str:
    """conv_{sha256(key)[:24]} — same digest as the legacy QQ namespace."""
    raw = str(conversation_key or "").strip()
    if not raw:
        return ""
    return ISOLATED_MEMORY_NS_PREFIX + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def isolated_memory_namespace(conversation_key: Any, runtime_cfg: dict | None = None) -> str:
    return conversation_memory_namespace(isolated_conversation_key(conversation_key, runtime_cfg))


def is_isolated_memory_namespace(ns: str) -> bool:
    return str(ns or "").startswith(ISOLATED_MEMORY_NS_PREFIX)


def _effective_memory_ns(
    node_extra: dict,
    node_id: str,
    conversation_key: Any = "",
    runtime_cfg: dict | None = None,
) -> str:
    """Resolve memory namespace: explicit memory_book > isolated chat > node_id."""
    explicit = str((node_extra or {}).get("memory_book") or "").strip()
    if explicit:
        return explicit
    return isolated_memory_namespace(conversation_key, runtime_cfg) or node_id


def _tool_memory_ns(ctx: Any) -> str:
    """Namespace for memory tools, from the ToolContext."""
    from clonoth_runtime import load_runtime_config

    _ns_extra = getattr(ctx, "_node_extra", None) or {}
    _ctx_node_id = ctx.node_id or getattr(ctx, "_node_id", "") or ""
    try:
        _cfg = load_runtime_config(ctx.workspace_root)
    except Exception:
        _cfg = None
    return _effective_memory_ns(_ns_extra, _ctx_node_id, getattr(ctx, "conversation_key", ""), _cfg)


def _workspace_memory_dir(workspace_root: Path, base_ns: str, workspace_name: str) -> Path:
    """Return workspace-scoped memory dir: data/memory/{node_id}/@{workspace_name}/."""
    return memory_dir(workspace_root, base_ns) / f"@{workspace_name}"


def load_memory_catalog(
    workspace_root: Path,
    *,
    memory_book: str = "",
    _use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Scan memory yaml files and return parsed entries.

    [2026-05-28] 增加 memory_book 参数支持 namespace 隔离。
    为什么：持久化子节点的记忆应存储在独立子目录，与主节点互不干扰。
    怎么改：memory_book 非空时扫 data/memory/{memory_book}/*.yaml，
    否则扫 data/memory/*.yaml（现有行为，不递归）。
    缓存 key 用 (workspace_root, memory_book) 元组区分。
    """
    if _use_cache:
        cached = _MemoryCache.get(workspace_root, memory_book=memory_book)
        if cached is not None:
            return cached

    mem_dir = memory_dir(workspace_root, memory_book)
    if not mem_dir.exists() or not mem_dir.is_dir():
        return []

    aliases = load_keyword_aliases(workspace_root)
    items: list[dict[str, Any]] = []
    for yaml_path in sorted(mem_dir.glob("*.yaml")):
        try:
            text = yaml_path.read_text(encoding="utf-8")
            data = yaml.safe_load(text)
            if not isinstance(data, dict):
                continue
            book = str(data.get("book") or yaml_path.stem).strip()
            entries = data.get("entries")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                eid = str(entry.get("id") or "").strip()
                if not eid:
                    continue
                if not entry.get("enabled", True):
                    continue

                content = str(entry.get("content") or "").strip()
                if not content:
                    continue

                raw_kw = entry.get("keywords")
                raw_keywords: list[str] = []
                if isinstance(raw_kw, list):
                    raw_keywords = [
                        str(k).strip()
                        for k in raw_kw
                        if isinstance(k, str) and str(k).strip()
                    ]
                elif isinstance(raw_kw, str) and raw_kw.strip():
                    raw_keywords = [raw_kw.strip()]
                keywords = [k for k in raw_keywords if is_valid_keyword(k, aliases)]

                constant = bool(entry.get("constant", False))
                priority = 0
                if isinstance(entry.get("priority"), (int, float)):
                    priority = int(entry["priority"])
                scan_depth = 0
                if isinstance(entry.get("scan_depth"), (int, float)):
                    scan_depth = max(0, int(entry["scan_depth"]))

                # Why: old memory books accepted node_ids as either a list or a
                # comma-separated string. How: keep the same coercion. Purpose:
                # node-scoped memories continue to load without migration.
                raw_node_ids = entry.get("node_ids")
                node_ids: list[str] = []
                if isinstance(raw_node_ids, list):
                    node_ids = [str(n).strip() for n in raw_node_ids if isinstance(n, str) and str(n).strip()]
                elif isinstance(raw_node_ids, str) and raw_node_ids.strip():
                    node_ids = [n.strip() for n in raw_node_ids.split(",") if n.strip()]

                source = str(entry.get("source", "")).strip()
                created_at = str(entry.get("created_at", "")).strip()
                last_hit_at = str(entry.get("last_hit_at", "")).strip()

                items.append({
                    "book": book,
                    "id": eid,
                    "keywords": keywords,
                    "has_raw_keywords": bool(raw_keywords),
                    "compiled_keywords": [compile_keyword(k, aliases) for k in keywords],
                    "content": content,
                    "constant": constant,
                    "priority": priority,
                    "scan_depth": scan_depth,
                    "node_ids": node_ids,
                    "source": source,
                    "created_at": created_at,
                    "last_hit_at": last_hit_at,
                })
        except Exception:
            continue

    _MemoryCache.put(workspace_root, items, memory_book=memory_book)
    return items


# [2026-05-24] _update_last_hit_bg REMOVED.
# Was: full yaml.safe_load + safe_dump of 660KB+ files per LLM call.
# Replaced by: _record_hits() → in-memory dict → periodic JSON flush.


def invalidate_memory_cache(workspace_root: Path, *, memory_book: str = "") -> None:
    """Public cache invalidation for external callers such as memory_extract.

    Why: memory_extract previously reached into the private _MemoryCache class
    across the plugin boundary. How: expose one module-level function.
    Purpose: extracted memories are visible to the next prompt build without
    leaking the cache class.
    """
    _MemoryCache.invalidate(workspace_root, memory_book=memory_book)


def build_memory_messages(
    workspace_root: Path,
    *,
    node_id: str = "",
    instruction_text: str = "",
    history: list[dict[str, Any]] | None = None,
    max_budget_chars: int = 0,
    memory_mode: str = "all",
    memory_allow: list[str] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Build system messages for memory injection through the unified pipeline."""
    # Why: legacy callers still need build_memory_messages after the old memory
    # module is deleted. How: delegate to the unified knowledge pipeline with skills
    # disabled. Purpose: keep public memory message behavior compatible.
    _skill_static, _skill_dynamic, memory_static, memory_dynamic = build_knowledge_messages(
        workspace_root,
        normalize_memory_entries(load_memory_catalog(workspace_root), load_keyword_aliases(workspace_root)),
        node_id=node_id,
        instruction_text=instruction_text,
        history=history,
        skill_mode="none",
        skill_allow=None,
        memory_mode=memory_mode,
        memory_allow=memory_allow,
        skill_max_budget_chars=0,
        memory_max_budget_chars=max_budget_chars,
        knowledge_max_budget_chars=0,
    )
    return memory_static, memory_dynamic

def _short_text(s: str, max_chars: int = 240) -> str:
    """Return the same short skill description used by the legacy index."""
    # Why: skill INDEX rendering moved into this module. How: keep the old
    # truncation helper byte-compatible. Purpose: avoid changing INDEX text.
    s = (s or "").strip()
    if len(s) <= max_chars:
        return s
    return s[:max_chars] + "…"


def _as_string_list(value: Any) -> list[str]:
    """Normalize loose catalog values into a list of non-empty strings."""
    # Why: catalogs are loaded from YAML/frontmatter and may contain either a
    # scalar or a list. How: mirror the existing loader coercion rules. Purpose:
    # let the unified pipeline accept both raw and already-normalized catalogs.
    if isinstance(value, list):
        return [str(item).strip() for item in value if isinstance(item, str) and str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _as_int(value: Any, default: int = 0) -> int:
    """Return integer metadata while preserving legacy numeric-only coercion."""
    # Why: priority, order, and scan_depth were accepted only when YAML parsed
    # them as numbers. How: keep that rule here instead of parsing arbitrary
    # strings. Purpose: prevent a subtle behavior change during normalization.
    if isinstance(value, (int, float)):
        return int(value)
    return default


def normalize_skill_entries(catalog: list[dict[str, Any]], aliases: KeywordAliases) -> list[dict[str, Any]]:
    """Map skill catalog entries to the unified knowledge-entry dictionary."""
    # Why: skill and memory now share filtering, matching, budgeting, and
    # rendering orchestration. How: convert skill-specific fields into the
    # common Entry shape while preserving skill-only render metadata. Purpose:
    # make global skill/memory budget selection possible without merging storage.
    entries: list[dict[str, Any]] = []
    for raw in catalog or []:
        if not isinstance(raw, dict):
            continue
        if not raw.get("enabled", True):
            continue

        raw_keywords = _as_string_list(raw.get("keywords"))
        keywords = [kw for kw in raw_keywords if is_valid_keyword(kw, aliases)]
        raw_strategy = str(raw.get("strategy") or "normal").strip().lower()
        if raw_strategy == "constant":
            strategy = "constant"
        elif keywords:
            strategy = "keyword"
        else:
            strategy = "index"

        name = str(raw.get("name") or raw.get("id") or "").strip()
        if not name:
            continue

        compiled_kw = raw.get("compiled_keywords")
        if not isinstance(compiled_kw, list) or len(compiled_kw) != len(keywords):
            compiled_kw = [compile_keyword(kw, aliases) for kw in keywords]

        entries.append({
            "id": name,
            "kind": "skill",
            "content": str(raw.get("body") or raw.get("content") or ""),
            "strategy": strategy,
            "keywords": keywords,
            "compiled_keywords": list(compiled_kw),
            "priority": _as_int(raw.get("priority"), 0),
            "order": _as_int(raw.get("order"), 0),
            "scan_depth": max(0, _as_int(raw.get("scan_depth"), 0)),
            "node_ids": _as_string_list(raw.get("node_ids")),
            "description": str(raw.get("description") or ""),
            "path": str(raw.get("path") or ""),
            "visibility": str(raw.get("visibility") or "public"),
            "book": "",
            "source": "",
            "created_at": "",
            "last_hit_at": "",
        })
    return entries


def normalize_memory_entries(catalog: list[dict[str, Any]], aliases: KeywordAliases) -> list[dict[str, Any]]:
    """Map memory catalog entries to the unified knowledge-entry dictionary."""
    # Keywordless non-constant memories remain discoverable through a static index.
    entries: list[dict[str, Any]] = []
    for raw in catalog or []:
        if not isinstance(raw, dict):
            continue
        if not raw.get("enabled", True):
            continue

        memory_id = str(raw.get("id") or "").strip()
        content = str(raw.get("content") or "").strip()
        if not memory_id or not content:
            continue

        raw_keywords = _as_string_list(raw.get("keywords"))
        keywords = [kw for kw in raw_keywords if is_valid_keyword(kw, aliases)]
        if bool(raw.get("constant", False)):
            strategy = "constant"
        elif keywords:
            strategy = "keyword"
        elif not raw_keywords and not raw.get("has_raw_keywords"):
            strategy = "index"
        else:
            continue

        compiled_kw = raw.get("compiled_keywords")
        if not isinstance(compiled_kw, list) or len(compiled_kw) != len(keywords):
            compiled_kw = [compile_keyword(kw, aliases) for kw in keywords]

        entries.append({
            "id": memory_id,
            "kind": "memory",
            "content": content,
            "strategy": strategy,
            "keywords": keywords,
            "compiled_keywords": list(compiled_kw),
            "priority": _as_int(raw.get("priority"), 0),
            "order": 0,
            "scan_depth": max(0, _as_int(raw.get("scan_depth"), 0)),
            "node_ids": _as_string_list(raw.get("node_ids")),
            "description": "",
            "path": "",
            "book": str(raw.get("book") or ""),
            "source": str(raw.get("source") or ""),
            "created_at": str(raw.get("created_at") or ""),
            "last_hit_at": str(raw.get("last_hit_at") or ""),
        })
    return entries


def _filter_entries(
    entries: list[dict[str, Any]],
    *,
    node_id: str = "",
    skill_mode: str = "all",
    skill_allow: list[str] | None = None,
    memory_mode: str = "all",
    memory_allow: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Apply node visibility and node-level skill/memory access rules."""
    # Why: both old builders performed the same node_id and allowlist filtering
    # in separate files. How: branch only on kind-specific access semantics.
    # Purpose: give the unified budget stage one already-authorized entry list.
    filtered: list[dict[str, Any]] = []
    skill_allow_set = set(skill_allow or []) if skill_allow is not None else None
    memory_allow_set = set(memory_allow or []) if memory_allow else None

    for entry in entries:
        node_ids = entry.get("node_ids") or []
        if node_id and node_ids and node_id not in node_ids:
            continue

        if entry.get("kind") == "skill":
            if skill_mode == "none":
                continue
            # Why: the legacy skill builder only skipped all skills for an empty
            # allowlist when allow was an explicit list, not None. How: preserve
            # that exact None-versus-empty distinction. Purpose: keep wrappers
            # and node config behavior backward compatible.
            if skill_mode == "allowlist" and skill_allow_set is not None and entry.get("id") not in skill_allow_set:
                continue
        elif entry.get("kind") == "memory":
            if memory_mode == "none":
                continue
            if memory_mode == "constant" and entry.get("strategy") != "constant":
                continue
            # Why: the legacy memory builder filtered allowlist only when the
            # allow collection was truthy. How: keep that condition here.
            # Purpose: knowledge.max_budget_chars=0 remains behavior-compatible.
            if memory_mode == "allowlist" and memory_allow_set is not None and entry.get("book") not in memory_allow_set:
                continue
        else:
            continue
        filtered.append(entry)
    return filtered


def _new_buckets() -> dict[str, list[dict[str, Any]]]:
    """Create render buckets shared by budget and rendering stages."""
    # Why: prompt layout still needs separate skill/static, skill/dynamic,
    # memory/static, and memory/dynamic messages. How: keep explicit buckets
    # after unified matching. Purpose: unify selection without changing labels.
    return {
        "skill_constant": [],
        "skill_active": [],
        "skill_index": [],
        "memory_constant": [],
        "memory_active": [],
        "memory_index": [],
    }


def _matched_entry_concepts(
    entry: dict[str, Any],
    scan_text: str,
    active_groups: set[str],
    active_corroborate: set[str],
    aliases: KeywordAliases,
) -> set[str]:
    """Return matched concept tags for a keyword-activated entry."""
    text_lower = scan_text.lower()
    concepts: set[str] = set()
    keywords = list(entry.get("keywords") or [])
    compiled_list = list(entry.get("compiled_keywords") or [])
    for idx, comp in enumerate(compiled_list):
        if not comp:
            continue
        hit = bool(comp.search(scan_text)) if isinstance(comp, re.Pattern) else (comp in text_lower)
        if not hit:
            continue
        raw_kw = keywords[idx] if idx < len(keywords) else str(comp)
        core = raw_kw[1:raw_kw.rfind("/")] if (raw_kw.startswith("/") and raw_kw.rfind("/") > 0) else raw_kw
        group = aliases.group_of(core)
        concepts.add(f"group:{group}" if group else f"kw:{core.lower().strip()}")

    has_primary_hit = bool(concepts)
    if str(entry.get("book") or "") != "people":
        for sub_tag, sub_pat in _extract_compound_subtokens(str(entry.get("id") or ""), keywords, aliases):
            if sub_pat.search(scan_text):
                concepts.add(sub_tag)
        # Entries matched only via derived compound subtokens require at least 2 distinct subtoken/group hits
        if not has_primary_hit and len(concepts) < 2:
            return set()

    if not concepts:
        return concepts

    # Corroborate with entry id, keywords, and opening title lines against other active query concepts
    first_lines = " ".join(str(entry.get("content") or "").splitlines()[:2])
    head_text = f"{entry.get('id') or ''} {' '.join(keywords)} {first_lines}".lower()
    for group in active_groups:
        tag = f"group:{group}"
        if tag not in concepts and aliases.patterns[group].search(head_text):
            concepts.add(tag)
    for term in active_corroborate:
        if f"kw:{term}" not in concepts and term in head_text:
            concepts.add(f"term:{term}")
    if not has_primary_hit and len(concepts) < 2:
        return set()
    return concepts


def _classify_and_match_entries(
    workspace_root: Path,
    entries: list[dict[str, Any]],
    *,
    instruction_text: str = "",
    history: list[dict[str, Any]] | None = None,
    record_hits: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Classify entries and run keyword activation with multi-concept co-occurrence filtering.

    record_hits=False（提示词预览）只计算命中，不写 last_hit 缓存。"""
    buckets = _new_buckets()
    aliases = load_keyword_aliases(workspace_root)
    pending_memory_hits: list[tuple[dict[str, Any], set[str]]] = []
    scan_cache: dict[int, tuple[str, set[str], set[str]]] = {}

    def _get_scan_bundle(depth: int) -> tuple[str, set[str], set[str]]:
        if depth not in scan_cache:
            st = build_scan_text(instruction_text, history, depth)
            st_low = st.lower()
            act_groups = {g for g, rx in aliases.patterns.items() if rx.search(st)}
            act_corr = {t for t in aliases.corroborate if t in st_low}
            scan_cache[depth] = (st, act_groups, act_corr)
        return scan_cache[depth]

    for entry in entries:
        kind = entry.get("kind")
        strategy = entry.get("strategy")
        if strategy == "constant":
            if kind == "skill":
                buckets["skill_constant"].append(entry)
            elif kind == "memory":
                buckets["memory_constant"].append(entry)
            continue

        if kind == "skill":
            buckets["skill_index"].append(entry)
        elif kind == "memory" and strategy == "index":
            buckets["memory_index"].append(entry)

        if strategy == "keyword":
            scan_text, active_groups, active_corr = _get_scan_bundle(int(entry.get("scan_depth") or 0))
            if kind == "skill":
                if match_keywords(list(entry.get("compiled_keywords") or []), scan_text):
                    buckets["skill_active"].append(entry)
            elif kind == "memory":
                concepts = _matched_entry_concepts(entry, scan_text, active_groups, active_corr, aliases)
                if concepts:
                    pending_memory_hits.append((entry, concepts))

    # Multi-concept co-occurrence pruning for non-people memories:
    # When multi-concept matches (score >= 2) exist, drop score==1 entries whose single concept
    # is shared by multiple entries (e.g. one alias group fanning out to many memories).
    non_people_scores = [
        len(c) for e, c in pending_memory_hits if str(e.get("book") or "") != "people"
    ]
    max_non_people_score = max(non_people_scores, default=0)
    concept_freq: dict[str, int] = {}
    for e, concepts in pending_memory_hits:
        if str(e.get("book") or "") != "people":
            for tag in concepts:
                concept_freq[tag] = concept_freq.get(tag, 0) + 1

    matched_memories: list[dict[str, Any]] = []
    for entry, concepts in pending_memory_hits:
        is_people = str(entry.get("book") or "") == "people"
        has_person_kw = any(c.startswith("kw:") for c in concepts)
        if is_people and not has_person_kw:
            continue
        if (
            not is_people
            and max_non_people_score >= 2
            and len(concepts) == 1
        ):
            sole_tag = next(iter(concepts))
            if sole_tag.startswith(("group:", "term:")) or concept_freq.get(sole_tag, 0) >= 2:
                continue
        buckets["memory_active"].append(entry)
        matched_memories.append(entry)

    if matched_memories and record_hits:
        _record_hits(workspace_root, matched_memories)

    return buckets


def _sort_render_buckets(buckets: dict[str, list[dict[str, Any]]]) -> None:
    """Sort buckets exactly as the legacy renderers did before budgeting."""
    # Why: prompt cache stability depends on deterministic ordering. How: sort
    # skills by (order, id) and memories by id, matching the old builders.
    # Purpose: keep render order stable after moving logic into one module.
    for key in ("skill_constant", "skill_active", "skill_index"):
        buckets[key].sort(key=lambda entry: (int(entry.get("order") or 0), str(entry.get("id") or "")))
    for key in ("memory_constant", "memory_active", "memory_index"):
        buckets[key].sort(key=lambda entry: str(entry.get("id") or ""))


def _memory_dedup_key(entry: dict[str, Any]) -> str:
    mem_id = str(entry.get("id") or "")
    book = str(entry.get("book") or "default").strip() or "default"
    return f"memory:{book}/{mem_id}"


def _entry_dedup_keys(bucket_name: str, entry: dict[str, Any]) -> list[str]:
    entry_id = str(entry.get("id") or "")
    if bucket_name == "skill_active":
        return [f"skill:{entry_id}"]
    return [_memory_dedup_key(entry), f"memory:{entry_id}"]


def _entry_outline_body(bucket_name: str, entry: dict[str, Any]) -> str:
    return _build_skill_outline(entry) if bucket_name == "skill_active" else _build_memory_outline(entry)


def _entry_variant_digests(
    bucket_name: str,
    entry: dict[str, Any],
    *,
    skill_inline_max_chars: int = 6000,
    memory_inline_max_chars: int = 2000,
) -> tuple[str | None, str]:
    entry_id = str(entry.get("id") or "")
    content = str(entry.get("content") or "")
    is_skill = bucket_name == "skill_active"
    header = f"\n## Skill: {entry_id}" if is_skill else f"\n## {entry_id}"
    inline_max = skill_inline_max_chars if is_skill else memory_inline_max_chars
    full = content_sha1(f"{header}\n\n{content}") if len(content) <= inline_max else None
    outline = content_sha1(f"{header}\n\n{_entry_outline_body(bucket_name, entry)}\0{content}")
    return full, outline


def _is_entry_already_active(
    bucket_name: str,
    entry: dict[str, Any],
    active_injected: dict[str, str] | None,
    *,
    skill_inline_max_chars: int = 6000,
    memory_inline_max_chars: int = 2000,
) -> bool:
    if not active_injected or not entry.get("id") or not entry.get("content"):
        return False
    digests = {
        d for d in _entry_variant_digests(
            bucket_name, entry,
            skill_inline_max_chars=skill_inline_max_chars,
            memory_inline_max_chars=memory_inline_max_chars,
        ) if d
    }
    return any(active_injected.get(k) in digests for k in _entry_dedup_keys(bucket_name, entry))


def _apply_active_budget(
    buckets: dict[str, list[dict[str, Any]]], bucket_names: tuple[str, ...], max_budget_chars: int,
    *, skill_inline_max_chars: int = 6000, memory_inline_max_chars: int = 2000,
    active_injected: dict[str, str] | None = None,
) -> None:
    """Budget new bodies, then outlines; omit entries that fit neither."""
    if max_budget_chars <= 0:
        return
    ranked = [
        (name, i, entry)
        for name in bucket_names for i, entry in enumerate(buckets[name])
        if not _is_entry_already_active(
            name, entry, active_injected,
            skill_inline_max_chars=skill_inline_max_chars,
            memory_inline_max_chars=memory_inline_max_chars,
        )
    ]
    ranked.sort(key=lambda item: int(item[2].get("priority") or 0), reverse=True)
    used = 0
    dropped = set()
    for name, i, entry in ranked:
        body_len = len(entry["content"])
        inline_max = skill_inline_max_chars if name == "skill_active" else memory_inline_max_chars
        if body_len <= inline_max and used + body_len <= max_budget_chars:
            used += body_len
            continue
        outline = _build_skill_outline(entry) if name == "skill_active" else _build_memory_outline(entry)
        if used + len(outline) <= max_budget_chars:
            used += len(outline)
            buckets[name][i] = {**entry, "_outline_only": True}
        else:
            dropped.add((name, i))
    for name in bucket_names:
        buckets[name] = [entry for i, entry in enumerate(buckets[name]) if (name, i) not in dropped]


def _apply_skill_budget(
    buckets: dict[str, list[dict[str, Any]]], max_budget_chars: int,
    *, active_injected: dict[str, str] | None = None, skill_inline_max_chars: int = 6000,
) -> None:
    _apply_active_budget(buckets, ("skill_active",), max_budget_chars,
                         active_injected=active_injected, skill_inline_max_chars=skill_inline_max_chars)


def _apply_memory_budget(
    buckets: dict[str, list[dict[str, Any]]], max_budget_chars: int,
    *, active_injected: dict[str, str] | None = None, memory_inline_max_chars: int = 2000,
) -> None:
    _apply_active_budget(buckets, ("memory_active",), max_budget_chars,
                         active_injected=active_injected, memory_inline_max_chars=memory_inline_max_chars)


def _apply_global_budget(
    buckets: dict[str, list[dict[str, Any]]], max_budget_chars: int,
    *, active_injected: dict[str, str] | None = None,
    skill_inline_max_chars: int = 6000, memory_inline_max_chars: int = 2000,
) -> None:
    _apply_active_budget(buckets, ("skill_active", "memory_active"), max_budget_chars,
                         active_injected=active_injected, skill_inline_max_chars=skill_inline_max_chars,
                         memory_inline_max_chars=memory_inline_max_chars)


def _compact_index_desc(s: str, max_chars: int = 60) -> str:
    s = re.sub(r"^v\d+(?:\.\d+)*\s*[｜|]\s*", "", s.strip())
    s = " ".join(s.split())
    return s[:max_chars] + ("…" if len(s) > max_chars else "")


def _build_skill_outline(entry: dict[str, Any], max_preview_chars: int = 800) -> str:
    content = str(entry.get("content") or "")
    headings: list[str] = []
    intro: list[str] = []
    intro_chars = 0
    preview_limit = min(300, max_preview_chars)
    for line_no, line in enumerate(content.splitlines(), 1):
        if re.match(r"^#{1,3}\s+.+", line):
            if len(headings) < 25:
                headings.append(f"- L{line_no}: {line}")
        elif intro_chars < preview_limit and not re.match(r"^#+\s+", line):
            stripped = line.strip()
            if stripped:
                intro.append(stripped)
                intro_chars += len(stripped) + 1
    preview = "\n".join(intro)[:preview_limit]
    return (
        f'[Large skill (共 {len(content)} 字符) — 已展示结构大纲与导言。需要具体章节时请调用 '
        f'read_file(files=[{{"path": "skills/{entry["id"]}/SKILL.md", "startLine": ..., "endLine": ...}}])]\n'
        f'Description: {entry.get("description") or ""}\nOutline:\n'
        + "\n".join(headings) + f"\nPreview:\n{preview}"
    )


def _build_memory_outline(entry: dict[str, Any], max_preview_chars: int = 500) -> str:
    content = str(entry.get("content") or "")
    headings = [f"- L{i}: {line}" for i, line in enumerate(content.splitlines(), 1)
                if re.match(r"^#{1,3}\s+.+", line)][:25]
    outline = "\nOutline:\n" + "\n".join(headings) if headings else ""
    return (
        content[:max_preview_chars] + outline
        + f'\n[Long memory (共 {len(content)} 字符) — 如需完整内容请调用 '
        f'manage_memory(action="list", book="{entry.get("book") or "default"}", id="{entry["id"]}")]'
    )


def _render_skill_messages(
    constant_skills: list[dict[str, Any]],
    dynamic_skills: list[dict[str, Any]],
    index_only_skills: list[dict[str, Any]],
    skill_inline_max_chars: int = 6000,
    active_injected: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Render skill buckets using the legacy SKILLS tags."""
    # Why: callers and tests depend on exact SKILLS tag names and section
    # structure. How: copy the old renderer's joins and header strings while
    # reading unified entry fields. Purpose: make the refactor output-compatible.
    static_msgs: list[dict[str, str]] = []
    dynamic_msgs: list[dict[str, Any]] = []

    if constant_skills:
        parts: list[str] = ["[SKILLS:CONSTANT]"]
        for entry in constant_skills:
            parts.append(f"\n## Skill: {entry['id']}\n")
            parts.append(str(entry.get("content") or ""))
        parts.append("\n[/SKILLS:CONSTANT]")
        static_msgs.append({"role": "system", "content": "\n".join(parts)})

    dynamic_parts: list[str] = []
    skill_hashes: dict[str, str] = {}
    for entry in dynamic_skills:
        if _is_entry_already_active("skill_active", entry, active_injected, skill_inline_max_chars=skill_inline_max_chars):
            continue
        content = str(entry.get("content") or "")
        full_digest, outline_digest = _entry_variant_digests("skill_active", entry, skill_inline_max_chars=skill_inline_max_chars)
        use_full = full_digest is not None and not entry.get("_outline_only")
        rendered_body = content if use_full else _build_skill_outline(entry)
        skill_hashes[f"skill:{entry['id']}"] = full_digest if use_full else outline_digest
        dynamic_parts.extend((f"\n## Skill: {entry['id']}\n", rendered_body))
    if dynamic_parts:
        dynamic_parts = ["[SKILLS:ACTIVE]", *dynamic_parts, "\n[/SKILLS:ACTIVE]"]

    if index_only_skills:
        parts = ["[SKILLS:INDEX]",
                 'If a task needs an unactivated skill, read "skills/<name>/SKILL.md" via read_file.']
        for entry in index_only_skills:
            desc = _compact_index_desc(str(entry.get("description") or ""))
            parts.append(f"- {entry['id']}" + (f": {desc}" if desc else ""))
        parts.append("[/SKILLS:INDEX]")
        static_msgs.append({"role": "system", "content": "\n".join(parts)})

    if dynamic_parts:
        dynamic_msgs.append({"role": "system", "content": "\n".join(dynamic_parts), "_injected_hashes": skill_hashes})

    return static_msgs, dynamic_msgs


def _render_memory_messages(
    constant_entries: list[dict[str, Any]],
    dynamic_entries: list[dict[str, Any]],
    index_entries: list[dict[str, Any]] | None = None,
    memory_inline_max_chars: int = 2000,
    active_injected: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Render memory buckets using the legacy MEMORY tags."""
    # Keep constant bodies and discovery metadata static; active bodies can
    # degrade to outlines without losing a path to their full content.
    static_msgs: list[dict[str, str]] = []
    dynamic_msgs: list[dict[str, Any]] = []

    if constant_entries:
        parts: list[str] = ["[MEMORY:CONSTANT]"]
        for entry in constant_entries:
            parts.append(f"\n## {entry['id']}\n")
            parts.append(str(entry.get("content") or ""))
        parts.append("\n[/MEMORY:CONSTANT]")
        static_msgs.append({"role": "system", "content": "\n".join(parts)})

    if index_entries:
        parts = ["[MEMORY:INDEX]",
                 'Unindexed memories (use manage_memory(action="list", book="<book>", id="<id>") to read full content when relevant):']
        for entry in index_entries:
            desc = _compact_index_desc(str(entry.get("content") or ""))
            parts.append(f"- {entry.get('book') or 'default'}/{entry['id']}: {desc}")
        parts.append("[/MEMORY:INDEX]")
        static_msgs.append({"role": "system", "content": "\n".join(parts)})

    dynamic_parts: list[str] = []
    mem_hashes: dict[str, str] = {}
    for entry in dynamic_entries:
        if _is_entry_already_active("memory_active", entry, active_injected, memory_inline_max_chars=memory_inline_max_chars):
            continue
        content = str(entry.get("content") or "")
        full_digest, outline_digest = _entry_variant_digests("memory_active", entry, memory_inline_max_chars=memory_inline_max_chars)
        use_full = full_digest is not None and not entry.get("_outline_only")
        rendered_body = content if use_full else _build_memory_outline(entry)
        mem_hashes[_memory_dedup_key(entry)] = full_digest if use_full else outline_digest
        dynamic_parts.extend((f"\n## {entry['id']}\n", rendered_body))
    if dynamic_parts:
        dynamic_parts = ["[MEMORY:ACTIVE]", *dynamic_parts, "\n[/MEMORY:ACTIVE]"]

    if dynamic_parts:
        dynamic_msgs.append({"role": "system", "content": "\n".join(dynamic_parts), "_injected_hashes": mem_hashes})

    return static_msgs, dynamic_msgs


def build_knowledge_messages(
    workspace_root: Path,
    entries: list[dict[str, Any]],
    *,
    node_id: str = "",
    instruction_text: str = "",
    history: list[dict[str, Any]] | None = None,
    skill_mode: str = "all",
    skill_allow: list[str] | None = None,
    memory_mode: str = "all",
    memory_allow: list[str] | None = None,
    skill_max_budget_chars: int = 0,
    memory_max_budget_chars: int = 0,
    knowledge_max_budget_chars: int = 0,
    skill_inline_max_chars: int = 6000,
    memory_inline_max_chars: int = 2000,
    record_hits: bool = True,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """Build skill and memory messages from already-normalized entries."""
    # Why: build_knowledge_context and legacy wrappers need the same pipeline.
    # How: filter, classify, match, budget, and render unified entries in one
    # helper. Purpose: avoid reintroducing divergent skill and memory behavior.
    filtered_entries = _filter_entries(
        entries,
        node_id=node_id,
        skill_mode=skill_mode,
        skill_allow=skill_allow,
        memory_mode=memory_mode,
        memory_allow=memory_allow,
    )
    if not filtered_entries:
        return [], [], [], []

    buckets = _classify_and_match_entries(
        workspace_root,
        filtered_entries,
        instruction_text=instruction_text,
        history=history,
        record_hits=record_hits,
    )
    _sort_render_buckets(buckets)

    active_injected = {**collect_summarized_injected_hashes(history), **collect_active_injected_hashes(history)}
    if knowledge_max_budget_chars > 0:
        _apply_global_budget(
            buckets, knowledge_max_budget_chars, active_injected=active_injected,
            skill_inline_max_chars=skill_inline_max_chars, memory_inline_max_chars=memory_inline_max_chars,
        )
    else:
        _apply_skill_budget(buckets, skill_max_budget_chars, active_injected=active_injected,
                            skill_inline_max_chars=skill_inline_max_chars)
        _apply_memory_budget(buckets, memory_max_budget_chars, active_injected=active_injected,
                             memory_inline_max_chars=memory_inline_max_chars)

    skill_static, skill_dynamic = _render_skill_messages(
        buckets["skill_constant"],
        buckets["skill_active"],
        buckets["skill_index"],
        skill_inline_max_chars=skill_inline_max_chars,
        active_injected=active_injected,
    )
    memory_static, memory_dynamic = _render_memory_messages(
        buckets["memory_constant"],
        buckets["memory_active"],
        buckets["memory_index"],
        memory_inline_max_chars=memory_inline_max_chars,
        active_injected=active_injected,
    )
    return skill_static, skill_dynamic, memory_static, memory_dynamic


def build_knowledge_context(
    workspace_root: Path,
    node: Node,
    instruction_text: str,
    history: list[dict],
    runtime_cfg: dict,
    task_context: dict | None = None,
    *,
    skill_inline_max_chars: int = 6000,
    memory_inline_max_chars: int = 2000,
    record_hits: bool = True,
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Return ``(skill_static, skill_dynamic, memory_static, memory_dynamic)``.

    Why: inference and preempt paths must not know how skill and memory builders
    are wired. How: load both catalogs, normalize them into one Entry shape, and
    run one filtering/matching/budget/render pipeline. Purpose: support global
    skill/memory budgeting while keeping the public context boundary stable.
    """
    safe_runtime_cfg = runtime_cfg or {}

    # Why: the knowledge plugin now owns both storage loaders and the unified
    # injection pipeline. How: load skill and memory catalogs locally, normalize
    # them into one Entry shape, and render through build_knowledge_messages.
    # Purpose: keep prompt injection behavior stable while deleting the old files.
    aliases = load_keyword_aliases(workspace_root)
    entries = normalize_skill_entries(load_skill_catalog(workspace_root), aliases)
    # [2026-05-28] namespace 隔离：从 node.extra 获取 memory_book，加载对应子目录的记忆。
    # 为什么：持久化子节点的记忆存储在 data/memory/{memory_book}/ 下。
    # 怎么改：传 memory_book 给 load_memory_catalog，让它扫描正确的目录。
    # 目的：节点只看到自己 namespace 下的记忆条目。
    _tc = task_context or {}
    _mb = _effective_memory_ns(
        node.extra, node.id,
        _tc.get("route_conversation_key") or _tc.get("conversation_key") or "",
        safe_runtime_cfg,
    )
    _effective_node_id = node.id
    if node.id in ("system.memory_extractor", "system.dream") and not str(node.extra.get("memory_book") or "").strip():
        from clonoth_runtime import get_entry_node_id
        _routed_ns = str((task_context or {}).get("_memory_route_ns") or "").strip()
        if not _routed_ns:
            _route_tbl = (task_context or {}).get("_memory_route")
            if isinstance(_route_tbl, dict) and _route_tbl:
                _first_rt = next(iter(_route_tbl.values()), None)
                if isinstance(_first_rt, dict):
                    _routed_ns = str(_first_rt.get("ns") or "").strip()
        _mb = _routed_ns or get_entry_node_id(safe_runtime_cfg) or _mb
        _effective_node_id = _mb
    # [AutoC 2026-08-10] Workspace-scoped memory: load workspace dir first, then node dir.
    _ws_name = str((task_context or {}).get("workspace_name") or "").strip()
    mem_entries = []
    if _ws_name:
        _ws_dir = _workspace_memory_dir(workspace_root, _mb, _ws_name)
        if _ws_dir.is_dir():
            mem_entries.extend(load_memory_catalog(workspace_root, memory_book=f"{_mb}/@{_ws_name}"))
    # Node-level memories (always loaded, workspace memories are additive)
    _node_mem = load_memory_catalog(workspace_root, memory_book=_mb)
    if _node_mem:
        # Dedup by (book, id) — workspace entries take precedence
        _seen = {
            (str(e.get("book") or e.get("_book") or ""), str(e.get("id") or ""))
            for e in mem_entries
        }
        for e in _node_mem:
            _key = (str(e.get("book") or e.get("_book") or ""), str(e.get("id") or ""))
            if _key not in _seen:
                mem_entries.append(e)
    if not mem_entries and not is_isolated_memory_namespace(_mb):
        # ponytail: fallback to root data/memory/ (never for isolated chats)
        mem_entries = load_memory_catalog(workspace_root, memory_book="")
    entries.extend(normalize_memory_entries(mem_entries, aliases))

    # [2026-09-04] Apply workspace pins and skill visibility. Why: private
    # skills must not leak through constant/keyword/INDEX paths, and pinned
    # skills must stay mounted for the whole workspace. How: pinned skill ids
    # are promoted to constant; private skills are dropped unless pinned. Pin
    # wins over visibility so a private skill becomes mountable on purpose.
    _pins = set(load_skill_pins(workspace_root).get(_ws_name) or []) if _ws_name else set()
    _next_entries: list[dict[str, Any]] = []
    for e in entries:
        if e.get("kind") == "skill":
            if e.get("id") in _pins:
                if e.get("strategy") != "constant":
                    e = {**e, "strategy": "constant"}
            elif e.get("visibility") == "private":
                continue
        _next_entries.append(e)
    entries = _next_entries

    return build_knowledge_messages(
        workspace_root,
        entries,
        node_id=_effective_node_id,
        instruction_text=instruction_text,
        history=history,
        skill_mode=node.skill_access.mode,
        skill_allow=node.skill_access.allow,
        memory_mode=node.memory_access.mode,
        memory_allow=node.memory_access.allow,
        skill_max_budget_chars=get_int(safe_runtime_cfg, "skills.max_budget_chars", 0, min_value=0),
        memory_max_budget_chars=get_int(safe_runtime_cfg, "memory.max_budget_chars", 0, min_value=0),
        knowledge_max_budget_chars=get_int(safe_runtime_cfg, "knowledge.max_budget_chars", 0, min_value=0),
        skill_inline_max_chars=get_int(safe_runtime_cfg, "skills.inline_max_chars", skill_inline_max_chars, min_value=0),
        memory_inline_max_chars=get_int(safe_runtime_cfg, "memory.inline_max_chars", memory_inline_max_chars, min_value=0),
        record_hits=record_hits,
    )



# ---------------------------------------------------------------------------
#  Skill CRUD tools
# ---------------------------------------------------------------------------


def _tool_ok(result_text: str, **fields: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: knowledge tools return paths, ids, and catalog lists
    # that should live under data while data.result remains readable. How: use one
    # helper for skill and memory success payloads. Purpose: keep plugin-owned tools
    # aligned with the ok/data/error response schema.
    return {"ok": True, "data": {"result": result_text, **fields}}


def _tool_err(message: Any, **fields: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: knowledge-tool validation and guard failures should
    # expose data.result. How: wrap error text and mirror optional fields under data
    # and top level. Purpose: keep failures readable and migration-compatible.
    text = str(message)
    data = {"result": f"ERROR: {text}", **fields}
    response: dict[str, Any] = {"ok": False, "error": text, "data": data}
    response.update(fields)
    return response


async def create_or_update_skill(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Create or update a skill under skills/<name>/SKILL.md."""
    # Why: skill management tools now live beside skill loading and injection.
    # How: move the old skill-tool implementation here and keep the
    # async tool signature unchanged. Purpose: let PLUGIN_META register the tool
    # without hard-coding it in toolbox.registry.py.
    name = str(args.get("name", "")).strip()
    description = str(args.get("description", "")).strip()
    content = args.get("content")
    has_explicit_enabled = "enabled" in args and args.get("enabled") is not None
    enabled = bool(args.get("enabled", True))

    strategy = str(args.get("strategy", "")).strip().lower() or None
    raw_keywords = args.get("keywords")
    keywords: list[str] | None = None
    if isinstance(raw_keywords, list):
        keywords = [str(k).strip() for k in raw_keywords if isinstance(k, str) and str(k).strip()]

    order: int | None = None
    if args.get("order") is not None:
        try:
            order = int(args["order"])
        except (TypeError, ValueError):
            pass
    priority: int | None = None
    if args.get("priority") is not None:
        try:
            priority = int(args["priority"])
        except (TypeError, ValueError):
            pass
    scan_depth: int | None = None
    if args.get("scan_depth") is not None:
        try:
            scan_depth = max(0, int(args["scan_depth"]))
        except (TypeError, ValueError):
            pass

    if keywords is not None:
        keywords = [kw for kw in keywords if is_valid_keyword(kw, load_keyword_aliases(ctx.workspace_root))]
    _caller_nid = str(getattr(ctx, "_caller_node_id", "") or ctx.node_id or getattr(ctx, "_node_id", "") or "").strip()
    _is_sys_mem_node = _caller_nid in ("system.memory_extractor", "system.dream")
    if _is_sys_mem_node:
        scan_depth = 0

    visibility = str(args.get("visibility", "") or "").strip().lower() or None
    if visibility is not None and visibility not in ("public", "private"):
        return _tool_err("invalid visibility: 'public' or 'private'")

    if not name:
        return _tool_err("empty skill name")
    if not SKILL_NAME_RE.fullmatch(name):
        return _tool_err("invalid skill name: only [A-Za-z0-9][A-Za-z0-9_-]{0,63} is allowed")

    path = f"skills/{name}/SKILL.md"
    if not isinstance(content, str) or not content.strip():
        meta: dict[str, Any] = {
            "name": name,
            "description": description,
            "enabled": enabled,
        }
        if strategy:
            meta["strategy"] = strategy
        if visibility:
            meta["visibility"] = visibility
        if keywords is not None:
            meta["keywords"] = keywords
        if order is not None:
            meta["order"] = order
        if priority is not None:
            meta["priority"] = priority
        if scan_depth is not None:
            meta["scan_depth"] = scan_depth
        body = description or f"Skill {name}"
        content = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip() + "\n---\n\n" + body.strip() + "\n"
    else:
        meta, body = parse_skill_frontmatter(content)
        if not isinstance(meta, dict):
            meta = {}
        aliases = load_keyword_aliases(ctx.workspace_root)
        meta["keywords"] = [kw for kw in _as_string_list(meta.get("keywords")) if is_valid_keyword(kw, aliases)]
        meta["name"] = name
        if description:
            meta["description"] = description
        elif not isinstance(meta.get("description"), str):
            meta["description"] = ""
        if has_explicit_enabled or "enabled" not in meta:
            meta["enabled"] = enabled
        else:
            enabled = bool(meta.get("enabled", True))
            meta["enabled"] = enabled
        if strategy:
            meta["strategy"] = strategy
        if visibility:
            meta["visibility"] = visibility
        if keywords is not None:
            meta["keywords"] = keywords
        if order is not None:
            meta["order"] = order
        if priority is not None:
            meta["priority"] = priority
        if scan_depth is not None:
            meta["scan_depth"] = scan_depth
        content = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip() + "\n---\n\n" + str(body or "").strip() + "\n"

    # Why: write_file already centralizes policy approval and path checks. How:
    # import it lazily from toolbox.builtins after moving this function out of that
    # package. Purpose: preserve the guarded write behavior without a module cycle.
    from toolbox.builtins.write_file import write_file

    res = await write_file({"path": path, "content": content}, ctx)
    if not res.get("ok"):
        return res
    _SkillCache.invalidate(ctx.workspace_root)
    return _tool_ok(f"Skill written: {path}", path=path, name=name, enabled=enabled)


async def list_skills(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """List local skills under skills/*/SKILL.md."""
    # Why: the listing tool was moved with the skill parser. How: keep the same
    # filesystem scan and metadata coercion. Purpose: preserve tool output shape.
    skills_dir = ctx.workspace_root / "skills"
    if not skills_dir.exists():
        return _tool_ok("0 skills (skills/ is empty)", skills=[])

    items: list[dict[str, Any]] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            rel = skill_md.relative_to(ctx.workspace_root).as_posix()
            text = skill_md.read_text(encoding="utf-8")
            meta, _body = parse_skill_frontmatter(text)
            if not isinstance(meta, dict):
                meta = {}
            strategy = str(meta.get("strategy") or "normal").strip().lower()
            if strategy not in ("constant", "normal"):
                strategy = "normal"
            visibility = str(meta.get("visibility") or "public").strip().lower()
            if visibility not in ("public", "private"):
                visibility = "public"
            raw_kw = meta.get("keywords")
            kw_list: list[str] = []
            if isinstance(raw_kw, list):
                kw_list = [str(k).strip() for k in raw_kw if isinstance(k, str) and str(k).strip()]
            item_order = 0
            if isinstance(meta.get("order"), (int, float)):
                item_order = int(meta["order"])
            item_priority = 0
            if isinstance(meta.get("priority"), (int, float)):
                item_priority = int(meta["priority"])
            item_scan_depth = 0
            if isinstance(meta.get("scan_depth"), (int, float)):
                item_scan_depth = max(0, int(meta["scan_depth"]))
            items.append(
                {
                    "name": str(meta.get("name") or skill_md.parent.name),
                    "description": str(meta.get("description") or ""),
                    "enabled": bool(meta.get("enabled", True)),
                    "strategy": strategy,
                    "visibility": visibility,
                    "keywords": kw_list,
                    "order": item_order,
                    "priority": item_priority,
                    "scan_depth": item_scan_depth,
                    "path": rel,
                }
            )
        except Exception as e:
            items.append({"name": skill_md.parent.name, "path": skill_md.relative_to(ctx.workspace_root).as_posix(), "error": str(e)})

    if not items:
        return _tool_ok("0 skills (skills/ is empty)", skills=[])
    lines = [f"{len(items)} skills (read full content via read_file skills/<name>/SKILL.md):"]
    for it in items:
        sname = str(it.get("name") or "?")
        if "error" in it:
            lines.append(f"- {sname} | ERROR: {it['error']}")
            continue
        sstrat = str(it.get("strategy") or "normal")
        senabled = "enabled" if it.get("enabled", True) else "disabled"
        svis = ", private" if it.get("visibility") == "private" else ""
        spath = str(it.get("path") or "")
        sdesc = " ".join(str(it.get("description") or "").split())
        if len(sdesc) > 100:
            sdesc = sdesc[:100] + "…"
        line = f"- {sname} | {sstrat} | {senabled}{svis} | {spath}"
        if sdesc:
            line += f" | {sdesc}"
        lines.append(line)
    return _tool_ok("\n".join(lines), skills=items)


async def delete_skill(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Delete a skill directory under skills/<name>/."""
    # Why: delete_skill is now plugin-owned like the other knowledge tools. How:
    # keep the old guard and shutil.rmtree behavior. Purpose: preserve approval
    # and deletion semantics while removing the old skill-tool file.
    name = str(args.get("name", "")).strip()
    if not name:
        return _tool_err("empty skill name")
    if not SKILL_NAME_RE.fullmatch(name):
        return _tool_err("invalid skill name")

    skill_dir = resolve_under_allowed_roots(ctx.workspace_root, f"skills/{name}")
    if not skill_dir.exists():
        return _tool_err(f"skill not found: {name}")
    if not skill_dir.is_dir():
        return _tool_err(f"not a skill directory: {name}")

    _op, err = await request_guard(ctx, "write_file", {"path": f"skills/{name}/SKILL.md", "delete": True})
    if err is not None:
        return _tool_err(err.get("error", "denied"), cancelled=bool(err.get("cancelled", False)))

    shutil.rmtree(skill_dir)
    _SkillCache.invalidate(ctx.workspace_root)
    return _tool_ok(f"Skill deleted: {name}", deleted=True, name=name)


async def manage_skill(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Unified skill management tool: list, upsert (create/update), or delete skills under skills/<name>/SKILL.md."""
    action = str(args.get("action") or "").strip().lower()
    if not action:
        if not args.get("name"):
            action = "list"
        elif any(args.get(k) is not None for k in ("content", "description", "keywords", "strategy", "enabled", "priority", "order", "scan_depth", "visibility")):
            action = "upsert"
        else:
            action = "list"
    if action == "list":
        return await list_skills(args, ctx)
    if action in ("upsert", "create", "update"):
        return await create_or_update_skill(args, ctx)
    if action in ("delete", "remove"):
        return await delete_skill(args, ctx)
    return _tool_err(f"invalid action: {action!r}, must be 'list', 'upsert', or 'delete'")


# ---------------------------------------------------------------------------
#  Memory CRUD tools
# ---------------------------------------------------------------------------

_MEMORY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
_BOOK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")


def _load_book(path: Path) -> dict[str, Any]:
    """Load a memory book yaml. Returns default structure if missing."""
    # Why: memory CRUD moved into the injection plugin with the cache. How: keep
    # the same tolerant YAML load and default book structure. Purpose: avoid
    # changing how malformed or missing memory books are handled.
    if not path.exists():
        return {"book": path.stem, "entries": []}
    try:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except Exception:
        return {"book": path.stem, "entries": []}
    if not isinstance(data, dict):
        return {"book": path.stem, "entries": []}
    if not isinstance(data.get("entries"), list):
        data["entries"] = []
    return data


def _save_book(path: Path, data: dict[str, Any]) -> None:
    """Write a memory book yaml back to disk atomically."""
    atomic_write_yaml(path, data)


def _invalidate_cache(workspace_root: Path, *, memory_book: str = "") -> None:
    """Clear the memory cache so the next prompt build picks up changes.

    [2026-05-28] 增加 memory_book 参数，与 _MemoryCache.invalidate 对齐。
    为什么：namespace 隔离后 cache key 包含 memory_book，invalidate 也需指定。
    目的：精确清除对应 namespace 的缓存。
    """
    try:
        _MemoryCache.invalidate(workspace_root, memory_book=memory_book)
    except Exception:
        pass


async def save_memory(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Create or update a memory entry in a book."""
    # Why: memory management tools now live beside memory loading and injection.
    # How: move the old memory-tool implementation here and keep the
    # async tool signature unchanged. Purpose: let PLUGIN_META register the tool
    # without hard-coding it in toolbox.registry.py.
    mid = str(args.get("id") or "").strip()
    if not mid:
        return _tool_err("empty memory id")
    if not _MEMORY_ID_RE.fullmatch(mid):
        return _tool_err("invalid id: only [A-Za-z0-9][A-Za-z0-9_.-]{0,127} allowed")

    # [2026-05-27] memory_book namespace 支持：当节点 yaml 配置了 memory_book 时，
    # 没有显式指定 book 的 save_memory 调用将使用节点配置的默认 book 名称。
    # 为什么：持久节点的记忆应隔离到独立的 namespace，避免互相污染。
    # 怎么改：从 ToolContext._node_extra dict 零 IO 读取 memory_book，
    #   extra 由 Node.load_node 在加载 yaml 时一次性收集，通过 ai_step 传入。
    # 目的：插件层零 IO 拿到业务配置，引擎核心不知道具体字段的存在。
    _user_book = str(args.get("book") or "").strip()
    book = _user_book if _user_book else "default"
    if not _BOOK_NAME_RE.fullmatch(book):
        return _tool_err("invalid book name")

    content = str(args.get("content") or "").strip()
    if not content:
        return _tool_err("empty content")

    raw_keywords = args.get("keywords")
    keywords: list[str] = []
    if isinstance(raw_keywords, list):
        keywords = [
            str(k).strip()
            for k in raw_keywords
            if isinstance(k, str) and str(k).strip()
        ]
    elif isinstance(raw_keywords, str) and raw_keywords.strip():
        keywords = [raw_keywords.strip()]

    aliases = load_keyword_aliases(ctx.workspace_root)
    keywords = [kw for kw in keywords if is_valid_keyword(kw, aliases)]
    constant = bool(args.get("constant", False))
    enabled = bool(args.get("enabled", True))
    _caller_nid = str(getattr(ctx, "_caller_node_id", "") or ctx.node_id or getattr(ctx, "_node_id", "") or "").strip()
    _is_sys_mem_node = _caller_nid in ("system.memory_extractor", "system.dream")
    if _is_sys_mem_node and constant:
        # System extraction/dream nodes are strictly forbidden from creating constant memories
        constant = False

    # Why: existing memory tools accepted node_ids as a list or comma-separated
    # string. How: preserve both forms. Purpose: node-scoped memory entries keep
    # their tool API compatibility.
    raw_node_ids = args.get("node_ids")
    node_ids: list[str] = []
    if isinstance(raw_node_ids, list):
        node_ids = [str(n).strip() for n in raw_node_ids if isinstance(n, str) and str(n).strip()]
    elif isinstance(raw_node_ids, str) and raw_node_ids.strip():
        node_ids = [n.strip() for n in raw_node_ids.split(",") if n.strip()]

    priority = 0
    if args.get("priority") is not None:
        try:
            priority = int(args["priority"])
        except (TypeError, ValueError):
            pass

    scan_depth = 0
    if args.get("scan_depth") is not None:
        try:
            scan_depth = max(0, int(args["scan_depth"]))
        except (TypeError, ValueError):
            pass

    if _is_sys_mem_node:
        scan_depth = 0

    # [2026-05-28] 从节点 extra 获取 memory_book namespace，用于写入子目录和 invalidate 对应缓存。
    # 为什么：持久化子节点的记忆应写入 data/memory/{memory_book}/。
    # 怎么改：传 memory_book 给 memory_dir 来计算实际路径。
    _ns_memory_book = _tool_memory_ns(ctx)
    # [AutoC 2026-08-10] scope: "workspace" writes to @{workspace_name}/ subdir.
    _scope = str(args.get("scope") or "workspace").strip().lower()
    _ws_name = str(getattr(ctx, 'workspace_name', '') or '').strip()
    if _scope == "workspace" and _ws_name:
        _target_ns = f"{_ns_memory_book}/@{_ws_name}"
    else:
        _target_ns = _ns_memory_book
    book_path = memory_dir(ctx.workspace_root, _target_ns) / f"{book}.yaml"
    if _is_sys_mem_node:
        # Cross-book & cross-scope protection: prevent system nodes from overwriting or shadowing
        # ANY existing constant=true memory in the node namespace, workspace, or root.
        for _check_ns in dict.fromkeys([_target_ns, _ns_memory_book, ""]):
            for _cat_item in load_memory_catalog(ctx.workspace_root, memory_book=_check_ns):
                if _cat_item.get("id") == mid and bool(_cat_item.get("constant", False)):
                    return _tool_err(
                        f"system node ({_caller_nid}) cannot modify or shadow constant memory: {_cat_item.get('book')}/{mid}"
                    )
    data = _load_book(book_path)
    data.setdefault("book", book)

    # [AutoC 2026-05-31] Why: save_memory 之前不写 created_at 和 source，
    # 导致 dream 的过期/清理逻辑无法判断条目年龄和来源。
    # How: 新建时写入 created_at + source；更新时保留原 created_at，刷新 updated_at。
    # Purpose: dream Phase 4 过期判断和 source 保护逻辑能正常工作。
    from datetime import datetime, timezone
    _now_iso = datetime.now(timezone.utc).isoformat()

    new_entry: dict[str, Any] = {
        "id": mid,
        "content": content,
        "keywords": keywords,
        "constant": constant,
        "enabled": enabled,
        "priority": priority,
        "scan_depth": scan_depth,
    }
    if node_ids:
        new_entry["node_ids"] = node_ids

    entries = data["entries"]
    found = False
    for i, e in enumerate(entries):
        if isinstance(e, dict) and str(e.get("id") or "").strip() == mid:
            if _is_sys_mem_node and bool(e.get("constant", False)):
                return _tool_err(f"system node ({_caller_nid}) cannot modify constant memory: {mid}")
            # 更新：保留原 created_at 和 source，刷新 updated_at；未显式传 node_ids 时保留原 node_ids
            if raw_node_ids is None and e.get("node_ids"):
                new_entry["node_ids"] = e.get("node_ids")
            new_entry["created_at"] = str(e.get("created_at") or "").strip() or _now_iso
            new_entry["source"] = str(e.get("source") or "").strip()
            new_entry["updated_at"] = _now_iso
            entries[i] = new_entry
            found = True
            break
    if not found:
        # 新建：写入 created_at，source 由调用方决定（memory_extract 会补 auto）
        if _is_sys_mem_node and not new_entry.get("source"):
            new_entry["source"] = "auto"
        new_entry["created_at"] = _now_iso
        new_entry["updated_at"] = _now_iso
        entries.append(new_entry)

    _save_book(book_path, data)
    # invalidate 时也传 memory_book，精确清除对应 namespace 的缓存
    _invalidate_cache(ctx.workspace_root, memory_book=_target_ns)
    return _tool_ok(f"Memory {'updated' if found else 'saved'}: {book}/{mid}", book=book, id=mid, updated=found,
                    scope=_scope, workspace=_ws_name if _scope == 'workspace' and _ws_name else None)


async def list_memories(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """List memory entries, optionally filtered by book."""
    # Why: list_memories is now plugin-owned like the memory catalog. How: keep
    # the old book scan and preview fields. Purpose: preserve the tool response.
    # [AutoC 2026-08-31] 与 save_memory 的 scope 语义对齐：workspace 作用域的
    # 记忆存放在 data/memory/{ns}/@{ws}/ 子目录，旧实现只扫节点级目录，节点
    # 看不到自己刚保存的 workspace 记忆。How: 扫描节点级目录与全部 @ 子目录，
    # 每条目标记 scope/workspace 来源；ns 目录不存在时保留 root 兜底。
    book_filter = str(args.get("book") or "").strip() or None
    id_filter = str(args.get("id") or "").strip() or None
    _ns_memory_book = _tool_memory_ns(ctx)

    sources: list[tuple[Path, str, str]] = []  # (dir, scope, workspace)
    base_dir = memory_dir(ctx.workspace_root, _ns_memory_book)
    if base_dir.is_dir():
        sources.append((base_dir, "node", ""))
        for sub in sorted(base_dir.iterdir()):
            if sub.is_dir() and sub.name.startswith("@"):
                sources.append((sub, "workspace", sub.name[1:]))
    if not sources and not is_isolated_memory_namespace(_ns_memory_book):
        # ponytail: fallback to root (never for isolated chats)
        root_dir = memory_dir(ctx.workspace_root, "")
        if root_dir.is_dir():
            sources.append((root_dir, "node", ""))
    if not sources:
        return _tool_ok("0 memories", entries=[])

    result: list[dict[str, Any]] = []
    for mem_dir, scope, ws_name in sources:
        for yaml_path in sorted(mem_dir.glob("*.yaml")):
            try:
                data = _load_book(yaml_path)
                bname = str(data.get("book") or yaml_path.stem).strip()
                if book_filter and bname != book_filter:
                    continue
                for e in data.get("entries", []):
                    if not isinstance(e, dict):
                        continue
                    if id_filter and str(e.get("id") or "").strip() != id_filter:
                        continue
                    result.append({
                        "book": bname,
                        "id": str(e.get("id") or ""),
                        "content": str(e.get("content") or "") if id_filter else str(e.get("content") or "")[:200],
                        "keywords": e.get("keywords", []),
                        "constant": bool(e.get("constant", False)),
                        "enabled": bool(e.get("enabled", True)),
                        "priority": int(e.get("priority") or 0),
                        "scan_depth": int(e.get("scan_depth") or 0),
                        "node_ids": e.get("node_ids", []),
                        "scope": scope,
                        "workspace": ws_name or None,
                    })
            except Exception:
                continue

    if not result:
        return _tool_ok("0 memories", entries=[])
    lines = [f"{len(result)} memories:"]
    for m in result:
        mbook = str(m.get("book") or "default")
        mid_str = str(m.get("id") or "?")
        mscope = str(m.get("scope") or "node")
        mws = str(m.get("workspace") or "")
        scope_label = f"{mscope}(@{mws})" if mws else mscope
        trig_label = "constant" if m.get("constant") else f"kw={len(m.get('keywords') or [])}"
        en_label = "enabled" if m.get("enabled", True) else "disabled"
        preview = str(m.get("content") or "") if id_filter else " ".join(str(m.get("content") or "").split())
        if not id_filter and len(preview) > 100:
            preview = preview[:100] + "…"
        lines.append(f"- {mbook}/{mid_str} | {scope_label} | {trig_label} | {en_label} | {preview}")
    return _tool_ok("\n".join(lines), entries=result)


async def delete_memory(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Delete a memory entry from a book."""
    # Why: delete_memory moved into the knowledge plugin with save_memory. How:
    # keep the old constant-memory protection and empty-book removal behavior.
    # Purpose: avoid any tool-level behavior change during registration refactor.
    mid = str(args.get("id") or "").strip()
    if not mid:
        return _tool_err("empty memory id")

    # [2026-05-28] namespace 隔离：使用节点 memory_book 确定存储目录。
    _ns_memory_book = _tool_memory_ns(ctx)
    _explicit_book = str(args.get("book") or "").strip()
    book = _explicit_book or "default"
    # [AutoC 2026-08-31] 查找顺序与 save_memory 的默认落点（scope=workspace）
    # 对齐：当前 workspace 子目录优先，其次节点级，最后 root 兜底。How: 第一个
    # 包含目标 id 的书文件胜出；书文件存在但不含该 id 时继续向下找。Purpose:
    # 节点能删掉自己刚保存的 workspace 作用域记忆，无需显式传 scope。
    _ws_name = str(getattr(ctx, "workspace_name", "") or "").strip()
    _book_names = [book]
    # 向后兼容：旧版 save_memory 在未显式传 book 时曾以 _ns_memory_book 作为书名
    if not _explicit_book and _ns_memory_book and _ns_memory_book not in _book_names:
        _book_names.append(_ns_memory_book)
    candidates: list[tuple[Path, str]] = []
    for _b in _book_names:
        if _ws_name:
            _ws_ns = f"{_ns_memory_book}/@{_ws_name}"
            candidates.append((memory_dir(ctx.workspace_root, _ws_ns) / f"{_b}.yaml", _ws_ns))
        candidates.append((memory_dir(ctx.workspace_root, _ns_memory_book) / f"{_b}.yaml", _ns_memory_book))
        if not is_isolated_memory_namespace(_ns_memory_book):
            candidates.append((memory_dir(ctx.workspace_root, "") / f"{_b}.yaml", ""))

    book_path: Path | None = None
    for _cand_path, _cand_ns in candidates:
        if not _cand_path.exists():
            continue
        if book_path is None:
            book_path, _ns_memory_book = _cand_path, _cand_ns
        _cand_data = _load_book(_cand_path)
        if any(
            isinstance(e, dict) and str(e.get("id") or "").strip() == mid
            for e in _cand_data.get("entries", [])
        ):
            book_path, _ns_memory_book = _cand_path, _cand_ns
            break
    if book_path is None:
        return _tool_err(f"book not found: {book}")

    data = _load_book(book_path)
    entries = data.get("entries", [])

    # Why: constant memories are treated as protected baseline context. How: keep
    # the old refusal before filtering entries. Purpose: prevent accidental removal
    # of always-injected memory through the tool API.
    for e in entries:
        if isinstance(e, dict) and str(e.get("id") or "").strip() == mid:
            if bool(e.get("constant", False)):
                return _tool_err(f"cannot delete constant memory: {mid}")
            break

    new_entries = [
        e for e in entries
        if not (isinstance(e, dict) and str(e.get("id") or "").strip() == mid)
    ]
    if len(new_entries) == len(entries):
        return _tool_err(f"memory not found: {mid}")

    data["entries"] = new_entries
    if new_entries:
        _save_book(book_path, data)
    else:
        book_path.unlink(missing_ok=True)
        if book_path.parent.name.startswith("@") and not any(book_path.parent.iterdir()):
            book_path.parent.rmdir()

    # [2026-05-28] invalidate 时传 memory_book，精确清除对应 namespace 的缓存
    _invalidate_cache(ctx.workspace_root, memory_book=_ns_memory_book)
    with _hit_cache_lock:
        if mid in _hit_cache:
            _hit_cache.pop(mid, None)
            global _hit_cache_dirty
            _hit_cache_dirty = True
    return _tool_ok(f"Memory deleted: {book}/{mid}", book=book, id=mid, deleted=True)


async def manage_memory(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Unified memory management tool: list, upsert (save/update), or delete memory entries."""
    action = str(args.get("action") or "").strip().lower()
    if not action:
        action = "upsert" if args.get("content") is not None else "list"
    if action in ("list", "get", "read"):
        return await list_memories(args, ctx)
    if action in ("upsert", "save", "create", "update"):
        return await save_memory(args, ctx)
    if action in ("delete", "remove"):
        return await delete_memory(args, ctx)
    return _tool_err(f"invalid action: {action!r}, must be 'list', 'upsert', or 'delete'")


# ---------------------------------------------------------------------------
#  PLUGIN_META tool declarations
# ---------------------------------------------------------------------------

# Why: toolbox.registry.py no longer owns these knowledge tool specs. How: attach
# exact copied descriptions and input schemas to PLUGIN_META after the functions
# exist. Purpose: let engine.builtin.loader register plugin-owned builtin tools.
PLUGIN_META["tools"] = [
    {
        "name": "manage_skill",
        "description": (
            "Manage local skills under skills/<name>/SKILL.md: "
            "action='list' lists all local skills; "
            "action='upsert' creates or updates a skill (frontmatter normalized); "
            "action='delete' deletes a skill directory."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "upsert", "delete"], "description": "Operation: 'list' (default), 'upsert' (create/update), or 'delete'."},
                "name": {"type": "string", "description": "[upsert/delete] Skill name (directory name under skills/)."},
                "description": {"type": "string", "description": "[upsert] Short skill description."},
                "content": {"type": "string", "description": "[upsert] Full SKILL.md content (optional; frontmatter will be normalized)."},
                "enabled": {"type": "boolean", "description": "[upsert] Whether the skill is enabled."},
                "strategy": {"type": "string", "description": "[upsert] constant (always injected) or normal (keyword-triggered); default normal", "enum": ["constant", "normal"]},
                "keywords": {"type": "array", "items": {"type": "string"}, "description": "[upsert] Activation keywords; supports /regex/flags syntax."},
                "order": {"type": "integer", "description": "[upsert] Injection order within the same block; higher values are placed later (closer to conversation)."},
                "priority": {"type": "integer", "description": "[upsert] Budget priority; higher values are kept first when token budget is exceeded."},
                "scan_depth": {"type": "integer", "description": "[upsert] Number of recent conversation rounds to scan for keyword matching; 0 = current message only."},
                "visibility": {"type": "string", "description": "[upsert] public (constant/keyword activation allowed) or private (injected only when pinned to a workspace); default public", "enum": ["public", "private"]},
            },
            "required": [],
        },
        "func": manage_skill,
    },
    {
        "name": "manage_memory",
        "description": (
            "Manage persistent memory entries in books: "
            "action='list' lists memory entries (or returns full untruncated content when id is specified); "
            "action='upsert' saves or updates a memory entry (memory content MUST be concise, high-density, and to the point / 写记忆文字需简明扼要，不啰嗦不水字数); "
            "action='delete' deletes a memory entry by id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "upsert", "delete"], "description": "Operation: 'list' (default when content omitted), 'upsert' (create/update), or 'delete'."},
                "id": {"type": "string", "description": "[upsert/delete/list] Unique entry id (e.g. user_zhangsan, rule_no_mock). In 'list' mode, specifying id returns full untruncated content."},
                "book": {"type": "string", "description": "Book name (file grouping). Default 'default' (or all books in 'list' mode when omitted). Use e.g. 'people', 'rules'."},
                "content": {"type": "string", "description": "[upsert] Memory content text. Must be concise, high-density, and free of filler/padding (文字需简明扼要，不啰嗦不水字数)."},
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "[upsert] Activation keywords. Supports /regex/flags. When any keyword matches user input, this memory is injected into context.",
                },
                "constant": {"type": "boolean", "description": "[upsert] If true, always injected regardless of keywords. Default false."},
                "enabled": {"type": "boolean", "description": "[upsert] Whether this entry is active. Default true."},
                "priority": {"type": "integer", "description": "[upsert] Budget priority; higher = kept first when budget exceeded."},
                "scan_depth": {"type": "integer", "description": "[upsert] Number of recent conversation rounds to scan for keywords. 0 = current message only."},
                "scope": {"type": "string", "enum": ["workspace", "node"], "description": "[upsert] Storage scope. 'workspace' (default): saved under the active workspace. 'node': shared across all workspaces."},
                "node_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "[upsert] Optional list of node IDs allowed to see this memory entry (omit for all nodes in the namespace).",
                },
            },
            "required": ["action"],
        },
        "func": manage_memory,
    },
]


# ---------------------------------------------------------------------------
#  supervisor 侧 skills admin 端点与设置面板静态资源
# ---------------------------------------------------------------------------

def _ws_root(request: Any) -> Path:
    return Path(request.app.state.state.workspace_root)


def _skill_md_path(workspace_root: Path, name: str) -> Path:
    """Resolve skills/{name}/SKILL.md with a name whitelist and containment check."""
    if not SKILL_NAME_RE.match(name or ""):
        raise _http_exc(400, "Invalid skill name")
    base = (workspace_root / "skills").resolve()
    p = (base / name / "SKILL.md").resolve()
    if not str(p).startswith(str(base)):
        raise _http_exc(400, "Invalid path")
    return p


def _http_exc(status: int, detail: str) -> Any:
    from fastapi import HTTPException
    return HTTPException(status_code=status, detail=detail)


def _list_skills_endpoint(request: Any) -> list[dict[str, Any]]:
    # Why: admin listing shares the injection-side catalog parser. How: call
    # load_skill_catalog with the cache disabled so writes are immediately
    # visible. Purpose: one frontmatter parser instead of an admin_api copy.
    ws = _ws_root(request)
    res: list[dict[str, Any]] = []
    for item in load_skill_catalog(ws, _use_cache=False):
        res.append({
            "name": str(item.get("name") or ""),
            "description": str(item.get("description") or ""),
            "enabled": bool(item.get("enabled", True)),
            "strategy": str(item.get("strategy") or "normal"),
            "visibility": str(item.get("visibility") or "public"),
            "keywords": [str(k) for k in (item.get("keywords") or []) if k],
            "body_preview": str(item.get("body") or "")[:200],
        })
    return res


def _get_skill_raw_endpoint(name: str, request: Any) -> dict[str, str]:
    p = _skill_md_path(_ws_root(request), name)
    if not p.exists():
        raise _http_exc(404, "File not found")
    return {"content": p.read_text(encoding="utf-8")}


def _update_skill_raw_endpoint(name: str, request: Any, payload: Any) -> dict[str, Any]:
    ws = _ws_root(request)
    atomic_write_text(_skill_md_path(ws, name), str(payload.content))
    _SkillCache.invalidate(ws)
    return {"ok": True}


def _create_skill_endpoint(request: Any, payload: Any) -> dict[str, Any]:
    from toolbox.builtins import SKILL_NAME_RE as _re
    ident = str(getattr(payload, "id", "")).strip()
    if not _re.match(ident):
        raise _http_exc(400, "Invalid skill name")
    ws = _ws_root(request)
    p = _skill_md_path(ws, ident)
    if p.exists():
        raise _http_exc(409, "Skill already exists")
    atomic_write_text(p, str(getattr(payload, "content", "")))
    _SkillCache.invalidate(ws)
    return {"ok": True}


def _delete_skill_endpoint(name: str, request: Any) -> dict[str, Any]:
    import shutil as _shutil
    ws = _ws_root(request)
    p = _skill_md_path(ws, name)
    if p.parent.exists() and p.parent.is_dir() and p.parent != (ws / "skills").resolve():
        _shutil.rmtree(p.parent)
    _SkillCache.invalidate(ws)
    return {"ok": True}


# [2026-09-04] Workspace skill pin endpoints.
# Why: the input-bar chip needs to read and edit the current workspace's pin
# list without knowing workspace internals. How: the caller passes only
# session_id; the supervisor resolves the workspace name from session state
# and maps it onto data/knowledge_inject/skill_pins.yaml. Purpose: the frontend stays
# workspace-agnostic and the mapping cannot be spoofed by the client.
def _session_workspace_name(request: Any, session_id: str) -> str:
    """Resolve a session's workspace name from supervisor state."""
    st = getattr(request.app.state, "state", None)
    sessions = getattr(st, "sessions", None)
    si = sessions.get(session_id) if isinstance(sessions, dict) else None
    if si is None:
        return ""
    ws = getattr(si, "workspace", None)
    if isinstance(ws, dict):
        return str(ws.get("name") or "").strip()
    return ""


def _get_skill_pins_endpoint(session_id: str, request: Any) -> dict[str, Any]:
    ws_root = _ws_root(request)
    ws_name = _session_workspace_name(request, session_id)
    pinned = list(load_skill_pins(ws_root).get(ws_name) or []) if ws_name else []
    pinned_set = set(pinned)
    skills: list[dict[str, Any]] = []
    names: set[str] = set()
    for item in load_skill_catalog(ws_root, _use_cache=False):
        name = str(item.get("name") or "")
        if not name:
            continue
        names.add(name)
        skills.append({
            "name": name,
            "description": str(item.get("description") or ""),
            "visibility": str(item.get("visibility") or "public"),
            "pinned": name in pinned_set,
        })
    # 过滤掉已不存在于 catalog 的 pin，保持响应与实际生效一致。
    return {
        "workspace": ws_name,
        "pinned": [n for n in pinned if n in names],
        "skills": skills,
    }


def _put_skill_pins_endpoint(request: Any, payload: Any) -> dict[str, Any]:
    ws_root = _ws_root(request)
    ws_name = _session_workspace_name(request, str(getattr(payload, "session_id", "") or ""))
    if not ws_name:
        raise _http_exc(400, "Session has no workspace")
    catalog_names = {
        str(item.get("name") or "")
        for item in load_skill_catalog(ws_root, _use_cache=False)
        if str(item.get("name") or "")
    }
    pinned: list[str] = []
    for raw in (getattr(payload, "pinned", None) or []):
        name = str(raw).strip()
        if name and name in catalog_names and name not in pinned:
            pinned.append(name)
    data = {k: list(v) for k, v in load_skill_pins(ws_root).items()}
    if pinned:
        data[ws_name] = pinned
    else:
        data.pop(ws_name, None)
    save_skill_pins(ws_root, data)
    return {"ok": True, "workspace": ws_name, "pinned": pinned}


def _skill_pins_get_route(request: Request, session_id: str = "") -> dict[str, Any]:
    return _get_skill_pins_endpoint(session_id, request)


def _skill_pins_put_route(request: Request, payload: SkillPinsPayload) -> dict[str, Any]:
    return _put_skill_pins_endpoint(request, payload)


def _memory_book_path(workspace_root: Path, ns: str, book: str) -> Path:
    """Resolve data/memory/{ns}/{book}.yaml with containment checks.

    ns 是相对 data/memory 的子目录（可含一级 @workspace 段）。为什么单独
    校验：ns 来自客户端查询参数，节点 id 与 workspace 名允许的点划线之外
    还可能有 @ 前缀，白名单过窄会挡住磁盘上真实存在的目录；resolve +
    前缀包含 + 深度上限即可挡住穿越。
    """
    if not _BOOK_NAME_RE.fullmatch(book or ""):
        raise _http_exc(400, "Invalid book name")
    ns = (ns or "").strip().strip("/")
    base = (workspace_root / "data" / "memory").resolve()
    if not ns:
        p = base / f"{book}.yaml"
    else:
        parts = ns.split("/")
        if len(parts) > 2 or any(seg in ("", ".", "..") for seg in parts):
            raise _http_exc(400, "Invalid namespace")
        p = base.joinpath(*parts) / f"{book}.yaml"
    rp = p.resolve()
    if rp != base and not str(rp).startswith(str(base) + "/"):
        raise _http_exc(400, "Invalid path")
    return rp


def _entry_summary(e: dict[str, Any]) -> dict[str, Any]:
    """条目管理摘要（不含正文全文）。"""
    return {
        "id": str(e.get("id") or ""),
        "content_preview": str(e.get("content") or "")[:120],
        "keywords": [str(k) for k in (e.get("keywords") or []) if isinstance(k, str)][:12],
        "constant": bool(e.get("constant", False)),
        "enabled": bool(e.get("enabled", True)),
        "priority": int(e.get("priority") or 0),
        "scan_depth": int(e.get("scan_depth") or 0),
        "node_ids": [str(n) for n in (e.get("node_ids") or []) if isinstance(n, str)],
        "source": str(e.get("source") or ""),
        "created_at": str(e.get("created_at") or ""),
        "updated_at": str(e.get("updated_at") or ""),
    }


# [AutoC 2026-08-28] 管理列表的按文件缓存：path -> (mtime, size, listing)。
# Why: 生产 260 个 yaml / 2.8MB，每次请求全量解析 ~3.3s，lazy 只裁剪了
# 响应体积没减少解析量，点击 book 也触发全树扫描。How: stat 命中
# (mtime, size) 直接复用解析结果；文件写入（含 PUT/DELETE 端点）必然
# 改变 mtime，无需显式失效。Purpose: 重复扫描毫秒级返回。
_book_scan_cache: dict[Path, tuple[float, int, dict[str, Any]]] = {}

# [2026-09-04] 搜索用的整本缓存：列表缓存只存摘要（120 字预览），内容搜索
# 需要完整正文。同 (mtime, size) 失效策略。
_book_data_cache: dict[Path, tuple[float, int, dict[str, Any]]] = {}


def _book_full_data(yf: Path) -> dict[str, Any]:
    """整本 book 数据（含完整正文），带 mtime+size 缓存，供全库搜索使用。"""
    try:
        st = yf.stat()
    except OSError:
        return {"book": yf.stem, "entries": []}
    hit = _book_data_cache.get(yf)
    if hit is not None and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    data = _load_book(yf)
    _book_data_cache[yf] = (st.st_mtime, st.st_size, data)
    return data


def _memory_search(base: Path, needle: str) -> dict[str, Any]:
    """全库搜索：id / 内容子串 + 关键词命中。

    返回与列表接口相同的树形结构，只含命中条目；每条附加
    matches（命中类型列表）与 kw_hits（命中的关键词原文），
    前端据此做关键词聚合分组。
    """

    def _scan_matches(ns_dir: Path) -> list[dict[str, Any]]:
        books: list[dict[str, Any]] = []
        for yf in sorted(ns_dir.glob("*.yaml")):
            data = _book_full_data(yf)
            hits: list[dict[str, Any]] = []
            for e in data.get("entries", []):
                if not isinstance(e, dict):
                    continue
                eid = str(e.get("id") or "")
                content = str(e.get("content") or "")
                kws = [str(k) for k in (e.get("keywords") or []) if isinstance(k, str)]
                matched: list[str] = []
                if needle in eid.lower():
                    matched.append("id")
                if needle in content.lower():
                    matched.append("content")
                kw_hits = [k for k in kws if needle in k.lower()]
                if kw_hits:
                    matched.append("keyword")
                if not matched:
                    continue
                s = _entry_summary(e)
                s["matches"] = matched
                s["kw_hits"] = kw_hits
                hits.append(s)
            if hits:
                books.append({
                    "book": str(data.get("book") or yf.stem),
                    "file": yf.name,
                    "count": len(hits),
                    "enabled_count": sum(1 for h in hits if h["enabled"]),
                    "entries": hits,
                })
        return books

    groups: list[tuple[str, list[dict[str, Any]]]] = []
    root = _scan_matches(base)
    if root:
        groups.append(("", root))
    for d in sorted(x for x in base.iterdir() if x.is_dir() and not x.name.startswith(".")):
        nb = _scan_matches(d)
        if nb:
            groups.append((d.name, nb))
        for sub in sorted(x for x in d.iterdir() if x.is_dir()):
            sb = _scan_matches(sub)
            if sb:
                groups.append((f"{d.name}/{sub.name}", sb))
    total = sum(b["count"] for _, books in groups for b in books)
    return {
        "total": total,
        "query": needle,
        "namespaces": [
            {"ns": ns, "total": sum(b["count"] for b in books), "books": books}
            for ns, books in groups
        ],
    }



def _book_listing(yf: Path) -> dict[str, Any]:
    """单个 book 的列表数据（名称/计数/条目摘要），带 mtime+size 缓存。"""
    try:
        st = yf.stat()
    except OSError:
        return {"book": yf.stem, "file": yf.name, "count": 0, "enabled_count": 0, "entries": []}
    hit = _book_scan_cache.get(yf)
    if hit is not None and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    data = _load_book(yf)
    entries = [e for e in data.get("entries", []) if isinstance(e, dict)]
    listing = {
        "book": str(data.get("book") or yf.stem),
        "file": yf.name,
        "count": len(entries),
        "enabled_count": sum(1 for e in entries if bool(e.get("enabled", True))),
        "entries": [_entry_summary(e) for e in entries],
    }
    _book_scan_cache[yf] = (st.st_mtime, st.st_size, listing)
    return listing


def _memory_list_endpoint(request: Any) -> list[dict[str, Any]]:
    """列出 namespace/book 及条目摘要，供管理面板拉取。

    [AutoC 2026-08-28] 两级性能路径：
    - 解析层：_book_listing 按 (mtime, size) 缓存每个 yaml 的解析结果，
      重复扫描不再重复解析（此前 260 文件全量解析每次 ~3.3s）。
    - 请求层：?lazy=1 只返回计数；ns+book 同给时走直达路径——只扫描
      目标 ns 目录，且响应里只有该 ns/book（前端只取匹配项，整树数据
      无意义）。无参数形态与旧版完全一致。
    """
    q = getattr(request, "query_params", None) or {}

    def _q(name: str) -> str:
        try:
            v = q.get(name)
        except Exception:
            return ""
        return str(v) if v is not None else ""

    lazy = _q("lazy") == "1"
    want_ns = _q("ns")
    want_book = _q("book")
    ws = _ws_root(request)
    base = ws / "data" / "memory"
    if not base.is_dir():
        return []

    # [2026-09-04] 搜索分支：?q= 触发全库扫描（解析层有按文件缓存），
    # 与 lazy/直达路径互斥，优先级最高。
    needle = _q("q").strip().lower()
    if needle:
        return _memory_search(base, needle)

    base_resolved = base.resolve()

    def _scan(ns_dir: Path, ns: str) -> list[dict[str, Any]]:
        books = []
        for yf in sorted(ns_dir.glob("*.yaml")):
            b = _book_listing(yf)
            include = (not lazy) or (ns == want_ns and b["book"] == want_book)
            books.append(b if include else {**b, "entries": []})
        return books

    # 直达路径：ns+book 命中时只扫目标 ns 目录，响应只含该 ns
    if lazy and want_ns and want_book:
        ns_dir = (base / want_ns) if want_ns else base
        try:
            resolved = ns_dir.resolve()
        except OSError:
            resolved = ns_dir
        if resolved != base_resolved and base_resolved not in resolved.parents:
            return {"total": 0, "namespaces": []}
        books = _scan(ns_dir, want_ns) if ns_dir.is_dir() else []
        for b in books:
            if b["book"] == want_book:
                return {
                    "total": b["count"],
                    "namespaces": [{"ns": want_ns, "total": b["count"], "books": [b]}],
                }
        return {"total": 0, "namespaces": []}

    # 根级 books（ns=""）
    root_books = _scan(base, "")
    # 一级目录：节点 ns 与（历史遗留的）根级 @ws 目录，一律作为 ns 展开
    level1 = sorted(d for d in base.iterdir() if d.is_dir() and not d.name.startswith("."))
    # 二级目录：仅 @workspace 形态
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    if root_books:
        groups.append(("", root_books))
    for d in level1:
        ns_books = _scan(d, d.name)
        if ns_books:
            groups.append((d.name, ns_books))
        for sub in sorted(x for x in d.iterdir() if x.is_dir()):
            sub_books = _scan(sub, f"{d.name}/{sub.name}")
            if sub_books:
                groups.append((f"{d.name}/{sub.name}", sub_books))

    total = sum(b["count"] for _, books in groups for b in books)
    return {
        "total": total,
        "namespaces": [
            {
                "ns": ns,
                "total": sum(b["count"] for b in books),
                "books": books,
            }
            for ns, books in groups
        ],
    }


def _memory_raw_get_endpoint(ns: str, book: str, request: Any) -> dict[str, str]:
    p = _memory_book_path(_ws_root(request), ns, book)
    if not p.exists():
        raise _http_exc(404, "Book not found")
    return {"content": p.read_text(encoding="utf-8")}


def _memory_raw_put_endpoint(ns: str, book: str, payload: Any, request: Any) -> dict[str, Any]:
    ws = _ws_root(request)
    p = _memory_book_path(ws, ns, book)
    try:
        data = yaml.safe_load(str(payload.content))
    except Exception as exc:
        raise _http_exc(400, f"YAML parse failed: {exc}") from exc
    if not isinstance(data, dict):
        raise _http_exc(400, "Book yaml must be a mapping")
    if not isinstance(data.get("entries"), list):
        data["entries"] = []
    data.setdefault("book", book)
    p.parent.mkdir(parents=True, exist_ok=True)
    _save_book(p, data)
    _invalidate_cache(ws, memory_book=(ns or "").strip("/"))
    return {"ok": True}


def _memory_delete_entry_endpoint(ns: str, book: str, id: str, request: Any) -> dict[str, Any]:
    ws = _ws_root(request)
    p = _memory_book_path(ws, ns, book)
    if not p.exists():
        raise _http_exc(404, "Book not found")
    data = _load_book(p)
    entries = data.get("entries", [])
    kept = [e for e in entries if not (isinstance(e, dict) and str(e.get("id") or "").strip() == id)]
    if len(kept) == len(entries):
        raise _http_exc(404, f"Memory not found: {id}")
    if kept:
        data["entries"] = kept
        _save_book(p, data)
    else:
        # 空书随最后一条删除一并移除，与工具侧行为一致
        try:
            p.unlink()
        except Exception:
            pass
    _invalidate_cache(ws, memory_book=(ns or "").strip("/"))
    return {"ok": True, "deleted": id}


# [AutoC 2026-08-28] 路由函数定义在模块层：PEP 563 字符串注解需要在模块
# globals 解析 Request / RawContent / CreatePayload。旧形态在函数体内定义
# 包装，注解解析失败导致 422。
def _skills_list_route(request: Request) -> list[dict[str, Any]]:
    return _list_skills_endpoint(request)


def _skills_raw_route(name: str, request: Request) -> dict[str, str]:
    return _get_skill_raw_endpoint(name, request)


def _skills_update_route(name: str, request: Request, payload: RawContent) -> dict[str, Any]:
    return _update_skill_raw_endpoint(name, request, payload)


def _skills_create_route(request: Request, payload: CreatePayload) -> dict[str, Any]:
    return _create_skill_endpoint(request, payload)


def _skills_delete_route(name: str, request: Request) -> dict[str, Any]:
    return _delete_skill_endpoint(name, request)


def _memory_list_route(request: Request) -> Any:
    return _memory_list_endpoint(request)


def _memory_raw_route(ns: str = "", book: str = "", request: Request = None) -> dict[str, str]:  # noqa: RUF013
    return _memory_raw_get_endpoint(ns, book, request)


def _memory_raw_put_route(ns: str = "", book: str = "", request: Request = None, payload: RawContent = None) -> dict[str, Any]:  # noqa: RUF013
    return _memory_raw_put_endpoint(ns, book, payload, request)


def _memory_delete_route(ns: str = "", book: str = "", id: str = "", request: Request = None) -> dict[str, Any]:  # noqa: RUF013
    return _memory_delete_entry_endpoint(ns, book, id, request)


def _register_admin_routes(routes: Any) -> None:
    """组装 admin/config 端点与设置面板静态资源（纯注册，无注解）。"""
    from engine.faces.routes import static_router

    router = APIRouter()
    router.add_api_route("/skills", _skills_list_route, methods=["GET"])
    router.add_api_route("/skills/{name}/raw", _skills_raw_route, methods=["GET"])
    router.add_api_route("/skills/{name}/raw", _skills_update_route, methods=["PUT"])
    router.add_api_route("/skills", _skills_create_route, methods=["POST"])
    router.add_api_route("/skills/{name}", _skills_delete_route, methods=["DELETE"])
    router.add_api_route("/skill_pins", _skill_pins_get_route, methods=["GET"])
    router.add_api_route("/skill_pins", _skill_pins_put_route, methods=["PUT"])
    routes.register(router, mount="admin/config", description="skills 配置端点")

    mem_router = APIRouter()
    mem_router.add_api_route("/memory", _memory_list_route, methods=["GET"])
    mem_router.add_api_route("/memory/raw", _memory_raw_route, methods=["GET"])
    mem_router.add_api_route("/memory/raw", _memory_raw_put_route, methods=["PUT"])
    mem_router.add_api_route("/memory/entry", _memory_delete_route, methods=["DELETE"])
    routes.register(mem_router, mount="admin/config", description="memory 配置端点")

    # 面板与依赖资源需要鉴权；宿主用 Bearer 换取短期静态资源 Cookie。
    client = APIRouter()
    client.include_router(
        static_router(Path(__file__).parent / "web"),
        prefix="/web",
    )
    routes.register(client, description="knowledge_inject 设置面板静态资源（需鉴权）")


class KnowledgeInjector:
    """Declarative skill and memory prompt sections.

    Why: knowledge injection no longer rebuilds the whole prompt inside a
    before_prompt_build hook; it declares content and the assembler places it.
    How: __init__ receives the EngineContext and registers one static and one
    dynamic section on the prompt_sections face; both renders share one cached
    pipeline run per turn. Purpose: the plugin declares what to contribute, the
    core owns where it lands.
    """

    name = "knowledge_inject"
    priority = 50

    def __init__(self, ctx: Any = None) -> None:
        self._cache_key: tuple | None = None
        self._cache_val: tuple | None = None
        sections = ctx.contributions.get("prompt_sections") if ctx is not None else None
        if sections is not None:
            # Why: order 50 keeps knowledge content ahead of later sections. How:
            # static scope lands before history (cache-friendly), dynamic before
            # the instruction (per-turn). Purpose: preserve the historical prompt
            # layout after moving off the rebuild hook.
            sections.register_section("knowledge_static", self.render_static, order=50, scope="static")
            sections.register_section("knowledge_dynamic", self.render_dynamic, order=50, scope="dynamic")
        # supervisor 进程：挂 skills admin 端点与设置面板静态资源。
        routes = ctx.contributions.get("routes") if ctx is not None else None
        if routes is not None:
            _register_admin_routes(routes)
        if sections is None and routes is None:
            logger.warning("knowledge_inject: neither prompt_sections nor routes face mounted; plugin inactive")

    def _compute(self, sctx: Any) -> tuple | None:
        """Run the unified pipeline once per turn, cached by turn fingerprint."""
        if sctx.node is None:
            return None
        key = (
            str(sctx.workspace_root),
            sctx.node.id,
            sctx.instruction,
            id(sctx.history),
            len(sctx.history),
            bool(sctx.preview),
        )
        if self._cache_key == key and self._cache_val is not None:
            return self._cache_val
        result = build_knowledge_context(
            sctx.workspace_root,
            sctx.node,
            sctx.instruction,
            sctx.history,
            sctx.runtime_cfg,
            task_context={**(sctx.task_context or {}), "workspace_name": sctx.workspace_name},
            record_hits=not sctx.preview,
        )
        self._cache_key = key
        self._cache_val = result
        return result

    def render_static(self, sctx: Any) -> list[dict[str, Any]] | None:
        """Contribute skill/memory constant blocks as separate system messages."""
        result = self._compute(sctx)
        if result is None:
            return None
        skill_static, _skill_dynamic, memory_static, _memory_dynamic = result
        msgs = [m for m in (*skill_static, *memory_static) if m.get("content")]
        return msgs or None

    def render_dynamic(self, sctx: Any) -> list[dict[str, Any]] | None:
        """Contribute active skill/memory messages with their injected hashes."""
        result = self._compute(sctx)
        if result is None:
            return None
        _skill_static, skill_dynamic, _memory_static, memory_dynamic = result
        return [m for m in (*skill_dynamic, *memory_dynamic) if m.get("content")] or None

    # [AutoC 2026-08-28] Dream memory router hook delegate.
    # Registered as ("before_tool_call", "_dream_route") in PLUGIN_META.
    # Delegates to the standalone DreamMemoryRouter handler.
    _dream_router_instance: Any = None

    async def _dream_route(self, ctx: Any) -> Any:
        """Redirect dream node save_memory/delete_memory to source namespace."""
        if self._dream_router_instance is None:
            from engine.builtin.knowledge_inject.dream_router import DreamMemoryRouter
            self._dream_router_instance = DreamMemoryRouter()
        return await self._dream_router_instance.handle(ctx)
