"""提示词来源段：拼装时登记每段文本的来源（定义见 docs/dev/phase5-flow-graph-design.md §3）。

段挂在消息的内部键 ``_segments`` 上（``tool_format.build_llm_messages`` 剥掉 ``_`` 开头的键，
不进入请求体），随消息一起经过追加、折叠、重建；``flatten`` 在读取时补上 ``message_index``。
本模块只定义结构与读取，不拼装文本。
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

SEGMENTS_KEY = "_segments"

KINDS = (
    "preset_entry", "fragment", "slot_section", "history", "turn_input", "dynamic_section",
    "tool_schema", "tool_result", "assistant", "runtime", "separator", "unknown",
)


@dataclass(frozen=True)
class PromptSegment:
    kind: str
    label: str
    owner: str
    ref: dict[str, Any]
    role: str
    scope: str
    message_index: int | None
    range: tuple[int, int] | None
    chars: int
    tokens_est: int | None = None
    skipped: str = ""
    sha1: str = ""
    preview: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["range"] = list(self.range) if self.range is not None else None
        return data


def text_sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def message_text(message: dict[str, Any]) -> str:
    """段的 range 所相对的文本：字符串 content 原样；list content 取 text part 用 \\n 连接。"""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("type", "text") == "text" and isinstance(p.get("text"), str))
    return ""


@dataclass
class _Piece:
    kind: str
    text: str
    label: str
    owner: str
    ref: dict[str, Any]


@dataclass
class SegmentedText:
    """按来源分片累加文本；``message(role)`` 产出带 ``_segments`` 的消息。"""

    scope: str = "static"
    pieces: list[_Piece] = field(default_factory=list)

    def add(self, kind: str, text: str, *, label: str = "", owner: str = "", ref: dict[str, Any] | None = None) -> None:
        if not text:
            return
        last = self.pieces[-1] if self.pieces else None
        ref = dict(ref or {})
        if last is not None and (last.kind, last.label, last.owner, last.ref) == (kind, label, owner, ref):
            last.text += text
            return
        self.pieces.append(_Piece(kind, text, label, owner, ref))

    def extend(self, other: "SegmentedText") -> None:
        for p in other.pieces:
            self.add(p.kind, p.text, label=p.label, owner=p.owner, ref=p.ref)

    @property
    def text(self) -> str:
        return "".join(p.text for p in self.pieces)

    def strip(self) -> "SegmentedText":
        """去掉整段首尾空白（等价于对拼接后的文本 .strip()），空分片随之删除。"""
        pieces = [_Piece(p.kind, p.text, p.label, p.owner, dict(p.ref)) for p in self.pieces]
        while pieces and not pieces[0].text.lstrip():
            pieces.pop(0)
        if pieces:
            pieces[0].text = pieces[0].text.lstrip()
        while pieces and not pieces[-1].text.rstrip():
            pieces.pop()
        if pieces:
            pieces[-1].text = pieces[-1].text.rstrip()
        return SegmentedText(scope=self.scope, pieces=pieces)

    def segments(self, role: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        pos = 0
        for p in self.pieces:
            out.append(make_segment(p.kind, p.text, start=pos, label=p.label, owner=p.owner, ref=p.ref,
                                    role=role, scope=self.scope))
            pos += len(p.text)
        return out

    def message(self, role: str, **extra: Any) -> dict[str, Any]:
        return {"role": role, "content": self.text, **extra, SEGMENTS_KEY: self.segments(role)}

    @classmethod
    def from_message(cls, message: dict[str, Any], *, scope: str) -> "SegmentedText":
        """从带 _segments 的字符串消息还原分片（用于把它嵌入另一条消息，如动态上下文）。"""
        text = message_text(message)
        out = cls(scope=scope)
        for seg in message.get(SEGMENTS_KEY) or []:
            start, end = seg["range"]
            out.add(seg["kind"], text[start:end], label=seg["label"], owner=seg["owner"], ref=seg["ref"])
        return out


def make_segment(kind: str, text: str, *, start: int = 0, label: str = "", owner: str = "",
                 ref: dict[str, Any] | None = None, role: str = "", scope: str = "static",
                 skipped: str = "") -> dict[str, Any]:
    return PromptSegment(
        kind=kind, label=label, owner=owner, ref=dict(ref or {}), role=role, scope=scope, message_index=None,
        range=None if skipped else (start, start + len(text)), chars=len(text), skipped=skipped, sha1=text_sha1(text),
    ).to_dict()


def whole(message: dict[str, Any], kind: str, *, label: str = "", owner: str = "",
          ref: dict[str, Any] | None = None, scope: str = "dynamic") -> dict[str, Any]:
    """给整条消息登记一个段（历史、本轮输入、运行期插入的提示等）；返回同一条消息。"""
    text = message_text(message)
    message[SEGMENTS_KEY] = [make_segment(kind, text, label=label, owner=owner, ref=ref,
                                          role=str(message.get("role") or ""), scope=scope)]
    return message


def _structural(message: dict[str, Any], *, restored: bool) -> tuple[str, dict[str, Any]]:
    """没有 _segments 的消息按结构归类：工具结果 / 助手；其余恢复来的是 history，运行中插入而未登记的是 unknown。"""
    from engine.context_window.request_view import is_tool_result_message

    if is_tool_result_message(message) or message.get("tool_call_id"):
        return "tool_result", {"tool_call_id": str(message.get("tool_call_id") or ""), "tool": str(message.get("name") or "")}
    if message.get("role") == "assistant":
        return "assistant", {"message_id": str(message.get("id") or "")} if message.get("id") else {}
    if restored:
        return "history", {"message_id": str(message["id"])} if message.get("id") else {}
    return "unknown", {}


def without_segments(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """落盘前去掉段：段是拼装时可重新产出的派生数据，不持久化（唯一调用方：context_store.write_snapshot_file）。"""
    return [{k: v for k, v in m.items() if k != SEGMENTS_KEY} if isinstance(m, dict) else m for m in messages]


def restore_segments(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从快照恢复的消息没有段：按结构补登（history / tool_result / assistant），原地修改并返回。"""
    for message in messages:
        if isinstance(message, dict) and SEGMENTS_KEY not in message:
            kind, ref = _structural(message, restored=True)
            whole(message, kind, label="恢复的上下文", owner="snapshot", ref=ref)
    return messages


