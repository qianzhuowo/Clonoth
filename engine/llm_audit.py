"""Request-level LLM audit: one JSON record per provider attempt.

Capture: the LLM httpx client carries ``capture_request`` as a request event
hook, so the record holds the request body exactly as sent by any provider
(including a provider's internal re-send; the last request wins). The hook
only keeps a reference, through a ContextVar set around the attempt.

Write: ``_call_llm_with_retry`` calls ``Attempt.finish`` once per attempt; it is
the only writer. Records go to ``<workspace>/data/llm_audits/YYYYMMDD/<id>.json``,
serialised and written in a worker thread. ``engine.data_cleanup`` enforces the
age and total size limits.

Never recorded: request headers, secret-looking keys, secret URL parameters,
base64 / data-URI content (only type, size and a hash prefix).
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from clonoth_fs import atomic_write_text

log = logging.getLogger(__name__)

SCHEMA = 1
DIR_NAME = "llm_audits"
MODES = ("off", "errors", "all")
REDACTED = "[REDACTED]"
_ERROR_CHARS = 2000
_TEXT_HEAD_CHARS = 2000
_BREAKER_SEC = 600.0

_SECRET_KEYS = frozenset({
    "api_key", "apikey", "api-key", "x-api-key", "x-goog-api-key", "key",
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "access_token", "refresh_token", "id_token", "client_secret", "secret", "password",
    "token", "sig", "signature",
})
_MIME_KEYS = ("mimeType", "mime_type", "media_type", "content_type")
_DATA_URI_RE = re.compile(r"^data:([\w.+/-]+)?(?:;[\w=.-]+)*;base64,", re.I)
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/_=\-\s]+$")
_MIN_BASE64 = 512
_BLOB_KEYS = frozenset({"data", "b64_json", "base64", "bytes", "image", "audio", "file_data"})
_MESSAGE_LIST_KEYS = ("messages", "contents", "input")


@dataclass(frozen=True)
class AuditConfig:
    mode: str = "errors"
    max_field_chars: int = 20000
    max_record_kb: int = 512
    max_total_mb: int = 200
    max_age_hours: float = 72.0
    max_files_per_day: int = 2000

    @classmethod
    def from_runtime(cls, runtime_cfg: dict[str, Any] | None) -> "AuditConfig":
        from clonoth_runtime import get_float, get_int, get_str

        cfg = runtime_cfg or {}
        mode = get_str(cfg, "engine.audit.mode", "errors").strip().lower()
        if mode not in MODES:
            log.warning("engine.audit.mode=%r is not one of %s; using errors", mode, MODES)
            mode = "errors"
        return cls(
            mode=mode,
            max_field_chars=get_int(cfg, "engine.audit.max_field_chars", 20000, min_value=200),
            max_record_kb=get_int(cfg, "engine.audit.max_record_kb", 512, min_value=16),
            max_total_mb=get_int(cfg, "engine.audit.max_total_mb", 200, min_value=0),
            max_age_hours=get_float(cfg, "engine.audit.max_age_hours", 72.0, min_value=0.0),
            max_files_per_day=get_int(cfg, "engine.audit.max_files_per_day", 2000, min_value=1),
        )


def audit_dir(workspace_root: Any) -> Path:
    return Path(workspace_root).resolve() / "data" / DIR_NAME


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

_current: contextvars.ContextVar["Attempt | None"] = contextvars.ContextVar("llm_audit_attempt", default=None)


async def capture_request(request: Any) -> None:
    """httpx request event hook of the LLM client: remember the outgoing request."""
    attempt = _current.get()
    if attempt is not None:
        attempt.request = request


# ---------------------------------------------------------------------------
# Redaction and size limits
# ---------------------------------------------------------------------------

def _sha16(data: str | bytes) -> str:
    raw = data.encode("utf-8", "surrogatepass") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()[:16]


def redact_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    query = urlencode([(k, REDACTED if k.lower() in _SECRET_KEYS else v)
                       for k, v in parse_qsl(parts.query, keep_blank_values=True)])
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def _omit_blob(value: str, mime: str) -> dict[str, Any]:
    return {"omitted": mime or "base64", "bytes": len(value), "sha256": _sha16(value)}


def _clip(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    half = max(1, limit // 2)
    return (f"{value[:half]}…[truncated {len(value)} chars, sha256={_sha16(value)}]…"
            f"{value[-half:]}")


def redact(value: Any, max_field_chars: int, *, mime: str = "", blob: bool = False) -> Any:
    """Copy of a request/response value safe to write to disk.

    Data URIs are always replaced; bare base64 only where a field carries binary
    data (a ``data``-like key, or next to a MIME type key).
    """
    if isinstance(value, dict):
        sibling_mime = next((str(value[k]) for k in _MIME_KEYS if isinstance(value.get(k), str)), "")
        out: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _SECRET_KEYS and isinstance(v, (str, int, float)) and v != "":
                out[k] = REDACTED
            else:
                out[k] = redact(v, max_field_chars, mime=sibling_mime,
                                blob=bool(sibling_mime) or str(k).lower() in _BLOB_KEYS)
        return out
    if isinstance(value, list):
        return [redact(v, max_field_chars, mime=mime, blob=blob) for v in value]
    if isinstance(value, str):
        m = _DATA_URI_RE.match(value)
        if m:
            return _omit_blob(value, m.group(1) or mime)
        if blob and len(value) >= _MIN_BASE64 and _BASE64_RE.match(value):
            return _omit_blob(value, mime)
        return _clip(value, max_field_chars)
    return value


def _size(record: dict[str, Any]) -> int:
    return len(json.dumps(record, ensure_ascii=False, default=str).encode("utf-8"))


def fit_record(record: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Fold the oldest messages of the request until the record fits ``max_bytes``."""
    if _size(record) <= max_bytes:
        return record
    payload = record.get("request", {}).get("payload")
    items = None
    if isinstance(payload, dict):
        items = next((payload[k] for k in _MESSAGE_LIST_KEYS if isinstance(payload.get(k), list)), None)
    if items:
        for i in range(len(items) - 1):
            item = items[i]
            role = item.get("role") if isinstance(item, dict) else None
            items[i] = {"folded": True, "role": role, "bytes": len(json.dumps(item, ensure_ascii=False, default=str))}
            if _size(record) <= max_bytes:
                return record
    if _size(record) > max_bytes:
        size = len(json.dumps(payload, ensure_ascii=False, default=str))
        record["request"]["payload"] = {"folded": True, "bytes": size}
    if _size(record) > max_bytes:
        record["response"] = {"folded": True}
    return record


