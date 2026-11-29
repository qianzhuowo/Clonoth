"""Removing Gemini thought signatures from conversation messages.

The one implementation used for the request being resent after a
``bad_signature`` failure, for the in-memory history of the running task and
for the persisted session history (ConversationStore). Only signature fields
are removed; message text, tool calls and tool results stay. Valid signatures
replay fine, so this runs only after a provider rejected one.

Where signatures live (Gemini behind LiteLLM puts them in several at once):

- ``tool_calls[].id`` as ``call_<n>__thought__<signature>``; LiteLLM parses the
  suffix back into a signature. The suffix is cut from the call id and from the
  matching ``tool.tool_call_id`` (and functionCall/functionResponse ids in raw
  Gemini parts) the same way, so pairing holds.
- ``tool_calls[].extra_content.google.thought_signature`` / ``thoughtSignature``
  and ``tool_calls[].provider_specific_fields.thought_signature`` (also inside
  ``function``), plus message-level ``thoughtSignature`` / ``thought_signature``
  / ``provider_specific_fields``. Emptied containers are dropped.
- Gemini native path: ``thoughtSignature`` on parts in
  ``meta.metadata.<namespace>.raw_parts`` (and legacy ``meta.metadata.legacy.raw_parts``
  / ``meta.raw_parts``). The Gemini provider adds its validator-bypass value to
  replayed functionCall parts that have none.

Messages may be runtime dicts (``_meta``) or stored rows (``meta``).
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any

THOUGHT_ID_MARKER = "__thought__"
_SIGNATURE_KEYS = ("thought_signature", "thoughtSignature")
_CONTAINER_KEYS = ("extra_content", "provider_specific_fields")


def clean_tool_call_id(tc_id: Any) -> Any:
    """``call_1__thought__<sig>`` -> ``call_1``; other ids unchanged."""
    if not isinstance(tc_id, str) or THOUGHT_ID_MARKER not in tc_id:
        return tc_id
    head = tc_id.split(THOUGHT_ID_MARKER, 1)[0]
    return head or "call_" + hashlib.sha256(tc_id.encode("utf-8")).hexdigest()[:16]


def _drop_signature_keys(holder: dict[str, Any]) -> int:
    removed = 0
    for key in _SIGNATURE_KEYS:
        if key in holder:
            del holder[key]
            removed += 1
    return removed


def _strip_fields(holder: Any) -> int:
    """Signature keys on ``holder`` and inside its extra_content /
    provider_specific_fields (one namespace level deep, e.g. ``google``)."""
    if not isinstance(holder, dict):
        return 0
    removed = _drop_signature_keys(holder)
    for ckey in _CONTAINER_KEYS:
        container = holder.get(ckey)
        if not isinstance(container, dict):
            continue
        removed += _drop_signature_keys(container)
        for ns in list(container):
            inner = container[ns]
            if isinstance(inner, dict):
                removed += _drop_signature_keys(inner)
                if not inner:
                    del container[ns]
        if not container:
            del holder[ckey]
    return removed


def _set_clean_id(holder: dict[str, Any], key: str) -> int:
    clean = clean_tool_call_id(holder.get(key))
    if clean != holder.get(key):
        holder[key] = clean
        return 1
    return 0


def _strip_parts(parts: Any) -> int:
    removed = 0
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict):
                continue
            removed += _drop_signature_keys(part)
            for key in ("functionCall", "functionResponse"):
                if isinstance(part.get(key), dict):
                    removed += _set_clean_id(part[key], "id")
    return removed


def _strip_meta(meta: Any) -> int:
    if not isinstance(meta, dict):
        return 0
    removed = _strip_parts(meta.get("raw_parts"))
    metadata = meta.get("metadata")
    if isinstance(metadata, dict):
        for ns_meta in metadata.values():
            if isinstance(ns_meta, dict):
                removed += _strip_parts(ns_meta.get("raw_parts"))
    return removed


def strip_message(msg: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """A copy of ``msg`` without thought signatures, and how many were removed
    (``msg`` itself when there was nothing to remove)."""
    if not isinstance(msg, dict):
        return msg, 0
    # Signatures only live in these keys; content (possibly large) is shared.
    out = dict(msg)
    for key in ("tool_calls", "_meta", "meta", *_CONTAINER_KEYS):
        if key in out:
            out[key] = copy.deepcopy(out[key])
    removed = _strip_fields(out)
    for tc in out.get("tool_calls") or []:
        if isinstance(tc, dict):
            removed += _strip_fields(tc) + _strip_fields(tc.get("function")) + _set_clean_id(tc, "id")
    removed += _set_clean_id(out, "tool_call_id")
    removed += _strip_meta(out.get("_meta")) + _strip_meta(out.get("meta"))
    return (out, removed) if removed else (msg, 0)


def strip_thought_signatures(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Messages without thought signatures and the number of signatures removed.
    Unchanged messages are reused, changed ones are copies."""
    out: list[dict[str, Any]] = []
    total = 0
    for msg in messages:
        clean, removed = strip_message(msg)
        out.append(clean)
        total += removed
    return out, total
