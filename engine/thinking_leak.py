"""Thinking that ended up in the visible reply: find it, move it to ``reasoning``.

The one place for this, for every platform: ``llm_call._call_llm_with_retry``
calls :func:`clean_response` on each successful attempt, before the response is
classified, streamed as final text, stored in history or delivered. The history
cleanup script (scripts/clean_thinking_leaks.py) uses the same functions.

Shapes (production samples, see tests/test_thinking_leak.py):

* Gateway relay: first line ``thinking`` / ``<thinking>`` (optionally after a few
  non-ASCII garbage chars), thought closed by ``</body>`` or ``</thinking>`` outside
  code. Cut at the marker; with no marker the whole text is thought.
* Gateway relay, ``thought`` variant: first line ``지어thought`` (garbage chars, then
  ``thought``). The thought runs straight into the reply with no separator, so the
  boundary is left to the locator below (or the ``</body>`` marker when present).
* Model-written header, first line such as ``思考过程：``, ``思考: …``, ``思维链``,
  ``思维链过程：``, ``思维过程（不要写进正文）：…``, ``🧠 **Thought Process:**``,
  ``🧠Thinking Process:``, ``思考中...``, or a bare ``🧠💭``. The word must open the text
  and be followed by a colon or an ellipsis (an optional short parenthetical before
  it) or end its line; a compound header word (``思考过程``, ``思维链`` …) may also
  be followed by a space (``思考过程 Let's reply cleanly…``). A header with nothing
  after it is all thought:
    - leading markers without words (``🧠💭`` on its own line, or ``💭得嘞…`` glued
      to the text): the markers are all the thought and are removed, the rest is
      the reply;
    - the response also carries tool calls: the whole text is thought (the reply,
      if any, is in the call);
    - otherwise thought and reply have no reliable separator (they often share a
      line). A locator call asks the model where the reply begins and must answer
      with a verbatim snippet of the text; the host cuts only the prefix before
      that snippet, so the reply is never rewritten. Without a usable answer only
      the header itself is removed. When the header carries text on its own line
      (「思维链：就是让模型…」) and the locator says the reply starts right after
      the colon, the text was an ordinary reply and stays as it was.

Ordinary replies (``思考一下再告诉你``, ``思维链很重要``, ``[表情:思考失败]…``,
``Thinking about it, …``, the words in mid-text) never start with a header and are
untouched. A reply that opens with a 🧠/💭 emoji loses only that emoji: in
production every such opening was the leak marker (``💭调用 search_web…``,
``💭当然记得…``), and dropping a leading emoji never changes what the reply says.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

# ── gateway relay shape ─────────────────────────────────────────────

_OPEN_RE = re.compile(r"^\s*(?:[^\x00-\x7f]{0,6}|<)thinking>?[ \t]*\r?\n", re.IGNORECASE)
_OPEN_THOUGHT_RE = re.compile(r"^\s*[^\x00-\x7f]{0,6}thought[ \t]*\r?\n", re.IGNORECASE)
_CLOSE_RE = re.compile(r"</body>|</thinking>", re.IGNORECASE)
_CODE_RE = re.compile(r"```.*?(?:```|$)|`[^`\n]*`", re.DOTALL)

# ── model-written header shape ──────────────────────────────────────

_DECOR = r"[ \t*#>_]*"
_MARK = r"[\U0001F9E0\U0001F4AD]"  # 🧠 💭
# Compound header words: never open an ordinary reply when followed by a space.
_STRONG = (r"(?:思维链过程|思维链|思维过程|思考过程|推理过程"
           r"|thinking[ \t]+process|thoughts?[ \t]+process)")
_WORD = (rf"(?:{_STRONG}|(?:大脑[^\s:：.…]{{0,4}})?思考中|思考|思路|thinking|thoughts?)")
# 「思维过程（不要写进正文）：」: a short parenthetical between the word and the colon.
_NOTE = r"[（(][^）)\n]{1,20}[）)]"
_HEADER_RE = re.compile(
    rf"\A\s*{_DECOR}(?P<mark>(?:{_MARK}{_DECOR})*)"
    rf"(?:(?P<word>{_WORD}){_DECOR}(?P<note>{_NOTE}{_DECOR})?(?P<colon>(?:[:：]|\.{{2,}}|…+){_DECOR})?)?",
    re.IGNORECASE,
)
_STRONG_RE = re.compile(rf"{_STRONG}\Z", re.IGNORECASE)

Locator = Callable[[str], Awaitable["str | None"]]

LOCATE_PROMPT = (
    "下面是一段准备发给用户的回复，它的开头混进了写作者的思考过程（分析、计划或草稿）。"
    "找出真正发给用户的正文从哪里开始，逐字照抄正文最开头的二十个字左右："
    "包括标点、表情标记和空格，不改写、不加引号、不解释。"
    "如果正文出现了不止一次（先写草稿再写正式版），抄最后一次的开头。"
    "如果全部都是思考、没有正文，只输出 NONE。"
)
_MIN_SNIPPET = 4


@dataclass(frozen=True)
class Leak:
    """Thinking found at the start of a text.

    ``reply`` is None when the boundary is unknown; ``body`` (the text after the
    header) is then what the locator searches. ``inline``: the header ends in a
    colon with text after it on the same line (「思维过程：…」).
    """
    thought: str
    reply: str | None
    body: str = ""
    inline: bool = False


def _first_close_outside_code(text: str) -> re.Match[str] | None:
    code = [m.span() for m in _CODE_RE.finditer(text)]
    for m in _CLOSE_RE.finditer(text):
        if not any(a <= m.start() < b for a, b in code):
            return m
    return None


def find_leak(text: str | None, *, has_calls: bool = False) -> Leak | None:
    """Thinking at the start of ``text``, or None for an ordinary reply."""
    if not text:
        return None
    opened = _OPEN_RE.match(text)
    if opened:
        body = text[opened.end():]
        close = _first_close_outside_code(body)
        if close is None:
            return Leak(body.strip(), "")
        return Leak(body[:close.start()].strip(), body[close.end():].lstrip())
    opened = _OPEN_THOUGHT_RE.match(text)
    if opened:
        body = text[opened.end():]
        close = _first_close_outside_code(body)
        if close is not None:
            return Leak(body[:close.start()].strip(), body[close.end():].lstrip())
        if has_calls or not body.strip():
            return Leak(body.strip(), "")
        return Leak("", None, body)

    header = _HEADER_RE.match(text)
    if header is None or not (header.group("mark") or header.group("word")):
        return None
    rest = text[header.end():]
    first_line = rest.split("\n", 1)[0]
    if not header.group("word"):
        # Markers alone carry no thought and are dropped; text glued to them on the
        # same line is the reply, or thought when the response also calls tools.
        if first_line.strip():
            return Leak(rest.strip(), "") if has_calls else Leak("", rest.lstrip())
        return Leak("", rest.split("\n", 1)[1].lstrip() if "\n" in rest else "")
    word, colon = header.group("word"), header.group("colon") or ""
    if colon and colon[0] not in ":：" and "思考中" not in word:
        colon = ""  # an ellipsis only marks "思考中…"; "思考…我想想" stays a reply
    spaced = (not colon and not header.group("note")
              and text[header.end("word"):header.end("word") + 1] in (" ", "\t")
              and _STRONG_RE.match(word) is not None)
    if not colon and not spaced and (first_line.strip() or header.group("note")):
        return None  # "思考一下…", "思维链很重要", "Thinking about it, …": a word, not a header
    body = rest.lstrip()
    if has_calls or not body.strip():
        return Leak(body.strip(), "")
    # Only "思维链：就是…" can be an ordinary reply starting at the colon.
    inline = bool(first_line.strip()) and colon[:1] in (":", "：") and "思考中" not in word
    return Leak("", None, body, inline=inline)


def apply_snippet(leak: Leak, snippet: str | None) -> tuple[str, str] | None:
    """``(thought, reply)`` from the locator's answer, or None when it is unusable.

    The answer must be a verbatim piece of the text; everything before its last
    occurrence is thought, everything from it on is the untouched reply.
    """
    if leak.reply is not None:
        return leak.thought, leak.reply
    answer = (snippet or "").strip()
    if answer.upper() == "NONE":
        return leak.body.strip(), ""
    answer = answer.strip("`\"'“”「」")
    if len(answer) < min(_MIN_SNIPPET, len(leak.body.strip())) or not answer:
        return None
    at = leak.body.rfind(answer)
    if at < 0:
        return None
    return leak.body[:at].strip(), leak.body[at:]


def header_only(leak: Leak) -> tuple[str, str]:
    """Deterministic fallback when the boundary is unknown: drop just the header."""
    if leak.reply is not None:
        return leak.thought, leak.reply
    return "", leak.body


async def split_text(text: str | None, *, has_calls: bool = False,
                     locate: Locator | None = None) -> tuple[str, str] | None:
    """``(thought, reply)`` for a text starting with thinking, else None."""
    leak = find_leak(text, has_calls=has_calls)
    if leak is None:
        return None
    if leak.reply is None and locate is not None:
        try:
            split = apply_snippet(leak, await locate(leak.body))
        except Exception as exc:  # a broken locator must not cost the reply
            log.warning("thinking locator failed: %s", exc)
            split = None
        if split is not None:
            if leak.inline and not split[0]:
                return None  # "思维链：就是…" whose reply starts at the colon: not a leak
            return split
        log.warning("thinking locator answer unusable; removing the header only")
    return header_only(leak)


# Terminal / user-visible pseudo tools whose ``text`` argument reaches the user.
_REPLY_TOOLS = ("finish", "ask", "intermediate_reply")


async def clean_response(resp: Any, *, locate: Locator | None = None) -> bool:
    """Move thinking out of ``resp.text`` and reply tool texts into ``resp.reasoning``.

    Returns True when anything moved (``provider_meta["_leaked_thinking_moved"]``).
    """
    thoughts: list[str] = []
    split = await split_text(getattr(resp, "text", None), has_calls=bool(resp.tool_calls), locate=locate)
    if split is not None:
        thoughts.append(split[0])
        resp.text = split[1]
    for call in resp.tool_calls or []:
        if call.name not in _REPLY_TOOLS or not isinstance(call.arguments.get("text"), str):
            continue
        split = await split_text(call.arguments["text"], locate=locate)
        if split is not None and split[1].strip():  # a reply tool keeps a non-empty text
            thoughts.append(split[0])
            call.arguments = {**call.arguments, "text": split[1]}
    if not thoughts:
        return False
    resp.reasoning = "\n\n".join(p for p in (getattr(resp, "reasoning", None) or "", *thoughts) if p) or None
    resp.provider_meta["_leaked_thinking_moved"] = True
    return True


def provider_locator(provider: Any, usage_sink: Callable[[dict | None], None] | None = None) -> Locator:
    """Locator backed by one plain, tool-less ``provider.chat`` call."""
    async def locate(body: str) -> str | None:
        resp = await provider.chat(messages=[
            {"role": "system", "content": LOCATE_PROMPT},
            {"role": "user", "content": body},
        ], tools=None)
        if usage_sink is not None:
            usage_sink(getattr(resp, "usage", None))
        return resp.text if getattr(resp, "ok", False) else None
    return locate
