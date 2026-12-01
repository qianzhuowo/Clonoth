from __future__ import annotations

import locale
import logging
# 2026-05-14: adapters/ is now a project directory, so this module aliases the
# standard-library platform import explicitly. This keeps OS metadata collection
# using the stdlib API while avoiding confusion with project-local modules.
import platform as _stdlib_platform
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from clonoth_runtime import example_template_path, local_or_template

from .node import Node
from .prompt_segments import SegmentedText

logger = logging.getLogger(__name__)

DEFAULT_PROMPT = "你是一个 AI 节点。请根据指令完成处理。\n"

INCLUDE_RE = re.compile(r'\{\{include:([^}]+)\}\}')
INCLUDE_MAX_DEPTH = 3
INSTRUCTION_VAR = "{{instruction}}"


@dataclass(frozen=True)
class IncludeResolution:
    """一条 ``{{include:name}}`` 的解析结果。

    requested：指令指向的文件（config/nodes/<name>）；
    path：实际读取的文件——requested 本身，或它缺失时的同目录 example 模板；None 表示无法解析；
    error：无法解析的原因。
    """

    name: str
    requested: Path
    path: Path | None
    error: str = ""

    @property
    def from_template(self) -> bool:
        return self.path is not None and self.path != self.requested


def resolve_include(nodes_dir: Path, name: str) -> IncludeResolution:
    """定位 include 目标：本地文件优先，缺失时用同目录 example 模板（clonoth_runtime.local_or_template）；
    不能逃逸出 nodes_dir。"""
    root = nodes_dir.resolve()
    requested = (root / name).resolve()
    try:
        requested.relative_to(root)
    except ValueError:
        return IncludeResolution(name, requested, None, f"路径逃逸出 {root}")
    found = local_or_template(requested)
    if found is not None:
        return IncludeResolution(name, requested, found)
    return IncludeResolution(
        name, requested, None, f"{requested} 与模板 {example_template_path(requested)} 都不存在")


_logged_includes: set[tuple[str, str, str]] = set()


def _log_include(res: IncludeResolution) -> None:
    """每种结果每个进程只记一次（提示词每次推理都会组装，不能每次刷日志）。"""
    if not (res.from_template or res.path is None):
        return
    key = (str(res.requested), str(res.path), res.error)
    if key in _logged_includes:
        return
    _logged_includes.add(key)
    if res.path is None:
        logger.warning("{{include:%s}} 无法解析，已替换为空：%s", res.name, res.error)
    else:
        logger.warning("{{include:%s}} 的本地文件 %s 不存在，改用模板 %s", res.name, res.requested, res.path)


def _include_text(name: str, nodes_dir: Path, on_resolve: Callable[[IncludeResolution], None],
                  depth: int) -> tuple[IncludeResolution, str]:
    """解析一条 include 并读取、递归展开其内容；无法解析时文本为空。"""
    if depth > INCLUDE_MAX_DEPTH:
        res = IncludeResolution(name, nodes_dir / name, None, f"嵌套超过 {INCLUDE_MAX_DEPTH} 层（可能循环引用）")
    else:
        res = resolve_include(nodes_dir, name)
    content = ""
    if res.path is not None:
        try:
            content = res.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            res = IncludeResolution(name, res.requested, None, f"读取 {res.path} 失败：{exc}")
    on_resolve(res)
    if res.path is None:
        return res, ""
    # 递归展开被包含文件中的 include
    return res, expand_includes(content, nodes_dir, on_resolve=on_resolve, _depth=depth + 1)


def expand_includes(
    text: str,
    nodes_dir: Path,
    *,
    on_resolve: Callable[[IncludeResolution], None] = _log_include,
    _depth: int = 0,
) -> str:
    """展开 {{include:filename}} 指令，读取 config/nodes/ 下的文件并内联（唯一实现）。

    本地文件缺失时用同目录 ``*.example.*`` 模板；无法解析（都不存在、路径逃逸、
    读取失败、嵌套超过 INCLUDE_MAX_DEPTH 层）的指令替换为空串。每条指令的解析结果交给
    on_resolve：默认记 warning；scripts/doctor.py 传入收集器，把同一结果报成自检项。
    """

    def _repl(m: re.Match) -> str:
        name = m.group(1).strip()
        if not name:
            return m.group(0)
        return _include_text(name, nodes_dir, on_resolve, _depth)[1]

    return INCLUDE_RE.sub(_repl, text)


