"""Removing Gemini thought signatures from conversation messages.

The one implementation used for the request being resent after a
``bad_signature`` failure, for the in-memory history of the running task and
for the persisted session history (ConversationStore). Only signature fields
are removed; message text, tool calls and tool results stay.

Where signatures live:

- OpenAI-compatible path: ``tool_calls[].extra_content.google.thought_signature``
  (also ``thoughtSignature``), replayed verbatim by the native tool formatter.
  The value becomes Gemini's validator-bypass placeholder ``SKIP_SIGNATURE``
  (calls made on another channel lose extra_content anyway: llm_call.drop_foreign_reasoning).
- Gateways that encode the signature into the tool call id:
  ``<id>__thought__<signature>`` on ``assistant.tool_calls[].id`` and the
  matching ``tool.tool_call_id``; both are rewritten the same way so pairing holds.
- Gemini native path: ``thoughtSignature`` on parts in
  ``meta.metadata.<namespace>.raw_parts`` (and legacy ``meta.metadata.legacy.raw_parts``
  / ``meta.raw_parts``). The Gemini provider re-adds its validator-bypass marker
  to functionCall parts that have no signature.

Messages may be runtime dicts (``_meta``) or stored rows (``meta``).
"""
from __future__ import annotations

import copy
import hashlib
from typing import Any

from providers.base import SKIP_THOUGHT_SIGNATURE as SKIP_SIGNATURE

THOUGHT_ID_MARKER = "__thought__"
_SIGNATURE_KEYS = ("thought_signature", "thoughtSignature")


def _clean_tool_call_id(tc_id: Any) -> Any:
    if not isinstance(tc_id, str) or THOUGHT_ID_MARKER not in tc_id:
        return tc_id
    head = tc_id.split(THOUGHT_ID_MARKER, 1)[0]
    return head or "call_" + hashlib.sha256(tc_id.encode("utf-8")).hexdigest()[:16]


def _strip_extra_content(tc: dict[str, Any]) -> int:
    """Replace signatures in ``extra_content`` with Gemini's validator-bypass value,
    which Gemini accepts where a signature is required (current-turn function calls)."""
    extra = tc.get("extra_content")
    if not isinstance(extra, dict):
        return 0
    removed = 0
    for holder in [extra, *(v for v in extra.values() if isinstance(v, dict))]:
        for key in _SIGNATURE_KEYS:
            if key in holder and holder[key] != SKIP_SIGNATURE:
                holder[key] = SKIP_SIGNATURE
                removed += 1
    return removed


def _strip_parts(parts: Any) -> int:
    removed = 0
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and part.get("thoughtSignature") not in (None, SKIP_SIGNATURE):
                del part["thoughtSignature"]
                removed += 1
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
    # Signatures only live under these keys; content (possibly large) is shared.
    out = dict(msg)
    for key in ("tool_calls", "_meta", "meta"):
        if key in out:
            out[key] = copy.deepcopy(out[key])
    removed = 0
    for tc in out.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        removed += _strip_extra_content(tc)
        clean_id = _clean_tool_call_id(tc.get("id"))
        if clean_id != tc.get("id"):
            tc["id"] = clean_id
            removed += 1
    clean_ref = _clean_tool_call_id(out.get("tool_call_id"))
    if clean_ref != out.get("tool_call_id"):
        out["tool_call_id"] = clean_ref
        removed += 1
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