def flatten(messages: Iterable[dict[str, Any]], *, skipped: Iterable[dict[str, Any]] = ()) -> list[PromptSegment]:
    """遍历消息读出段并填 message_index；没有 _segments 的按结构归类（工具结果 / 助手），其余为 unknown。"""
    out: list[PromptSegment] = []
    for index, message in enumerate(messages):
        segs = message.get(SEGMENTS_KEY)
        if segs is None:
            kind, ref = _structural(message, restored=False)
            text = message_text(message)
            segs = [make_segment(kind, text, ref=ref, role=str(message.get("role") or ""), scope="dynamic")]
        for seg in segs:
            data = dict(seg)
            data["range"] = tuple(data["range"]) if data.get("range") is not None else None
            data["message_index"] = index
            out.append(PromptSegment(**data))
    for seg in skipped:
        data = dict(seg)
        data["range"] = None
        out.append(PromptSegment(**data))
    return out


def summarize(segments: Iterable[PromptSegment]) -> dict[str, Any]:
    totals: dict[str, int] = {}
    for seg in segments:
        if not seg.skipped:
            totals[seg.kind] = totals.get(seg.kind, 0) + seg.chars
    return {"totals": [{"kind": k, "chars": v} for k, v in sorted(totals.items(), key=lambda kv: -kv[1])],
            "unknown": totals.get("unknown", 0)}
