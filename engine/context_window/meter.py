"""The one token estimator and its calibration, and the context thresholds
read from runtime config.

Weights: ASCII chars / 3, non-ASCII chars x 1.5, measured over the JSON a
provider would receive (fields starting with ``_`` and host-only fields
dropped), plus 1600 tokens per image. Accepts history dicts and
ConversationStore ``Message`` objects.

Calibration lives in process memory only: per scope (channel/model, else
provider/model) the last 20 ratios actual/estimated; ``calibrated`` scales by
max(P90, latest) x 1.08, or x 1.15 before the first sample. A restarted worker
reseeds a scope from the newest assistant ``_meta.context`` of the same scope.
"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any

IMAGE_TOKENS = 1600
_IMAGE_PART_TYPES = ("image_url", "image", "input_image")
_HOST_ONLY_KEYS = frozenset(("id", "response_info", "meta", "message_type", "source_task_id", "source_node_id",
                             "created_at", "ephemeral"))

_MAX_SCOPES = 64
_SAMPLES_PER_SCOPE = 20
_MIN_SAMPLE_TOKENS = 500
_RATIO_MIN, _RATIO_MAX = 0.5, 5.0
_MARGIN = 1.08
_COLD_FACTOR = 1.15
_samples: OrderedDict[str, deque[float]] = OrderedDict()
_lock = threading.Lock()


@dataclass(frozen=True)
class ContextPolicy:
    compact_threshold: int
    compact_keep_recent: int
    request_max_tokens: int  # 0 = no request limit


def context_policy(cfg: dict[str, Any]) -> ContextPolicy:
    """Context thresholds; defaults come from clonoth_runtime.DEFAULT_RUNTIME_CONFIG."""
    from clonoth_runtime import DEFAULT_RUNTIME_CONFIG, get_int

    defaults = DEFAULT_RUNTIME_CONFIG["engine"]["compact"]
    threshold = get_int(cfg, "engine.compact.threshold_tokens", defaults["threshold_tokens"], min_value=0)
    request_max = get_int(cfg, "engine.context.request_max_tokens",
                          DEFAULT_RUNTIME_CONFIG["engine"]["context"]["request_max_tokens"], min_value=0)
    return ContextPolicy(
        compact_threshold=threshold,
        compact_keep_recent=get_int(cfg, "engine.compact.keep_recent", defaults["keep_recent"], min_value=2, max_value=50),
        request_max_tokens=request_max or int(threshold * 1.25),
    )


def text_tokens(text: str) -> int:
    non_ascii = len(text) - len(text.encode("ascii", "ignore"))
    return (len(text) - non_ascii) // 3 + (non_ascii * 3) // 2


def _is_image_part(part: dict[str, Any]) -> bool:
    return part.get("type") in _IMAGE_PART_TYPES or "inlineData" in part or "inline_data" in part


def _content_tokens(content: Any) -> int:
    if isinstance(content, str):
        return text_tokens(content)
    if not isinstance(content, list):
        return text_tokens(json.dumps(content, ensure_ascii=False, default=str)) if content else 0
    total = 0
    for part in content:
        if not isinstance(part, dict):
            total += text_tokens(str(part))
        elif _is_image_part(part):
            total += IMAGE_TOKENS
        elif isinstance(part.get("text"), str):
            total += text_tokens(part["text"])
        else:
            total += text_tokens(json.dumps(part, ensure_ascii=False, default=str))
    return total


def _envelope(message: Any) -> tuple[Any, dict[str, Any]]:
    """(content, the other provider-visible fields) of a dict or Message."""
    if isinstance(message, dict):
        rest = {k: v for k, v in message.items()
                if k != "content" and not k.startswith("_") and k not in _HOST_ONLY_KEYS}
        return message.get("content", ""), rest
    rest = {"role": getattr(message, "role", "")}
    for key in ("tool_calls", "tool_call_id", "name"):
        value = getattr(message, key, None)
        if value:
            rest[key] = value
    return getattr(message, "content", ""), rest


def message_tokens(message: Any) -> int:
    content, rest = _envelope(message)
    return max(1, _content_tokens(content) + text_tokens(json.dumps(rest, ensure_ascii=False, default=str)))


def _content_key(message: Any) -> tuple[int, int]:
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    calls = message.get("tool_calls") if isinstance(message, dict) else getattr(message, "tool_calls", None)
    return (len(content) if isinstance(content, (str, list)) else 0, len(calls) if isinstance(calls, list) else 0)


def estimate(messages: list[Any], tools: list[dict[str, Any]] | None = None, *,
             cache: dict[int, tuple[Any, tuple[int, int], int]] | None = None) -> int:
    """Estimated prompt tokens of ``messages`` (+ ``tools``).

    ``cache`` (kept per task in ls.plugin_data["context"]) maps id(msg) to
    (msg, content key, tokens); the stored reference keeps the id from being
    reused, the key catches in-place content changes.
    """
    total = 0
    for message in messages:
        if cache is None:
            total += message_tokens(message)
            continue
        key = _content_key(message)
        hit = cache.get(id(message))
        if hit is not None and hit[0] is message and hit[1] == key:
            total += hit[2]
            continue
        tokens = message_tokens(message)
        cache[id(message)] = (message, key, tokens)
        total += tokens
    if cache is not None and len(cache) > 2 * len(messages) + 64:
        live = {id(m) for m in messages}
        for stale in [k for k in cache if k not in live]:
            del cache[stale]
    if tools:
        total += text_tokens(json.dumps(tools, ensure_ascii=False, default=str))
    return total

# ---------------------------------------------------------------------------
#  Calibration
# ---------------------------------------------------------------------------

def scope_of(provider: Any) -> str:
    """Same key as the channel cooldown (channel/model), else provider/model."""
    scope = str(getattr(provider, "cooldown_scope", "") or "")
    if scope:
        return scope
    return f"{getattr(provider, 'name', '') or type(provider).__name__}/{getattr(provider, 'model', '') or ''}"


def observe(scope: str, est: int, actual: Any) -> None:
    """Record one (estimate, provider prompt_tokens) pair."""
    if isinstance(actual, bool) or not isinstance(actual, (int, float)) or actual < _MIN_SAMPLE_TOKENS or est <= 0:
        return
    ratio = min(_RATIO_MAX, max(_RATIO_MIN, float(actual) / float(est)))
    with _lock:
        samples = _samples.pop(scope, None) or deque(maxlen=_SAMPLES_PER_SCOPE)
        samples.append(ratio)
        _samples[scope] = samples
        while len(_samples) > _MAX_SCOPES:
            _samples.popitem(last=False)


def factor(scope: str) -> float:
    """Calibration factor: max(P90, latest) x 1.08, or 1.15 before the first sample."""
    with _lock:
        samples = list(_samples.get(scope) or ())
    if not samples:
        return _COLD_FACTOR
    ordered = sorted(samples)
    p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
    return max(p90, samples[-1]) * _MARGIN


def calibrated(scope: str, est: int) -> int:
    """Conservative token count for raw estimate ``est``."""
    return int(est * factor(scope))


def restore(scope: str, messages: list[Any]) -> None:
    """Seed an empty scope from the newest assistant ``_meta.context`` recorded for it."""
    with _lock:
        if scope in _samples:
            return
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        meta = message.get("_meta") or {}
        ctx = meta.get("context") if isinstance(meta, dict) else None
        usage = meta.get("usage") if isinstance(meta, dict) else None
        if not isinstance(ctx, dict) or ctx.get("scope") != scope or not isinstance(usage, dict):
            continue
        if usage.get("_compacted_stale"):
            return
        est = ctx.get("est")
        if isinstance(est, int) and not isinstance(est, bool):
            observe(scope, est, usage.get("prompt_tokens"))
        return

