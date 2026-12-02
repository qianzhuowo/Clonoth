"""Speech markup and synthesis client: the one ``<tts>`` parser for every adapter.

Markup: ``<tts voice="" instruction="" backend="">text</tts>``. The marked text stays in
the displayed reply (the marker only says "also speak this"). All three attributes are
optional: ``voice`` is a backend voice/preset name, ``instruction`` a performance hint
(only backends that support it), ``backend`` a configured backend name. Values go to
Supervisor unchanged; ``/v1/audio/synthesize`` validates them against the backend limits.

Rules (shared with the Web parser through tests/data/tts_markup_cases.json):
- markers inside fenced code blocks (``clonoth_sdk.markdown_code``: ``` / ~~~, unclosed runs to the end)
  or inline code are literal text;
- tags are case-insensitive; nested ``<tts>`` tags are flattened into the outer segment;
- a stray ``</tts>`` is dropped; an unclosed ``<tts>`` is dropped and its text is shown but not spoken;
- empty segments are skipped; attribute values may use ``&quot; &#39; &lt; &gt; &amp;``.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from .markdown_code import INLINE_CODE_RE, split_fences

logger = logging.getLogger("clonoth_sdk.speech")

_TAG_RE = re.compile(r"<tts\b([^>]*)>|</tts\s*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"([A-Za-z_][\w-]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))")
_ATTRS = ("voice", "instruction", "backend")
_ENTITIES = (("&quot;", '"'), ("&#39;", "'"), ("&apos;", "'"), ("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))
SYNTHESIZE_TIMEOUT = 120.0


@dataclass(frozen=True)
class SpeechSegment:
    text: str
    voice: str = ""
    instruction: str = ""
    backend: str = ""


def _unescape(value: str) -> str:
    for entity, char in _ENTITIES:
        value = value.replace(entity, char)
    return value


def _attributes(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw or ""):
        name = m.group(1).lower()
        if name in _ATTRS:
            value = next(v for v in (m.group(2), m.group(3), m.group(4)) if v is not None)
            out[name] = _unescape(value).strip()
    if "backend" in out:
        out["backend"] = out["backend"].lower()
    return out


def _tokens(text: str):
    """Yield ("text", str) / ("open", attrs) / ("close", "") with code spans kept as text."""
    for piece, is_code in split_fences(text):
        if is_code:
            yield "text", piece
            continue
        pos = 0
        for code in INLINE_CODE_RE.finditer(piece):
            yield from _tag_tokens(piece[pos:code.start()])
            yield "text", code.group(0)
            pos = code.end()
        yield from _tag_tokens(piece[pos:])


def _tag_tokens(chunk: str):
    pos = 0
    for m in _TAG_RE.finditer(chunk):
        if m.start() > pos:
            yield "text", chunk[pos:m.start()]
        yield ("open", m.group(1) or "") if m.group(0)[1] != "/" else ("close", "")
        pos = m.end()
    if pos < len(chunk):
        yield "text", chunk[pos:]


def parse_segments(text: str) -> tuple[str, list[SpeechSegment]]:
    """(display text without markers, segments to speak in order)."""
    display: list[str] = []
    segments: list[SpeechSegment] = []
    depth = 0
    attrs: dict[str, str] = {}
    buf: list[str] = []
    for kind, value in _tokens(text or ""):
        if kind == "text":
            display.append(value)
            if depth:
                buf.append(value)
        elif kind == "open":
            if depth == 0:
                attrs, buf = _attributes(value), []
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                spoken = "".join(buf).strip()
                if spoken:
                    segments.append(SpeechSegment(text=spoken, **attrs))
    return "".join(display).strip(), segments


def fallback_text(display: str, limit: int = 600) -> str:
    """Speakable text when a voice reply is required but nothing was marked."""
    prose = "".join(piece for piece, is_code in split_fences(display or "") if not is_code)
    text = INLINE_CODE_RE.sub(lambda m: m.group(2), prose)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].rstrip() + "。" if len(text) > limit else text


async def synthesize(client: Any, seg: SpeechSegment, *, conversation_key: str, format: str = "") -> dict[str, Any] | None:
    """POST one segment to ``/v1/audio/synthesize`` through a ``ClonothClient``.

    The platform only chooses the audio ``format``; voice / instruction / backend come from
    the segment (empty = the backend defaults in ``audio``). Returns the attachment
    description, or None after logging when synthesis fails.
    """
    body: dict[str, Any] = {"text": seg.text, "conversation_key": conversation_key or "default"}
    for key in ("voice", "instruction", "backend"):
        if getattr(seg, key):
            body[key] = getattr(seg, key)
    if format:
        body["format"] = format
    try:
        resp = await client._http().post(f"{client.base_url}/v1/audio/synthesize", json=body,
                                         timeout=SYNTHESIZE_TIMEOUT)
        if resp.status_code >= 400:
            logger.warning("TTS synthesize failed: %s %s", resp.status_code, resp.text[:300])
            return None
        payload = resp.json()
    except Exception as exc:
        logger.warning("TTS synthesize failed: %s", exc)
        return None
    attachment = payload.get("attachment") if isinstance(payload, dict) else None
    return attachment if isinstance(attachment, dict) else None