# ---------------------------------------------------------------------------
# Writer (process-wide state: daily counts, failure breaker)
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_day_counts: dict[Path, int] = {}
_full_days: set[Path] = set()
_broken_until = 0.0


def _write_sync(root: Path, day: str, name: str, record: dict[str, Any], cfg: AuditConfig) -> Path | None:
    global _broken_until
    if time.monotonic() < _broken_until:
        return None
    day_dir = root / day
    try:
        with _lock:
            count = _day_counts.get(day_dir)
            if count is None:
                count = sum(1 for _ in day_dir.glob("*.json")) if day_dir.is_dir() else 0
            if count >= cfg.max_files_per_day:
                if day_dir not in _full_days:
                    _full_days.add(day_dir)
                    log.warning("llm audit: %s reached max_files_per_day=%d; skipping", day, cfg.max_files_per_day)
                _day_counts[day_dir] = count
                return None
            _day_counts[day_dir] = count + 1
        data = json.dumps(fit_record(record, cfg.max_record_kb * 1024),
                          ensure_ascii=False, default=str, indent=1)
        path = day_dir / name
        atomic_write_text(path, data)
        return path
    except Exception as exc:
        _broken_until = time.monotonic() + _BREAKER_SEC
        log.warning("llm audit write failed (%s); audit paused for %.0fs", exc, _BREAKER_SEC)
        return None


