"""QQ 回复的分段规划与发送节奏（纯函数，无 QQ/网络依赖）。

plan_units 决定一条回复拆成哪几条 QQ 消息；gap_seconds 决定相邻两条之间等多久；
use_forward 决定整条回复是否改用合并转发。切块是确定性的：同一回复重投递时规划结果相同，
每段的幂等身份因此稳定。
"""
from __future__ import annotations

import re

from clonoth_qq_behavior import Forward, Pacing, QQBehavior
from clonoth_sdk.markdown_code import Fence, find_fences, split_fences

SPLIT_SIGNAL = "[SPLIT]"

_EMOJI = re.compile(r"\[(?:QQ_EMOJI|表情|emoji|收藏表情)\s*[:：]\s*.+?\]", re.I)
_URL = re.compile(r"https?://[^\s<>，。！？；“”‘’（）]+", re.I)
_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_OPEN = {"“": "”", "‘": "’", "「": "」", "『": "』", "（": "）", "(": ")", "【": "】", "[": "]"}
_ENDS = "。！？!?"
_SENTENCE_END = re.compile(r"[。！？!?；;…]+[”’」』）)]*|\.(?=\s)")


def visible_chars(text: str) -> int:
    """可见字数：表情标记按 0 字计。"""
    return len(_EMOJI.sub("", text).strip())


def plan_units(text: str, cfg: QQBehavior) -> list[str]:
    units: list[str] = []
    for part in (text or "").split(SPLIT_SIGNAL):
        if cfg.split == "paragraph":
            pieces = _paragraphs(part)
        elif cfg.split == "sentence" and SPLIT_SIGNAL not in text:
            pieces = split_unformatted_reply(part)
        else:
            pieces = [part]
        for piece in pieces:
            piece = piece.strip()
            if piece:
                units.extend(chunk_text(piece, cfg.chunk_chars))
    return units


def _paragraphs(text: str) -> list[str]:
    """按空行切段；代码围栏内的空行不切。"""
    out: list[str] = []
    current = ""
    for piece, is_code in split_fences(text):
        if is_code:
            current += piece
            continue
        first, *rest = _BLANK_LINE.split(piece)
        current += first
        for part in rest:
            if current.strip():
                out.append(current)
            current = part
    if current.strip():
        out.append(current)
    return out


def chunk_text(text: str, limit: int) -> list[str]:
    """把超过 limit 的单元切块：优先空行，其次换行，再其次句末标点，最后硬切；切点优先落在代码围栏外。

    围栏比一块还长、只能切在里面时，前块补上收尾围栏、后块重开同样的开头行，
    每块的代码块都是完整的。不切进围栏时各块拼接后与原文一致。
    """
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        fences = find_fences(rest)
        cut = _last_cut(rest[:limit], fences)
        fence = _fence_at(cut, fences)
        if fence is not None:
            reserve = len(fence.marker) + 1  # 收尾围栏和它前面的换行
            cut = _last_cut(rest[:limit - reserve], [])
            if cut > len(fence.opener) + 1 and _fence_at(cut, fences) is fence:
                head = rest[:cut]
                chunks.append(head + ("" if head.endswith("\n") else "\n") + fence.marker)
                rest = fence.opener + "\n" + rest[cut:]
                continue
        chunks.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        chunks.append(rest)
    return chunks


def _fence_at(pos: int, fences: list[Fence]) -> Fence | None:
    return next((f for f in fences if f.start < pos < f.end), None)


