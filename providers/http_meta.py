"""HTTP metadata of a failed provider call, recorded in ``provider_meta["http"]``.

Every provider error path goes through ``http_failure`` (a response arrived) or
``transport_failure`` (the request never got a response), so failure
classification and request auditing read one shape. Request headers are never
recorded; response header values are length-capped.
"""
from __future__ import annotations

import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

from .base import ProviderResponse

_MAX_VALUE = 200
_MAX_RETRY_AFTER = 7 * 86400.0
_REQUEST_ID_HEADERS = (
    "x-request-id", "request-id", "x-amzn-requestid", "x-goog-request-id", "cf-ray",
)


def parse_retry_after(raw: Any, *, now: float | None = None) -> float | None:
    """Seconds from a ``Retry-After`` value: delta-seconds or an HTTP date."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            until = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if until is None:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        seconds = until.timestamp() - (time.time() if now is None else now)
    if not math.isfinite(seconds):
        return None
    return round(min(max(0.0, seconds), _MAX_RETRY_AFTER), 3)


def _header(headers: Any, name: str) -> str:
    try:
        value = headers.get(name)
    except Exception:
        return ""
    return str(value)[:_MAX_VALUE] if value else ""


def response_meta(resp: Any, *, body: bytes | None = None, now: float | None = None) -> dict[str, Any]:
    """Status, retry-after, upstream request id, content type and body size of a response."""
    headers = getattr(resp, "headers", None) or {}
    if body is None:
        try:
            body = resp.content
        except Exception:
            body = None
    body_bytes = len(body) if body is not None else None
    if body_bytes is None:
        try:
            body_bytes = int(_header(headers, "content-length") or 0) or None
        except ValueError:
            body_bytes = None
    request_id = ""
    for name in _REQUEST_ID_HEADERS:
        request_id = _header(headers, name)
        if request_id:
            break
    try:
        status = int(getattr(resp, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    return {
        "status": status,
        "retry_after": parse_retry_after(_header(headers, "retry-after") or None, now=now),
        "upstream_request_id": request_id,
        "content_type": _header(headers, "content-type"),
        "body_bytes": body_bytes,
    }


def http_failure(resp: Any, error: str, *, body: bytes | None = None, status_code: int | None = None,
                 **fields: Any) -> ProviderResponse:
    """A failed call that got an HTTP response (error status, or an error inside a 200 body/stream)."""
    meta = dict(fields.pop("provider_meta", None) or {})
    meta["http"] = response_meta(resp, body=body)
    status = status_code if status_code is not None else meta["http"]["status"]
    fields.setdefault("inline_data", [])
    return ProviderResponse(ok=False, error=error, status_code=status, provider_meta=meta, **fields)


def transport_failure(exc: BaseException, error: str | None = None) -> ProviderResponse:
    """A call that raised before or while receiving the response: status 0, exception type recorded."""
    return ProviderResponse(
        ok=False,
        error=error or str(exc) or type(exc).__name__,
        status_code=0,
        inline_data=[],
        provider_meta={"transport_error": type(exc).__name__},
    )