def record_name(request_id: str) -> str:
    """File name of the audit record for ``request_id`` (also used by the monitor page to find it)."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", request_id)[:160] + ".json"


# ---------------------------------------------------------------------------
# Per-attempt handle
# ---------------------------------------------------------------------------

class LlmAudit:
    """Audit settings of one inference loop; ``None`` on the loop state when off."""

    def __init__(self, workspace_root: Any, cfg: AuditConfig) -> None:
        self.root = audit_dir(workspace_root)
        self.cfg = cfg

    @classmethod
    def from_config(cls, workspace_root: Any, runtime_cfg: dict[str, Any] | None) -> "LlmAudit | None":
        cfg = AuditConfig.from_runtime(runtime_cfg)
        return None if cfg.mode == "off" else cls(workspace_root, cfg)

    def attempt(self, **fields: Any) -> "Attempt":
        return Attempt(self, fields)


class Attempt:
    def __init__(self, audit: LlmAudit, fields: dict[str, Any]) -> None:
        self.audit = audit
        self.fields = fields
        self.request: Any = None
        self.started_at = datetime.now(timezone.utc)
        self._t0 = time.monotonic()

    @contextmanager
    def observing(self) -> Iterator[None]:
        """Tasks created inside this block report their HTTP request to this attempt."""
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)

    async def finish(self, resp: Any, failure: Any, *, first_output_ms: float | None = None) -> Path | None:
        """Write the record (``errors`` mode: failures only). Never raises."""
        if self.audit.cfg.mode == "errors" and failure is None:
            self.request = None
            return None
        elapsed_ms = round((time.monotonic() - self._t0) * 1000, 1)
        try:
            return await asyncio.to_thread(self._write, resp, failure, elapsed_ms, first_output_ms)
        except Exception as exc:  # pragma: no cover - _write_sync already guards IO
            log.warning("llm audit failed: %s", exc)
            return None
        finally:
            self.request = None

    def _write(self, resp: Any, failure: Any, elapsed_ms: float, first_output_ms: float | None) -> Path | None:
        record = self.build(resp, failure, elapsed_ms, first_output_ms)
        return _write_sync(self.audit.root, self.started_at.strftime("%Y%m%d"),
                           record_name(str(record["request_id"] or "request")), record, self.audit.cfg)

    def build(self, resp: Any, failure: Any, elapsed_ms: float, first_output_ms: float | None) -> dict[str, Any]:
        limit = self.audit.cfg.max_field_chars
        meta = getattr(resp, "provider_meta", None) or {}
        http = meta.get("http") if isinstance(meta.get("http"), dict) else {}
        payload: Any = None
        url = ""
        body_bytes = None
        if self.request is not None:
            url = redact_url(str(self.request.url))
            try:
                body = self.request.content
                body_bytes = len(body)
                payload = redact(json.loads(body), limit)
            except Exception as exc:
                payload = {"unreadable": type(exc).__name__}
        tool_calls = [
            {"id": tc.id, "name": tc.name, "arguments": redact(tc.arguments, limit)}
            for tc in (getattr(resp, "tool_calls", None) or [])
        ]
        return {
            "schema": SCHEMA,
            **self.fields,
            "started_at": self.started_at.isoformat(),
            "elapsed_ms": elapsed_ms,
            "first_output_ms": first_output_ms,
            "outcome": {
                "ok": bool(getattr(resp, "ok", False)) and failure is None,
                "failure_kind": failure.kind if failure is not None else "",
                "deadline_kind": meta.get("deadline_kind", ""),
                "retry_after_sec": failure.retry_after_sec if failure is not None else None,
                "status_code": getattr(resp, "status_code", None),
                "transport_error": meta.get("transport_error", ""),
                "error": (str(getattr(resp, "error", "") or ""))[:_ERROR_CHARS],
            },
            "http": {
                "url": url,
                "request_body_bytes": body_bytes,
                "status": http.get("status"),
                "upstream_request_id": http.get("upstream_request_id", ""),
                "content_type": http.get("content_type", ""),
                "response_body_bytes": http.get("body_bytes"),
            },
            "request": {"payload": payload},
            "response": {
                "text_head": (str(getattr(resp, "text", "") or ""))[:_TEXT_HEAD_CHARS],
                "tool_calls": tool_calls,
                "usage": getattr(resp, "usage", None) or {},
            },
        }
