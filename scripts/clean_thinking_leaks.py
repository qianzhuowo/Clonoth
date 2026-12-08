"""Remove thinking that leaked into stored replies (conversation JSONL files).

Dry-run by default: prints a Markdown plan and changes nothing. ``--apply`` backs up
every file it will change to ``data/_thinking_cleanup_backup_<ts>/`` and rewrites it
atomically (clonoth_fs). Stop the supervisor first: ConversationStore caches loaded
sessions in memory and a later full rewrite from that cache would restore the old
text; the script also refuses to write a file that changed since it was read.

What is cleaned, with the same functions the runtime uses (engine/thinking_leak.py):

* assistant messages: ``content`` (a string, or each text part of a multimodal
  list) and the ``text`` of finish/ask/intermediate_reply calls; the removed thought
  is appended to ``meta.reasoning``. A message left with no content and no tool calls
  is deleted.
* user messages (string or each text part): ``Bot: …`` lines of the group context
  record (【群聊上下文记录】), which copy earlier replies. A polluted line is cut where
  the longest matching opening of a stored (clean) reply appears; failing that, at
  the locator's answer (``--locate``); a line with neither is deleted.

Not touched: tool and system messages (tool output and prompts, not replies), message
``meta`` other than ``reasoning``, ``events.jsonl``/``signals.jsonl``/``llm_audits`` (logs of what
happened, never model input), the QQ outbound queue sqlite (delivery records, never
model input), ``data/_compact_backup_*`` (backups). The in-memory group history of the
QQ adapter is cleared by restarting it.

Usage:
    python scripts/clean_thinking_leaks.py [--root .] [--plan plan.md] [--locate] [--apply]

``--locate`` asks the main channel where the reply starts for leaks without a
reliable boundary (one short call each); without it those keep everything after the
header, like the runtime when the locator fails.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clonoth_fs import atomic_write_text, private_dir  # noqa: E402
from engine.thinking_leak import Locator, find_leak, split_text  # noqa: E402

_REPLY_TOOLS = ("finish", "ask", "intermediate_reply")
_BOT_LINE_RE = re.compile(r"^(\[\d{1,2}:\d{2}\] Bot: )(.*)$")
_HEADER_HINT_RE = re.compile(
    r"\A\s*[*#>_ ]*(?:[\U0001F9E0\U0001F4AD]"
    r"|(?:思维链过程|思维链|思维过程|思考过程)(?:\s*[（(][^）)]{1,20}[）)])?\s*(?:[:：]|\s)"  # compacted: "思维链 草，…"
    r"|(?:大脑\S{0,4})?思考中\s*(?:[:：]|\.{2,}|…)"
    r"|\S{0,6}\[?thought(?:\s*\]|\s)"  # gateway "지어thought", as copied: "?[thought ]?"
    r"|(?:思考|思路|推理过程|thinking|thoughts?)(?:\s*process)?\s*[*_]*\s*[:：])", re.IGNORECASE)
_ANCHOR_STOP_RE = re.compile(r"[\[\]*`\n]")
# A Bot line opening with only markers, no header word, then text.
_MARK_ONLY_RE = re.compile(r"\A\s*[*#>_ ]*(?:[\U0001F9E0\U0001F4AD][*#>_ ]*)+(?=\S)(?!思|thinking|thought)", re.IGNORECASE)


@dataclass
class Item:
    session: str
    where: str
    before: str
    after: str
    action: str


@dataclass
class FileWork:
    path: Path
    raw: bytes
    lines: list[str]
    changed: bool = False


def _cell(text: str, limit: int = 120) -> str:
    text = (text or "")[:limit].replace("\r", "").replace("\n", "⏎").replace("|", "\\|")
    return text or "（空）"


def _anchor(reply: str) -> str:
    """A plain-text run from the start of a reply, as it survives into a Bot line."""
    head = _ANCHOR_STOP_RE.split(reply.strip(), 1)[0]
    return re.sub(r"\s+", " ", head).strip()[:12]


def _text_parts(content: Any) -> list[tuple[Any, Any]]:
    """``(holder, key)`` of every text in a message content: the string itself or each text part."""
    if isinstance(content, list):
        return [(part, "text") for part in content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]
    return []


def _is_empty(content: Any) -> bool:
    if isinstance(content, list):
        return all(isinstance(p, dict) and p.get("type") == "text" and not str(p.get("text") or "").strip()
                   for p in content)
    return not str(content or "").strip()


async def _clean_assistant(entry: dict[str, Any], locate: Locator | None, session: str, line_no: int,
                           items: list[Item]) -> str:
    """'keep' | 'edit' | 'delete'."""
    thoughts: list[str] = []
    calls = entry.get("tool_calls") or []
    texts = [(entry, "content")] if isinstance(entry.get("content"), str) else _text_parts(entry.get("content"))
    for n, (holder, key) in enumerate(texts):
        before = holder[key]
        split = await split_text(before, has_calls=bool(calls), locate=locate)
        if split is None:
            continue
        thoughts.append(split[0])
        holder[key] = split[1]
        where = f"line {line_no} content" + (f"[{n}]" if holder is not entry else "")
        gone = _is_empty(entry.get("content")) and not calls
        items.append(Item(session, where, before, split[1], "整条删除" if gone else "剥离"))
    for call in calls if isinstance(calls, list) else []:
        args = call.get("arguments") if isinstance(call, dict) else None
        if call.get("name") not in _REPLY_TOOLS or not isinstance(args, dict) or not isinstance(args.get("text"), str):
            continue
        split = await split_text(args["text"], locate=locate)
        if split is not None and split[1].strip():
            thoughts.append(split[0])
            items.append(Item(session, f"line {line_no} {call['name']}.text", args["text"], split[1], "剥离"))
            args["text"] = split[1]
    if not thoughts:
        return "keep"
    if _is_empty(entry.get("content")) and not calls:
        return "delete"
    meta = entry.setdefault("meta", {}) if isinstance(entry.get("meta", {}), dict) else {}
    reasoning = "\n\n".join(p for p in (meta.get("reasoning") or "", *thoughts) if p)
    if reasoning:
        meta["reasoning"] = reasoning
    return "edit"


def _replies(entry: dict[str, Any]) -> list[str]:
    """The (already clean) reply texts of an assistant message."""
    content = entry.get("content")
    out = [content] if isinstance(content, str) else [h[k] for h, k in _text_parts(content)]
    for call in entry.get("tool_calls") or []:
        args = call.get("arguments") if isinstance(call, dict) else None
        if call.get("name") in _REPLY_TOOLS and isinstance(args, dict) and isinstance(args.get("text"), str):
            out.append(args["text"])
    return [t for t in out if t.strip()]


async def _clean_bot_lines(content: str, replies: list[str], locate: Locator | None, where: str,
                           session: str, items: list[Item]) -> str:
    """Bot lines of a group context record, cut at the stored reply they copy.

    Replies are already clean (this run or an earlier one), so a polluted line is cut
    where a reply's opening appears in it; otherwise the locator may name the start;
    a line with neither is thought only (the record truncates long lines) and goes.
    """
    out: list[str] = []
    for row in content.split("\n"):
        m = _BOT_LINE_RE.match(row)
        if not m or not _HEADER_HINT_RE.match(m.group(2)):
            out.append(row)
            continue
        text, cut, best = m.group(2), None, 0
        for reply in replies:  # the longest matching opening wins: short ones occur by chance
            anchor = _anchor(reply)
            at = text.rfind(anchor) if len(anchor) >= 6 else -1
            if at > 0 and len(anchor) > best:
                cut, best = text[at:], len(anchor)
        if cut is None and locate is not None:
            split = await split_text(text, locate=locate)
            if split is not None and split[1].strip() and split[1] != text and split[0]:
                cut = split[1]
        if cut is None and _MARK_ONLY_RE.match(text):
            cut = _MARK_ONLY_RE.sub("", text, count=1)  # "💭得嘞老大…": a marker glued to the reply
        if cut is None:
            items.append(Item(session, where, text, "", "整行删除"))
            continue
        items.append(Item(session, where, text, cut, "剥离"))
        out.append(m.group(1) + cut)
    return "\n".join(out)


async def plan(root: Path, locate: Locator | None) -> tuple[list[FileWork], list[Item]]:
    files: list[FileWork] = []
    items: list[Item] = []
    replies: list[str] = []
    paths = sorted((root / "data" / "conversations").glob("*.jsonl"))
    for path in paths:  # assistant messages first: Bot lines are cut at their cleaned replies
        raw = path.read_bytes()
        work = FileWork(path, raw, raw.decode("utf-8").splitlines(keepends=True))
        for i, line in enumerate(work.lines):
            if '"assistant"' not in line:
                continue
            entry = json.loads(line)
            if entry.get("role") != "assistant":
                continue
            action = await _clean_assistant(entry, locate, path.stem, i + 1, items)
            if action == "delete":
                work.lines[i], work.changed = "", True
                continue
            if action == "edit":
                work.lines[i], work.changed = json.dumps(entry, ensure_ascii=False) + "\n", True
            replies.extend(_replies(entry))
        files.append(work)
    for work in files:
        for i, line in enumerate(work.lines):
            if "Bot: " not in line or '"user"' not in line:
                continue
            entry = json.loads(line)
            if entry.get("role") != "user":
                continue
            content = entry.get("content")
            texts = [(entry, "content")] if isinstance(content, str) else _text_parts(content)
            for n, (holder, key) in enumerate(texts):
                where = f"line {i + 1} 群聊上下文 Bot 行" + (f"（content[{n}]）" if holder is not entry else "")
                new = await _clean_bot_lines(holder[key], replies, locate, where, work.path.stem, items)
                if new != holder[key]:
                    holder[key] = new
                    work.lines[i], work.changed = json.dumps(entry, ensure_ascii=False) + "\n", True
    return [w for w in files if w.changed], items


def render(items: list[Item], files: list[FileWork], *, located: bool) -> str:
    counts: dict[str, int] = {}
    for it in items:
        counts[it.action] = counts.get(it.action, 0) + 1
    out = ["# 思考过程外泄历史清理清单", "",
           f"- 文件：{len(files)} 个会话 JSONL；条目：{len(items)}（" + "，".join(f"{k} {v}" for k, v in counts.items()) + "）",
           f"- 无确定性边界的条目：{'定位调用（--locate）' if located else '未做定位调用，只去掉标题'}", "",
           "| 会话 | 位置 | 原文前 120 字 | 清理后前 120 字 | 处理 |", "|---|---|---|---|---|"]
    out += [f"| {it.session[:8]} | {it.where} | {_cell(it.before)} | {_cell(it.after)} | {it.action} |" for it in items]
    return "\n".join(out) + "\n"


def apply(root: Path, files: list[FileWork]) -> Path:
    for work in files:
        if work.path.read_bytes() != work.raw:
            raise SystemExit(f"{work.path} changed since it was read; stop the supervisor and run again")
    # 备份含会话内容：目录 0700，内部副本不必逐个收紧。
    backup = private_dir(root / "data" / f"_thinking_cleanup_backup_{time.strftime('%Y%m%d-%H%M%S')}") / "conversations"
    backup.mkdir(exist_ok=False)
    for work in files:
        shutil.copy2(work.path, backup / work.path.name)
        atomic_write_text(work.path, "".join(work.lines))
    return backup.parent


def _main_channel_locator(root: Path, channel_id: str = "") -> Locator:
    import httpx
    import yaml

    import clonoth_channels as chn
    from engine.model import channel_provider, create_provider, provider_options_for
    from engine.thinking_leak import provider_locator

    runtime_path = root / "config" / "runtime.yaml"
    runtime_cfg = yaml.safe_load(runtime_path.read_text(encoding="utf-8")) if runtime_path.exists() else {}
    rp = channel_provider(chn.get_channel(chn.load_config(root), channel_id, root=root))
    http = httpx.AsyncClient(timeout=httpx.Timeout(120.0))
    return provider_locator(create_provider(rp, llm_http=http, provider_options=provider_options_for(runtime_cfg or {}, rp)))


async def _run(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    locate = _main_channel_locator(root, args.channel) if args.locate else None
    files, items = await plan(root, locate)
    text = render(items, files, located=locate is not None)
    if args.plan:
        Path(args.plan).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.apply and files:
        print(f"backup: {apply(root, files)}", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--plan", default="", help="write the Markdown plan here instead of stdout")
    ap.add_argument("--locate", action="store_true", help="ask the main channel where unbounded replies start")
    ap.add_argument("--channel", default="", help="channel id for --locate (default: main)")
    ap.add_argument("--apply", action="store_true", help="back up and rewrite the files")
    asyncio.run(_run(ap.parse_args()))


if __name__ == "__main__":
    main()
