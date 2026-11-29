"""配置变更审计：谁、在哪个管理接口、改了哪些文件的哪些键。

唯一采集点是 ``clonoth_fs``：状态文件只经它写入（tests/test_no_raw_state_writes.py
守住这一点），所以不需要快照、不需要轮询，也不需要被监视文件清单。

- ``ConfigAuditMiddleware``（纯 ASGI）对 ``AUDITED_PREFIXES`` 下的写请求建立一个
  ``ChangeScope``，用 ``clonoth_fs.observe_writes`` 装到当前上下文；路由处理（含线程池）
  里的每次 ``atomic_write_*`` / ``remove_file`` 都登记到它，首次触及某文件时读取旧内容。
- 响应 2xx 且确有改动时追加**一条** ``config_changed`` 事件（会话 ``__system__``，
  随事件日志轮转）；4xx/5xx 丢弃。请求结束后的迟到写入不再登记。
- 差异：YAML/JSON 扁平化到 ``MAX_DEPTH`` 层、最多 ``MAX_KEYS`` 个键，非密钥标量记
  ``old``/``new``（各不超过 ``MAX_VALUE_CHARS`` 字）；键名像密钥的只记 ``secret: true``；
  值像密钥的打码；其他文本（工具 ``.py``、技能 ``.md``）只记增删行数与新内容 sha12。

手工编辑配置文件不在审计范围（不轮询）。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Any

import yaml
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import clonoth_fs

from .auth import request_actor
from .eventlog import SYSTEM_SESSION_ID, EventLog

EVENT_TYPE = "config_changed"
WRITE_METHODS = frozenset({"PUT", "POST", "PATCH", "DELETE"})
# 配置类管理接口；/v1/admin/restart 等操作类接口写的是运行标记，不算配置修改。
AUDITED_PREFIXES = ("/v1/config/", "/v1/admin/config/", "/v1/admin/auth/", "/v1/plugins/")
MAX_DEPTH = 4
MAX_KEYS = 40
MAX_VALUE_CHARS = 120
MAX_FILE_BYTES = 2 * 1024 * 1024
MASK = "***"

# 键名任一段像密钥（前后不能紧跟字母，所以 max_tokens、tokenizer 不算）
_SECRET_KEY_RE = re.compile(
    r"(?<![a-z])(api_?key|apikey|token|secret|password|passwd|authorization|cookie|private(_?key)?)(?![a-z])", re.I,
)
_SECRET_PREFIX_RE = re.compile(r"^(sk|rk|pk|ak|ghp|gho|ghs|xox[abps]|AIza)[-_][A-Za-z0-9_\-]{8,}|^AIza[0-9A-Za-z_\-]{20,}")
_RANDOM_RE = re.compile(r"^[A-Za-z0-9+/=_\-.]{32,}$")
_STRUCTURED = {".yaml": "yaml", ".yml": "yaml", ".json": "json"}


def _looks_secret_value(value: str) -> bool:
    s = value.strip()
    if _SECRET_PREFIX_RE.match(s):
        return True
    # ≥32 位、无空白、字母数字混杂：按随机串处理（URL、路径含 / 与 : 外的结构字符时多数不匹配）
    return bool(_RANDOM_RE.match(s)) and any(c.isdigit() for c in s) and any(c.isalpha() for c in s)


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))


def _redact(value: Any) -> Any:
    """Copy with secret-keyed values and secret-looking strings masked (for subtrees shown as values)."""
    if isinstance(value, dict):
        return {k: (MASK if _is_secret_key(str(k)) and value[k] not in (None, "") else _redact(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str) and _looks_secret_value(value):
        return MASK
    return value


def _show(value: Any) -> Any:
    value = _redact(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= MAX_VALUE_CHARS else text[: MAX_VALUE_CHARS - 1] + "…"


def _segment(index: int, item: Any) -> str:
    if isinstance(item, dict):
        ident = item.get("id", item.get("name"))
        if isinstance(ident, (str, int)) and str(ident):
            return f"[{ident}]"
    return f"[{index}]"


def _flatten(value: Any, prefix: str = "", depth: int = 0) -> dict[str, Any]:
    """Leaves keyed by dotted path; containers below MAX_DEPTH stay whole (compared as values)."""
    if depth >= MAX_DEPTH or not isinstance(value, (dict, list)) or not value:
        return {prefix: value}
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for k, v in value.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k), depth + 1))
    else:
        for i, v in enumerate(value):
            out.update(_flatten(v, f"{prefix}{_segment(i, v)}", depth + 1))
    return out


def key_changes(old: Any, new: Any) -> tuple[list[dict[str, Any]], int]:
    """Key-level diff of two parsed documents: (first MAX_KEYS changes, total changed keys)."""
    before = _flatten(old) if old is not None else {}
    after = _flatten(new) if new is not None else {}
    changes: list[dict[str, Any]] = []
    total = 0
    for key in list(dict.fromkeys([*before, *after])):
        if key in before and key in after and before[key] == after[key]:
            continue
        total += 1
        if len(changes) >= MAX_KEYS:
            continue
        entry: dict[str, Any] = {"key": key or "(root)"}
        if key not in before:
            entry["op"] = "add"
        elif key not in after:
            entry["op"] = "remove"
        if _is_secret_key(key):
            entry["secret"] = True
        else:
            if key in before:
                entry["old"] = _show(before[key])
            if key in after:
                entry["new"] = _show(after[key])
        changes.append(entry)
    return changes, total


def _parse(kind: str, text: str) -> Any:
    return yaml.safe_load(text) if kind == "yaml" else json.loads(text)


def file_change(rel: str, old: str | None, new: str | None) -> dict[str, Any] | None:
    """One file's audit entry, or None when the content did not change."""
    if old == new:
        return None
    op = "create" if old is None else "delete" if new is None else "update"
    entry: dict[str, Any] = {"file": rel, "op": op}
    kind = _STRUCTURED.get(Path(rel).suffix.lower())
    if kind:
        try:
            old_doc = _parse(kind, old) if old is not None else None
            new_doc = _parse(kind, new) if new is not None else None
        except Exception:
            kind = None
        else:
            if op == "delete":
                return entry
            changes, total = key_changes(old_doc, new_doc)
            if not total:
                return None  # 仅格式/注释变化
            entry["changes"] = changes
            if total > len(changes):
                entry["changed_keys"] = total
            return entry
    old_lines = (old or "").splitlines()
    new_lines = (new or "").splitlines()
    added = removed = 0
    for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    entry["lines_added"], entry["lines_removed"] = added, removed
    if new is not None:
        entry["sha12"] = hashlib.sha256(new.encode("utf-8")).hexdigest()[:12]
    return entry


