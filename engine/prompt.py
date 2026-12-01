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

from .node import Node

logger = logging.getLogger(__name__)

DEFAULT_PROMPT = "你是一个 AI 节点。请根据指令完成处理。\n"

INCLUDE_RE = re.compile(r'\{\{include:([^}]+)\}\}')
INCLUDE_MAX_DEPTH = 3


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


def example_template_path(path: Path) -> Path:
    """本地配置 ``foo.ext`` 对应的入库模板 ``foo.example.ext``（同目录）。"""
    return path.with_name(f"{path.stem}.example{path.suffix}")


def resolve_include(nodes_dir: Path, name: str) -> IncludeResolution:
    """定位 include 目标：本地文件优先，缺失时用同目录 example 模板；不能逃逸出 nodes_dir。"""
    root = nodes_dir.resolve()
    requested = (root / name).resolve()
    try:
        requested.relative_to(root)
    except ValueError:
        return IncludeResolution(name, requested, None, f"路径逃逸出 {root}")
    if requested.is_file():
        return IncludeResolution(name, requested, requested)
    template = example_template_path(requested)
    if template.is_file():
        return IncludeResolution(name, requested, template)
    return IncludeResolution(name, requested, None, f"{requested} 与模板 {template} 都不存在")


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
        if _depth > INCLUDE_MAX_DEPTH:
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
            return ""
        # 递归展开被包含文件中的 include
        return expand_includes(content, nodes_dir, on_resolve=on_resolve, _depth=_depth + 1)

    return INCLUDE_RE.sub(_repl, text)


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
    Returns processed block list for ai_step to consume.
    """
    nodes_dir = workspace_root / "config" / "nodes"
    merged = _build_variables(workspace_root, node, variables)

    result: list[dict[str, Any]] = []
    for block in blocks:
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
        content = expand_includes(content, nodes_dir)
        content = _render_variables(content, merged)

        entry: dict[str, Any] = {"role": role, "content": content}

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

    return result if result else [{"role": "system", "content": DEFAULT_PROMPT}]


def assemble_prompt(
    workspace_root: Path,
    node: Node,
    *,
    variables: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """渲染节点的 prompt 模板，返回消息列表。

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
        return [{"role": "system", "content": DEFAULT_PROMPT}]

    nodes_dir = workspace_root / "config" / "nodes"
    expanded = expand_includes(raw_str, nodes_dir)

    # [2026-09-14] Why: 转义解码原先在变量替换之后执行，dispatch 指令作为
    # {{instruction}} 注入模板后一同被 unicode_escape 解码，指令含字面反斜杠
    # 序列（如正则 \x{...}、\u 字面量）时直接抛 "truncated \xXX escape"
    # 崩掉整个引擎步骤。How: 把转义解码提前到变量替换之前，模板作者的转义
    # 仍然生效，变量值作为字面数据不再参与解码；模板自身含非法转义时保留
    # 原样而不是崩溃。Purpose: 模板能力不变，动态内容不再引爆渲染。
    try:
        expanded = expanded.encode('raw_unicode_escape').decode('unicode_escape')
    except UnicodeDecodeError:
        pass

    merged = _build_variables(workspace_root, node, variables)

    # 拆分静态/动态段
    marker = "# %%DYNAMIC%%"
    if marker in expanded:
        raw_static, raw_dynamic = expanded.split(marker, 1)
        static_variables = _build_variables(workspace_root, node, None)
        static_variables.pop("now")
        static_part = _render_variables(raw_static, static_variables).strip()
        dynamic_part = _render_variables(raw_dynamic, merged).strip()
        msgs: list[dict[str, Any]] = []
        if static_part:
            msgs.append({"role": "system", "content": static_part})
        if dynamic_part:
            msgs.append({"role": "system", "content": dynamic_part})
        return msgs if msgs else [{"role": "system", "content": ""}]

    # 没有标记，整体作为一条 system 消息
    return [{"role": "system", "content": _render_variables(expanded, merged)}]
