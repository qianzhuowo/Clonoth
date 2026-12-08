"""The single answer to "what was this failure and what happens next".

``classify`` names the failure; the kind decides whether the same channel is
retried and whether the fallback chain takes over. ``retry_delay`` decides how
long to wait before that retry. Every caller (the inference retry loop, the
fallback plugin, the channel cooldown) reads these two functions only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

CONNECTION = "connection"
TIMEOUT = "timeout"
DEADLINE = "deadline"
RATE_LIMIT = "rate_limit"
DAILY_QUOTA = "daily_quota"
BILLING = "billing"
COOLDOWN = "cooldown"
UPSTREAM = "upstream"
AUTH = "auth"
NOT_FOUND = "not_found"
CONTENT_POLICY = "content_policy"
BAD_RESPONSE = "bad_response"
# A thought signature replayed from history was rejected. The inference loop
# strips all signatures and resends once on the same channel
# (engine.inference.thought_signatures); if that fails too, the fallback chain.
BAD_SIGNATURE = "bad_signature"
TOO_LONG = "too_long"
INVALID_REQUEST = "invalid_request"
EMPTY = "empty"

KINDS = frozenset({
    CONNECTION, TIMEOUT, DEADLINE, RATE_LIMIT, DAILY_QUOTA, BILLING, COOLDOWN,
    UPSTREAM, AUTH, NOT_FOUND, CONTENT_POLICY, BAD_RESPONSE, BAD_SIGNATURE, TOO_LONG, INVALID_REQUEST, EMPTY,
})
_RETRY_SAME = frozenset({CONNECTION, TIMEOUT, DEADLINE, RATE_LIMIT, UPSTREAM, EMPTY})
_STAY = frozenset({TOO_LONG, INVALID_REQUEST})
# Kinds that put the channel into cooldown (engine.channel_cooldown).
QUOTA_KINDS = frozenset({DAILY_QUOTA, BILLING})


@dataclass(frozen=True)
class Failure:
    kind: str
    retry_same: bool               # retry on the same channel
    try_next: bool                 # the fallback chain takes over
    retry_after_sec: float | None  # from provider_meta["http"]["retry_after"]


# Status codes on which body text may still reveal quota / rate limiting
# (proxies and key pools wrap them in arbitrary statuses).
_QUOTA_STATUSES = frozenset({0, 200, 400, 402, 403, 422, 429, 500, 502, 503})
_RATE_STATUSES = frozenset({0, 200, 400, 403, 500, 502, 503, 529})
_TIMEOUT_STATUSES = frozenset({408, 504, 522, 524})

_DAILY_RE = re.compile(
    r"\d+\s*/\s*(?:1\s*)?d\b|daily[\s_-]*(?:quota|limit)|(?:quota|limit).{0,30}(?:per[\s_-]*day|daily)"
    r"|per[\s_-]*day|日(?:配额|额度|限额).{0,12}(?:耗尽|用尽|超)|quota[\s_-]*exhausted",
    re.IGNORECASE,
)
_BILLING_RE = re.compile(
    r"insufficient[\s_-]*(?:quota|balance|credits?|funds)|credits?[\s_-]*(?:exhausted|depleted)"
    r"|balance[\s_-]*(?:insufficient|exhausted|not enough)|payment[\s_-]*required|余额不足|欠费"
    # Vertex AI / Gemini on a project without paid billing (403 PERMISSION_DENIED).
    r"|(?:paid|eligible)[\s_-]*billing[\s_-]*account|billing[\s_-]*(?:account|is)[\s_-]*(?:not|disabled|required)"
    # Spend caps of key-management gateways (LiteLLM: "ExceededBudget: ... over budget").
    r"|exceeded[\s_-]*budget|budget[\s_-]*(?:has[\s_-]*been[\s_-]*)?(?:exceeded|exhausted)|over[\s_-]*budget|预算(?:不足|超|耗尽|用尽)",
    re.IGNORECASE,
)
_RATE_RE = re.compile(
    r"rate[\s_-]*limit|too many requests|所有\s*keys?\s*都被限流|密钥池.*限流",
    re.IGNORECASE,
)
_TOO_LONG_MARKERS = (
    "too long", "too large", "context_length", "max_tokens", "maximum context", "token limit",
)
_POLICY_MARKERS = (
    "safeguard", "content_filter", "content filter", "refused", "safety", "cyber",
    "not allowed", "community guidelines", "moderation",
)
# Gemini rejecting a thought signature, natively ("Corrupted thought signature.",
# reason INVALID_THOUGHT_SIGNATURE) or through an OpenAI-compatible gateway.
_SIGNATURE_MARKERS = ("thought signature", "thought_signature", "thoughtsignature")
# Transient server errors carried inside an HTTP 200 stream.
_STREAM_UPSTREAM_MARKERS = (
    "429", "503", "overloaded", "capacity", "server_error", "internal_error",
    "service_unavailable", "provider response failed",
)


def _failure(kind: str, retry_after: float | None = None, *, try_next: bool | None = None) -> Failure:
    return Failure(
        kind=kind,
        retry_same=kind in _RETRY_SAME,
        try_next=(kind not in _STAY) if try_next is None else try_next,
        retry_after_sec=retry_after,
    )


def _retry_after(meta: dict[str, Any]) -> float | None:
    http = meta.get("http") if isinstance(meta.get("http"), dict) else {}
    value = http.get("retry_after")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


def classify(resp: Any) -> Failure | None:
    """Failure of a ProviderResponse, or None for a usable reply (ok and not empty)."""
    meta = getattr(resp, "provider_meta", None) or {}
    if getattr(resp, "ok", False):
        if getattr(resp, "tool_calls", None) or (getattr(resp, "text", None) or "").strip():
            return None
        return _failure(EMPTY)
    retry_after = _retry_after(meta)
    preset = meta.get("failure_kind")
    if preset in KINDS:
        return _failure(preset, retry_after)

    status = int(getattr(resp, "status_code", None) or 0)
    err = str(getattr(resp, "error", None) or "").lower()

    if status <= 0 and meta.get("transport_error"):
        name = str(meta["transport_error"]).lower()
        return _failure(TIMEOUT if "timeout" in name else CONNECTION, retry_after)

    if status < 500 and any(m in err for m in _SIGNATURE_MARKERS):
        return _failure(BAD_SIGNATURE, retry_after)
    if status in _QUOTA_STATUSES and _DAILY_RE.search(err):
        return _failure(DAILY_QUOTA, retry_after)
    if status == 402 or (status in _QUOTA_STATUSES and _BILLING_RE.search(err)):
        return _failure(BILLING, retry_after)
    if status == 429 or (status in _RATE_STATUSES and _RATE_RE.search(err)):
        return _failure(RATE_LIMIT, retry_after)
    if status == 413 or (status < 500 and status != 408 and any(m in err for m in _TOO_LONG_MARKERS)):
        return _failure(TOO_LONG, retry_after)
    if status in (0, 200, 403, 451) and any(m in err for m in _POLICY_MARKERS):
        return _failure(CONTENT_POLICY, retry_after)
    if status == 401:
        return _failure(AUTH, retry_after)
    if status == 403:
        # An auth / permission rejection; the next channel's key may be no better.
        return _failure(AUTH, retry_after, try_next=False)
    if status == 404:
        return _failure(NOT_FOUND, retry_after)
    if status in _TIMEOUT_STATUSES:
        return _failure(TIMEOUT, retry_after)
    if status >= 500:
        return _failure(UPSTREAM, retry_after)
    if status == 200:
        # The upstream answered 200 and reported an error in the body or stream.
        # Transient server errors are retried; anything else (gateway error pages,
        # unparseable replies, abnormal finish_reason) is a bad response from
        # this channel: not retried here, handed to the fallback chain.
        if any(m in err for m in _STREAM_UPSTREAM_MARKERS):
            return _failure(UPSTREAM, retry_after)
        return _failure(BAD_RESPONSE, retry_after)
    if 400 <= status < 500:
        return _failure(INVALID_REQUEST, retry_after)
    if status <= 0:
        return _failure(TIMEOUT if ("timeout" in err or "timed out" in err) else CONNECTION, retry_after)
    return _failure(UPSTREAM, retry_after)


def retry_delay(f: Failure, attempt: int, *, initial: float, backoff: float, max_delay: float,
                max_wait: float) -> float | None:
    """Seconds to wait before same-channel retry ``attempt`` (1-based), or None to give up.

    Exponential backoff, raised to the upstream's retry-after; a wait beyond
    ``max_wait`` gives up on this channel so the fallback chain can take over.
    """
    if not f.retry_same:
        return None
    delay = min(initial * (backoff ** max(0, attempt - 1)), max_delay)
    if f.retry_after_sec is not None:
        delay = max(delay, f.retry_after_sec)
    return None if delay > max_wait else delay