def _last_cut(window: str, fences: list[Fence]) -> int:
    # 先不切出过短的前块（至少半个窗口）；有围栏时宁可前块短，也先找围栏外的切点。
    for floor in (len(window) // 2, 1) if fences else (len(window) // 2,):
        cut = _outside_cut(window, fences, floor)
        if cut:
            return cut
    if fences:  # 围栏外找不到切点：交给调用方在围栏内切
        return _last_cut(window, [])
    return len(window)


def _outside_cut(window: str, fences: list[Fence], floor: int) -> int:
    outside = lambda pos: pos >= floor and _fence_at(pos, fences) is None  # noqa: E731
    for pattern in ("\n\n", "\n"):
        cuts = [i + len(pattern) for i in _find_all(window, pattern) if outside(i + len(pattern))]
        if cuts:
            return cuts[-1]
    ends = [m.end() for m in _SENTENCE_END.finditer(window) if outside(m.end())]
    return ends[-1] if ends else 0


def _find_all(text: str, pattern: str) -> list[int]:
    out, index = [], text.find(pattern)
    while index >= 0:
        out.append(index)
        index = text.find(pattern, index + 1)
    return out


def gap_seconds(prev_visible_chars: int, cfg: Pacing, *, elapsed: float) -> float:
    """相邻两条 QQ 消息的间隔：cps=0 用 min_gap；否则按“打字时间”钳制到 [min_gap, max_gap]，再扣除已用时间。"""
    if cfg.chars_per_second <= 0:
        wanted = cfg.min_gap_seconds
    else:
        wanted = min(max(prev_visible_chars / cfg.chars_per_second, cfg.min_gap_seconds), cfg.max_gap_seconds)
    return max(0.0, wanted - max(0.0, elapsed))


def use_forward(units: list[str], cfg: Forward, *, target_type: str) -> bool:
    if not cfg.enabled or target_type not in ("group", "private") or not units:
        return False
    return (
        sum(visible_chars(unit) for unit in units) > cfg.char_threshold
        or len(units) > cfg.segment_threshold
    )


def split_unformatted_reply(text: str) -> list[str]:
    """没有任何分段标记的普通聊天回复按完整句子分组（移植 B 的 text_layout）。

    已有排版、代码、结构化数据和标记原样保留；引号、括号、表情标记和 URL 不会被切开。
    """
    raw = text.strip()
    visible = _EMOJI.sub("", raw)
    if (
        len(visible) < 80 or "\n" in raw or "\r" in raw or SPLIT_SIGNAL in raw
        or "`" in raw or "~~~" in raw or re.search(r"</?[A-Za-z!][^>]*>", raw)
        or visible.lstrip().startswith(("{", "[", ">", "|", "# ", "- ", "* "))
        or re.match(r"\d+[.)]\s", visible.lstrip())
    ):
        return [raw] if raw else []

    tokens = {m.start(): m.end() for m in _EMOJI.finditer(raw)}
    for match in _URL.finditer(raw):
        tokens[match.start()] = match.start() + len(match.group().rstrip(".,!?;:"))
    cuts: list[int] = []
    stack: list[str] = []
    pending_end = False
    index = 0
    while index < len(raw):
        if index in tokens:
            index = tokens[index]
            pending_end = False
            continue
        char = raw[index]
        if stack and char == stack[-1]:
            stack.pop()
        elif char in _OPEN:
            stack.append(_OPEN[char])
            pending_end = False
        elif char == '"' and (index == 0 or raw[index - 1] != "\\"):
            stack.append('"')
            pending_end = False
        elif char in _ENDS:
            pending_end = True
        elif char == "." and (
            index + 1 == len(raw) or raw[index + 1].isspace()
            or raw[index + 1] in '”’」』)）"'
        ):
            pending_end = True
        elif not char.isspace():
            pending_end = False
        if pending_end and not stack:
            if index + 1 == len(raw) or raw[index + 1] not in _ENDS + ".":
                cuts.append(index + 1)
                pending_end = False
        index += 1

    if stack or not cuts:
        return [raw]
    if cuts[-1] != len(raw):
        cuts.append(len(raw))
    target = max(48, (len(visible) + 5) // 6)
    parts: list[str] = []
    start = 0
    for end in cuts:
        part = raw[start:end]
        if len(_EMOJI.sub("", part).strip()) >= target:
            parts.append(part.strip())
            start = end
    tail = raw[start:].strip()
    if tail:
        if parts and len(_EMOJI.sub("", tail).strip()) < 20:
            parts[-1] += raw[start:]
        else:
            parts.append(tail)
    return parts or [raw]
