"""Read the calls Gemini reports inside a MALFORMED_FUNCTION_CALL finishMessage.

When a request declares no functions (the tool calls are written as text
blocks), the model sometimes still writes a native call. The API rejects it and
returns what the model wrote, for example::

    Malformed function call: call:list_memories{book:"people",limit:30}

The leading calls are parsed all-or-nothing; anything after them is ignored.
"""
from __future__ import annotations

import json
import re
from typing import Any

_PREFIX = "Malformed function call:"
_NAME = re.compile(r"[A-Za-z_][\w.\-]*")
_BLOCK = re.compile(
    r"<<<\s*TOOL[\s_-]*CALL\s*>>>(.*?)<<<\s*END[\s_-]*TOOL[\s_-]*CALL\s*>>>",
    re.IGNORECASE | re.DOTALL,
)
_INT = re.compile(r"-?\d+\Z")
_FLOAT = re.compile(r"-?\d+\.\d+(?:[eE][+-]?\d+)?\Z")
_DECODER = json.JSONDecoder(strict=False)
_MAX_DEPTH = 16


class _Unreadable(ValueError):
    pass


def _skip(text: str, i: int) -> int:
    while i < len(text) and text[i].isspace():
        i += 1
    return i


def _bare(token: str) -> Any:
    if any(ch in token for ch in '"{}[]'):
        raise _Unreadable(token)
    if token in ("true", "false"):
        return token == "true"
    if token == "null":
        return None
    if _INT.match(token):
        return int(token)
    if _FLOAT.match(token):
        return float(token)
    return token


def _value(text: str, i: int, depth: int) -> tuple[Any, int]:
    i = _skip(text, i)
    if i >= len(text) or depth > _MAX_DEPTH:
        raise _Unreadable("value")
    ch = text[i]
    if ch == '"':
        return _DECODER.raw_decode(text, i)
    if ch == "'":
        out: list[str] = []
        j = i + 1
        while j < len(text) and text[j] != "'":
            if text[j] == "\\" and j + 1 < len(text):
                j += 1
            out.append(text[j])
            j += 1
        if j >= len(text):
            raise _Unreadable("string")
        return "".join(out), j + 1
    if ch == "{":
        return _object(text, i, depth + 1)
    if ch == "[":
        items: list[Any] = []
        i = _skip(text, i + 1)
        if i < len(text) and text[i] == "]":
            return items, i + 1
        while True:
            item, i = _value(text, i, depth + 1)
            items.append(item)
            i = _skip(text, i)
            if i < len(text) and text[i] == ",":
                i += 1
            elif i < len(text) and text[i] == "]":
                return items, i + 1
            else:
                raise _Unreadable("list")
    j = i
    while j < len(text) and text[j] not in ",}]\n":
        j += 1
    token = text[i:j].strip()
    if not token:
        raise _Unreadable("empty")
    return _bare(token), j


def _object(text: str, i: int, depth: int) -> tuple[dict[str, Any], int]:
    out: dict[str, Any] = {}
    i = _skip(text, i + 1)
    if i < len(text) and text[i] == "}":
        return out, i + 1
    while True:
        i = _skip(text, i)
        if i < len(text) and text[i] == '"':
            key, i = _DECODER.raw_decode(text, i)
        else:
            match = _NAME.match(text, i)
            if not match:
                raise _Unreadable("key")
            key, i = match.group(), match.end()
        i = _skip(text, i)
        if not isinstance(key, str) or key in out or i >= len(text) or text[i] != ":":
            raise _Unreadable("pair")
        out[key], i = _value(text, i + 1, depth)
        i = _skip(text, i)
        if i < len(text) and text[i] == ",":
            i += 1
        elif i < len(text) and text[i] == "}":
            return out, i + 1
        else:
            raise _Unreadable("object")


def calls_from_finish_message(message: Any) -> list[tuple[str, dict[str, Any]]]:
    """Return (name, arguments) for each leading call, or [] when any of them cannot be read."""
    text = str(message or "").strip()
    if not text.startswith(_PREFIX):
        return []
    calls: list[tuple[str, dict[str, Any]]] = []
    i = len(_PREFIX)
    try:
        while True:
            i = _skip(text, i)
            if not text.startswith("call:", i):
                break
            j = _skip(text, i + 5)
            block = _BLOCK.match(text, j)
            if block:
                parsed = json.loads(block.group(1), strict=False)
                name, args = parsed.get("name"), parsed.get("arguments", {})
                if not isinstance(name, str) or not name.strip() or not isinstance(args, dict):
                    raise _Unreadable("block")
                calls.append((name.strip(), args))
                i = block.end()
                continue
            match = _NAME.match(text, j)
            if not match:
                raise _Unreadable("name")
            name, j = match.group(), match.end()
            if name == "default_api" and j < len(text) and text[j] in ":.":
                match = _NAME.match(text, j + 1)
                if not match:
                    raise _Unreadable("name")
                name, j = match.group(), match.end()
            elif name.startswith("default_api."):
                name = name[len("default_api."):]
            j = _skip(text, j)
            if not name or j >= len(text) or text[j] != "{":
                raise _Unreadable("arguments")
            args, i = _object(text, j, 1)
            calls.append((name, args))
    except (ValueError, AttributeError, TypeError, RecursionError):
        return []
    return calls