def _template_pieces(text: str, nodes_dir: Path, *, label: str, owner: str, ref: dict[str, Any]) -> SegmentedText:
    """模板按来源切片：字面文字是 preset_entry，每条 include 是一整段 fragment（嵌套 include 并入其中）。"""
    out = SegmentedText()
    pos = 0
    for m in INCLUDE_RE.finditer(text):
        out.add("preset_entry", text[pos:m.start()], label=label, owner=owner, ref=ref)
        pos = m.end()
        name = m.group(1).strip()
        if not name:
            out.add("preset_entry", m.group(0), label=label, owner=owner, ref=ref)
            continue
        res, body = _include_text(name, nodes_dir, _log_include, 0)
        out.add("fragment", body, label=name, owner=owner,
                ref={"fragment": name, "file": str(res.path or res.requested), "private": not res.from_template})
    out.add("preset_entry", text[pos:], label=label, owner=owner, ref=ref)
    return out


def _map_pieces(src: SegmentedText, fn: Callable[[str], str]) -> SegmentedText:
    out = SegmentedText(scope=src.scope)
    for p in src.pieces:
        out.add(p.kind, fn(p.text), label=p.label, owner=p.owner, ref=p.ref)
    return out


def _render_pieces(src: SegmentedText, variables: dict[str, str], *, scope: str) -> SegmentedText:
    """逐片替换变量；``{{instruction}}`` 把所在片切成「前文 / turn_input / 后文」三段（变量存在时）。"""
    out = SegmentedText(scope=scope)
    instruction = variables.get("instruction")
    for p in src.pieces:
        chunks = p.text.split(INSTRUCTION_VAR) if instruction is not None else [p.text]
        for i, chunk in enumerate(chunks):
            if i:
                out.add("turn_input", instruction, label="本轮输入", owner=p.owner, ref={})
            out.add(p.kind, _render_variables(chunk, variables), label=p.label, owner=p.owner, ref=p.ref)
    return out


def _split_marker(src: SegmentedText, marker: str) -> tuple[SegmentedText, SegmentedText] | None:
    for i, p in enumerate(src.pieces):
        at = p.text.find(marker)
        if at < 0:
            continue
        before = SegmentedText(pieces=list(src.pieces[:i]))
        before.add(p.kind, p.text[:at], label=p.label, owner=p.owner, ref=p.ref)
        after = SegmentedText()
        after.add(p.kind, p.text[at + len(marker):], label=p.label, owner=p.owner, ref=p.ref)
        for q in src.pieces[i + 1:]:
            after.add(q.kind, q.text, label=q.label, owner=q.owner, ref=q.ref)
        return before, after
    return None


def _decode_escapes(text: str) -> str:
    return text.encode('raw_unicode_escape').decode('unicode_escape')


def _default_prompt(node: Node) -> list[dict[str, Any]]:
    msg = SegmentedText()
    msg.add("preset_entry", DEFAULT_PROMPT, label="默认提示词", owner=node.id, ref={"preset": node.id, "entry_id": "default"})
    return [msg.message("system")]


def _render_variables(text: str, variables: dict[str, str]) -> str:
    """替换 {{key}} 占位符。未匹配的保留原样。"""
    def _repl(m: re.Match) -> str:
        key = m.group(1).strip()
        return variables.get(key, m.group(0))
    return re.sub(r'\{\{(\w+)\}\}', _repl, text)