def _read_current(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return f"<{path.stat().st_size} bytes>"
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return "<unreadable>"


class ChangeScope:
    """One admin write request: the original and latest content of every file it touched."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._files: dict[Path, list[str | None]] = {}  # path -> [original, latest]
        self.closed = False

    def observe(self, path: Path, text: str | None) -> None:
        try:
            resolved = path.resolve()
            with self._lock:
                if self.closed:
                    return
                if resolved not in self._files:
                    self._files[resolved] = [_read_current(resolved), None]
                self._files[resolved][1] = text
        except Exception:
            pass  # 审计不得影响写入

    def _rel(self, path: Path) -> str:
        try:
            return path.relative_to(self._root).as_posix()
        except ValueError:
            return path.as_posix()

    def close(self) -> list[dict[str, Any]]:
        with self._lock:
            self.closed = True
            touched = list(self._files.items())
        files = []
        for path, (old, new) in touched:
            entry = file_change(self._rel(path), old, new)
            if entry is not None:
                files.append(entry)
        return files


def _audited(scope: Scope) -> bool:
    return (
        scope["type"] == "http"
        and scope.get("method") in WRITE_METHODS
        and str(scope.get("path") or "").startswith(AUDITED_PREFIXES)
    )


class ConfigAuditMiddleware:
    def __init__(self, app: ASGIApp, *, eventlog: EventLog, workspace_root: Path) -> None:
        self.app = app
        self.eventlog = eventlog
        self.root = Path(workspace_root).resolve()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _audited(scope):
            await self.app(scope, receive, send)
            return
        change = ChangeScope(self.root)
        status = 0

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        token = clonoth_fs.observe_writes(change.observe)
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            clonoth_fs.reset_observer(token)
            files = change.close()
        if 200 <= status < 300 and files:
            self.eventlog.append(
                session_id=SYSTEM_SESSION_ID, component="supervisor", type_=EVENT_TYPE,
                payload={
                    "actor": request_actor(Request(scope)),
                    "method": scope["method"],
                    "path": scope["path"],
                    "files": files,
                },
            )


def list_changes(eventlog: EventLog, *, limit: int, before_seq: int | None) -> dict[str, Any]:
    """Newest-first ``config_changed`` events with seq < before_seq, one bounded reverse scan.

    ``next_before_seq`` continues the list: the last item when ``limit`` was hit, or
    where the scan budget ran out; None means the oldest history file was reached.
    """
    from .eventlog import EventHistoryGap

    items: list[dict[str, Any]] = []
    next_before: int | None = None
    try:
        for evt in eventlog.iter_before(before_seq):
            if evt.get("type") != EVENT_TYPE:
                continue
            items.append({"seq": evt["seq"], "ts": evt.get("ts"), **(evt.get("payload") or {})})
            if len(items) >= limit:
                next_before = int(evt["seq"])
                break
    except EventHistoryGap as gap:
        next_before = gap.earliest_seq
    return {"items": items, "next_before_seq": next_before}
