"""Markdown code: fenced blocks (``` / ~~~) and inline code spans, one definition for every adapter.

Text inside a fence is literal: platforms send it unchanged (indentation, blank lines,
``* _ #`` and markers such as ``[表情:..]`` / ``<tts>``). Rules follow CommonMark:

- an opening fence is a line with at most 3 leading spaces, then 3+ backticks or 3+
  tildes; a backtick fence's info string (``python``) must not contain a backtick;
- the closing fence is a line with at most 3 leading spaces and the same character
  repeated at least as often as the opening, followed only by blanks;
- an unclosed fence runs to the end of the text.

A fence span covers the opening line through the closing line, without the line break
that follows the closing fence.

``INLINE_CODE_RE`` matches an inline code span inside prose: a backtick run closed by a run
of the same length on the same line; group 2 is the code.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_OPEN_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
INLINE_CODE_RE = re.compile(r"(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)")


@dataclass(frozen=True)
class Fence:
    start: int
    end: int
    opener: str  # the opening line, e.g. "```python"
    marker: str  # the fence characters, e.g. "```" / "~~~~"; closes the block when cut
    closed: bool


def find_fences(text: str) -> list[Fence]:
    fences: list[Fence] = []
    pos, n = 0, len(text)
    current: tuple[int, str, str] | None = None  # (start, opener, marker)
    while pos < n:
        newline = text.find("\n", pos)
        line_end = n if newline < 0 else newline
        line = text[pos:line_end].rstrip("\r")
        if current is None:
            m = _OPEN_RE.fullmatch(line)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                current = (pos, line, m.group(1))
        else:
            start, opener, marker = current
            stripped = line.rstrip(" \t")
            body = stripped.lstrip(" ")
            if (
                len(stripped) - len(body) <= 3 and len(body) >= len(marker)
                and body == marker[0] * len(body)
            ):
                fences.append(Fence(start, line_end, opener, marker, True))
                current = None
        pos = line_end + 1
    if current is not None:
        start, opener, marker = current
        fences.append(Fence(start, n, opener, marker, False))
    return fences


def split_fences(text: str) -> list[tuple[str, bool]]:
    """``(piece, is_code)`` in order; the pieces concatenate to ``text``. Empty pieces are omitted."""
    pieces: list[tuple[str, bool]] = []
    pos = 0
    for fence in find_fences(text):
        if fence.start > pos:
            pieces.append((text[pos:fence.start], False))
        pieces.append((text[fence.start:fence.end], True))
        pos = fence.end
    if pos < len(text):
        pieces.append((text[pos:], False))
    return pieces