def _build_variables(
    workspace_root: Path,
    node: Node,
    variables: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build merged template variable dict for prompt rendering."""
    merged: dict[str, str] = {}
    if variables:
        merged.update(variables)
    merged.setdefault("node_id", node.id)
    merged.setdefault("node_name", node.name)
    merged.setdefault("now", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    merged.setdefault("default_language", "zh-CN")
    merged.setdefault("workspace_root", str(workspace_root.resolve()))
    merged.setdefault("os_name", _stdlib_platform.system())
    merged.setdefault("os_version", _stdlib_platform.version())
    merged.setdefault("timezone", str(datetime.now().astimezone().tzinfo or "UTC"))
    merged.setdefault("user_language", locale.getdefaultlocale()[0] or "en_US")
    return merged


def _assemble_block_prompt(
    workspace_root: Path,
    node: Node,
    blocks: list,
    variables: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Process prompt in block list mode.

    Each block: {role, content?, depth?}
    Special role "history" marks the conversation history insertion point.
    Returns processed block list for ai_step to consume; each block carries ``_segments``.
    """
    nodes_dir = workspace_root / "config" / "nodes"
    merged = _build_variables(workspace_root, node, variables)

    result: list[dict[str, Any]] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            continue

        # Skip disabled blocks
        if block.get("enabled") is False:
            continue

        role = str(block.get("role") or "").strip()
        if not role:
            continue

        # History marker — no content processing
        if role == "history":
            result.append({"role": "history"})
            continue

        content = str(block.get("content") or "").strip()
        if not content:
            continue

        # Expand includes and render variables
        pieces = _template_pieces(content, nodes_dir, label=node.name or node.id, owner=node.id,
                                  ref={"preset": node.id, "entry_id": f"block:{index}"})
        entry = _render_pieces(pieces, merged, scope="static").message(role)

        # Optional depth (parsed for forward-compat; used by ai_step)
        raw_depth = block.get("depth")
        if raw_depth is not None:
            try:
                entry["depth"] = int(raw_depth)
            except (ValueError, TypeError):
                pass

        result.append(entry)

    # Ensure a history marker exists; if user didn't specify one, append at end
    if not any(isinstance(b, dict) and b.get("role") == "history" for b in result):
        result.append({"role": "history"})

    return result if result else _default_prompt(node)


def assemble_prompt(
    workspace_root: Path,
    node: Node,
    *,
    variables: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """渲染节点的 prompt 模板，返回消息列表（每条带 ``_segments``，见 engine/prompt_segments.py）。

    字符串模式（prompt 为 str）：
      返回 list[{"role": "system", "content": str}]（1-2 条）。
      使用 # %%DYNAMIC%% 标记拆分静态/动态段。

    列表模式（prompt 为 list）：
      返回 block 列表，可含 {"role": "history"}（历史展开标记）等。
      不使用 %%DYNAMIC%%，由块排列控制缓存边界。
    """
    raw = node.prompt

    # Block list mode
    if isinstance(raw, list):
        return _assemble_block_prompt(workspace_root, node, raw, variables)

    # String mode (existing behavior)
    raw_str = raw.strip() if raw else ""
    if not raw_str:
        return _default_prompt(node)

    nodes_dir = workspace_root / "config" / "nodes"
    pieces = _template_pieces(raw_str, nodes_dir, label=node.name or node.id, owner=node.id,
                              ref={"preset": node.id, "entry_id": "prompt"})

    # [2026-09-14] Why: 转义解码原先在变量替换之后执行，dispatch 指令作为
    # {{instruction}} 注入模板后一同被 unicode_escape 解码，指令含字面反斜杠
    # 序列（如正则 \x{...}、\u 字面量）时直接抛 "truncated \xXX escape"
    # 崩掉整个引擎步骤。How: 把转义解码提前到变量替换之前，模板作者的转义
    # 仍然生效，变量值作为字面数据不再参与解码；模板自身含非法转义时保留
    # 原样而不是崩溃。Purpose: 模板能力不变，动态内容不再引爆渲染。
    # 是否解码按整份模板判定，再逐片解码（片边界只在 include 指令处，不会切开转义序列）。
    try:
        _decode_escapes(pieces.text)
        pieces = _map_pieces(pieces, _decode_escapes)
    except UnicodeDecodeError:
        pass

    merged = _build_variables(workspace_root, node, variables)

    # 拆分静态/动态段
    split = _split_marker(pieces, "# %%DYNAMIC%%")
    if split is not None:
        raw_static, raw_dynamic = split
        static_variables = _build_variables(workspace_root, node, None)
        static_variables.pop("now")
        static_part = _render_pieces(raw_static, static_variables, scope="static").strip()
        dynamic_part = _render_pieces(raw_dynamic, merged, scope="dynamic").strip()
        msgs: list[dict[str, Any]] = []
        if static_part.text:
            msgs.append(static_part.message("system"))
        if dynamic_part.text:
            msgs.append(dynamic_part.message("system"))
        return msgs if msgs else [SegmentedText().message("system")]

    # 没有标记，整体作为一条 system 消息
    return [_render_pieces(pieces, merged, scope="static").message("system")]
