"""Offline install/config self-check (run after deploying or editing config).

    python scripts/doctor.py [--root .] [--config data/config.yaml] [--json] [--strict]

Each check yields {"name", "level": "error|warn|ok|skip", "detail"}. Exit code 1 when any
error is reported (with --strict, warnings count too). Nothing is written: config
migration runs in memory only, no service is started, and .env values are never
printed (only variable names). Permissions of secret files are checked on POSIX only.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_MODULES = (
    "fastapi", "uvicorn", "httpx", "yaml", "pydantic", "dotenv", "PIL", "msgpack",
    "mcp", "websockets", "nonebot", "bcrypt", "jwt",
)
OPTIONAL_MODULES = ("discord", "sympy", "akshare", "yfinance")


class Report:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []

    def add(self, name: str, level: str, detail: str = "") -> None:
        self.items.append({"name": name, "level": level, "detail": detail})

    def count(self, level: str) -> int:
        return sum(1 for item in self.items if item["level"] == level)


class _ErrorLogCapture(logging.Handler):
    """收集加载期 ERROR 日志：内置插件加载失败只写日志、不进 get_load_error，靠它暴露。"""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(f"{record.name}: {record.getMessage()}")


# ---------------------------------------------------------------------------
#  1. Dependencies
# ---------------------------------------------------------------------------

def check_dependencies(report: Report) -> None:
    for name in REQUIRED_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:
            report.add(f"deps.{name}", "error", f"无法导入：{type(exc).__name__}: {exc}")
        else:
            report.add(f"deps.{name}", "ok")
    for name in OPTIONAL_MODULES:
        # 可选依赖只确认已安装：akshare/yfinance 会拉起 pandas，低配服务器上真导入太重。
        if importlib.util.find_spec(name) is None:
            report.add(f"deps.{name}", "warn", "可选依赖未安装")
        else:
            report.add(f"deps.{name}", "ok")


# ---------------------------------------------------------------------------
#  2. Config structure
# ---------------------------------------------------------------------------

def _load_config_file(report: Report, name: str, path: Path) -> dict[str, Any] | None:
    import yaml

    import clonoth_channels

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        report.add(name, "error", f"{path.name} 无法解析：{type(exc).__name__}: {exc}")
        return None
    if not isinstance(data, dict):
        report.add(name, "error", f"{path.name} 顶层不是映射")
        return None
    if data.get("version") != 1:
        report.add(name, "error", f"{path.name} version 应为 1，实际为 {data.get('version')!r}")
        return None
    # 只做内存转换：migrate 传 root 会改写 config/nodes/*.yaml 与绘图预设，自检绝不能传。
    from supervisor.tts import check_config as check_audio
    from supervisor.tts.migration import migrate_config as migrate_audio
    data, _moved = migrate_audio(data)
    try:
        default_tts = check_audio(data.get("audio"))
        report.add(f"{name}.audio", "ok", f"TTS 默认后端：{default_tts or '未配置'}")
    except ValueError as exc:
        report.add(f"{name}.audio", "error", str(exc))
    cfg, _changed = clonoth_channels.migrate(data, root=None)
    ids = [str(c["id"]).strip() for c in clonoth_channels.channel_list(cfg)]
    if clonoth_channels.MAIN not in ids:
        # 常见原因：旧布局的 provider 块 api_key 为空，migrate 按“未填写的默认块”丢弃。
        report.add(name, "error", f"{path} 尚未配置主模型（可能是未填写的旧布局），"
                                  "请在设置页或配置文件中配置 main 渠道")
        return cfg
    report.add(name, "ok", f"{path.name}：{len(ids)} 个渠道")
    return cfg


def _leaves(value: Any):
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def _check_env_refs(report: Report, root: Path, raw: dict[str, Any]) -> None:
    import clonoth_channels

    # 与 resolve_ref 用同一个模式判断 ${VAR}，保证自检与运行时解析口径一致。
    env_ref = clonoth_channels._ENV_REF
    # 只取 .env 的键名判断是否存在，值不输出。
    dotenv_keys = {k for k, v in clonoth_channels.read_dotenv(root).items() if v.strip()}
    missing_vars: set[str] = set()
    for value in _leaves(raw):
        if not isinstance(value, str) or not value.strip():
            continue
        match = env_ref.match(value.strip())
        if match:
            var = match.group(1)
            if not os.environ.get(var, "").strip() and var not in dotenv_keys:
                missing_vars.add(var)
    if missing_vars:
        report.add("config.env", "warn", "环境变量与 .env 中都没有：" + ", ".join(sorted(missing_vars)))


def check_config(report: Report, root: Path, config_path: Path) -> dict[str, Any] | None:
    """返回用于渠道引用检查的配置：优先 data/config.yaml，不存在时退回 example。"""
    example = root / "config.example.yaml"
    example_cfg = None
    if example.is_file():
        example_cfg = _load_config_file(report, "config.example", example)
    else:
        report.add("config.example", "error", "缺少 config.example.yaml")
    if not config_path.is_file():
        report.add("config.data", "warn", f"{config_path} 不存在，请从 config.example.yaml 复制后填写")
        return example_cfg
    cfg = _load_config_file(report, "config.data", config_path)
    if cfg is not None:
        import yaml

        _check_env_refs(report, root, yaml.safe_load(config_path.read_text(encoding="utf-8")))
    return cfg


# ---------------------------------------------------------------------------
#  Secret file permissions
# ---------------------------------------------------------------------------

def _secret_paths(root: Path) -> list[Path]:
    """含密钥或会话内容的文件与备份目录（写入方见 clonoth_fs 的 secret=True / private_dir）。"""
    data = root / "data"
    paths = [root / ".env", data / "config.yaml", data / "web_auth.json", data / ".admin_token"]
    if data.is_dir():
        # config_store 的 config.yaml.bak（解析失败时挪走的原文件）与 config.yaml.bak-*（迁移前副本）；
        # _*_backup_* 是清理/迁移脚本的备份目录。
        paths += sorted(data.glob("config.yaml.bak*")) + sorted(p for p in data.glob("_*_backup_*") if p.is_dir())
    return paths


def _behind_private_dir(path: Path, root: Path) -> bool:
    """工作区内某层上级目录已是 0700 类（group/other 无任何权限）时，其他用户进不来，不必再报。"""
    for parent in path.parents:
        if parent.stat().st_mode & 0o077 == 0:
            return True
        if parent == root:
            return False
    return False


def check_permissions(report: Report, root: Path) -> None:
    from clonoth_fs import posix_modes

    if not posix_modes():
        report.add("perms", "skip", "当前平台权限位不反映实际访问控制（如 Windows ACL），跳过")
        return
    loose = 0
    for path in _secret_paths(root):
        try:
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            continue
        if not mode & 0o077 or _behind_private_dir(path, root):
            continue
        loose += 1
        fix = "chmod 700" if path.is_dir() else "chmod 600"
        report.add(f"perms.{path.relative_to(root).as_posix()}", "warn",
                   f"{path} 权限 {mode:04o}，group/other 可访问；修复：{fix} '{path}'")
    if not loose:
        report.add("perms", "ok")


# ---------------------------------------------------------------------------
#  3~5. Nodes, delegate targets, channel references
# ---------------------------------------------------------------------------

def _load_plugins(report: Report, root: Path, capture: _ErrorLogCapture) -> None:
    """按 supervisor/state.py::_init_hooks_and_sessions 的方式加载插件，让插件声明节点就位。

    写文件副作用评估：插件导入与 handler 构造不落盘；唯一的节点文件写入
    ensure_worker_node_yaml 只在 routes/admin_config.list_nodes 与运行期 spawn_worker 里调用，
    所以这里不调用 list_nodes，直接用 load_node。
    """
    from engine.builtin.loader import auto_discover_and_register
    from engine.context import EngineContext
    from engine.faces.nodes import PluginNodesFace
    from engine.faces.routes import PluginRoutesFace
    from engine.hooks import HookRegistry
    from engine.hooks.loader import (
        _is_enabled_python_plugin,
        _is_plugin_package,
        get_load_error,
        load_external_plugins,
    )

    registry = HookRegistry()
    ctx = EngineContext(hooks=registry)
    ctx.contributions.mount("routes", PluginRoutesFace())
    ctx.contributions.mount("nodes", PluginNodesFace())
    from engine.faces.prompts import PluginPromptsFace
    ctx.contributions.mount("prompts", PluginPromptsFace())
    auto_discover_and_register(registry, context=ctx)
    for message in capture.messages:
        report.add("plugins.builtin", "error", message)
    plugins_dir = root / "plugins"
    load_external_plugins(registry, plugins_dir, context=ctx, process="supervisor")
    if plugins_dir.is_dir():
        for entry in sorted(plugins_dir.iterdir()):
            if not (_is_plugin_package(entry) or _is_enabled_python_plugin(entry)):
                continue
            error = get_load_error(entry.name)
            if error:
                report.add(f"plugins.{entry.stem}", "error", error)


def _node_ids(root: Path) -> set[str]:
    from engine.faces.nodes import iter_declared_nodes

    ids = {row["id"] for row in iter_declared_nodes()}
    nodes_dir = root / "config" / "nodes"
    if nodes_dir.is_dir():
        for path in nodes_dir.glob("*.yaml"):
            stem = path.stem.removesuffix(".local")
            if not stem.startswith("_"):
                ids.add(stem)
    directory = root / "engine" / "builtin" / "nodes"
    if directory.is_dir():
        ids.update(path.stem for path in directory.glob("*.yaml"))
    return ids


def check_nodes(report: Report, root: Path) -> dict[str, Any]:
    from engine.node import load_node

    capture = _ErrorLogCapture()
    logging.getLogger().addHandler(capture)
    try:
        _load_plugins(report, root, capture)
        nodes: dict[str, Any] = {}
        for nid in sorted(_node_ids(root)):
            try:
                node = load_node(root, nid)
            except Exception as exc:
                report.add(f"nodes.{nid}", "error", f"加载异常：{type(exc).__name__}: {exc}")
                continue
            if node is None:
                report.add(f"nodes.{nid}", "error", "load_node 返回 None（kind/type 不合法或文件无法解析）")
                continue
            nodes[nid] = node
    finally:
        logging.getLogger().removeHandler(capture)
    report.add("nodes", "ok", f"{len(nodes)} 个节点可加载")
    return nodes


def check_presets(report: Report, root: Path, nodes: dict[str, Any]) -> None:
    """AI 节点绑定的提示词预设：用引擎同一套解析与渲染（engine.prompt.assemble_prompt）。

    预设或片段缺失、校验失败报 error；片段用模板代替报 warn；config/nodes 下残留的
    旧 include 片段（_*.md）报 error 并指向迁移脚本。
    """
    from engine.node import Node
    from engine.prompt import assemble_prompt, node_preset_id
    from engine.prompt_presets import MIGRATE_HINT, TARGET_NODE, PresetError, load_preset, node_target, resolve_fragment

    leftovers = sorted(p.name for p in (root / "config" / "nodes").glob("_*.md"))
    if leftovers:
        report.add("prompts.legacy", "error", f"config/nodes 下仍有旧 include 片段 {leftovers}：{MIGRATE_HINT}")
    from_template: dict[str, tuple[Any, list[str]]] = {}
    for nid, node in sorted(nodes.items()):
        if not isinstance(node, Node) or node.type != "ai":
            continue
        pid = node_preset_id(node)
        try:
            preset = load_preset(root, pid)
            if preset.target != node_target(nid):
                raise PresetError(f"预设 {pid} 的 target 是 {preset.target}，节点 {nid} 需要 {node_target(nid)}")
            if preset.target == TARGET_NODE:
                assemble_prompt(root, node, preset=preset)
            resolved = [(name, resolve_fragment(root, name)) for name in preset.fragment_names()]
        except PresetError as exc:
            report.add(f"nodes.{nid}.preset", "error", str(exc))
            continue
        for name, res in resolved:
            if res.from_template:
                from_template.setdefault(name, (res, []))[1].append(nid)
    for name, (res, users) in sorted(from_template.items()):
        report.add(f"prompts.fragments.{name}", "warn",
                   f"{res.requested.relative_to(root.resolve()).as_posix()} 不存在，使用模板 "
                   f"{res.path.relative_to(root.resolve()).as_posix()}（引用方：{', '.join(users)}）")


def check_delegates(report: Report, root: Path, nodes: dict[str, Any]) -> None:
    """运行期 runner 对缺失委派目标静默降级，这里提前报出来。"""
    from engine.node import load_node

    missing: dict[str, list[str]] = {}
    for nid, node in nodes.items():
        for target in node.delegate_targets:
            if target in nodes or load_node(root, target) is not None:
                continue
            missing.setdefault(target, []).append(nid)
    for target, owners in sorted(missing.items()):
        report.add(f"delegates.{target}", "error", "委派目标无法加载，引用方：" + ", ".join(sorted(owners)))
    if not missing:
        report.add("delegates", "ok")


def check_channels(report: Report, cfg: dict[str, Any] | None, nodes: dict[str, Any]) -> None:
    import clonoth_channels

    if cfg is None:
        report.add("channels", "error", "没有可用的配置，跳过渠道引用检查")
        return
    ids = {str(c["id"]).strip() for c in clonoth_channels.channel_list(cfg)}
    problems = 0
    # 按错误信息归组：缺 main 时每个节点报同一句，合并成一条更易读。
    failures: dict[str, list[str]] = {}
    for nid, node in sorted(nodes.items()):
        # tool/script 节点不调用模型，不需要渠道。
        if node.type != "ai":
            continue
        try:
            channel = clonoth_channels.node_channel(cfg, nid)
        except clonoth_channels.ChannelError as exc:
            failures.setdefault(str(exc), []).append(nid)
            continue
        if not channel.enabled:
            report.add(f"channels.{nid}", "warn", f"引用的渠道 {channel.id} 已停用")
            problems += 1
    for message, owners in sorted(failures.items()):
        report.add("channels.nodes", "error", f"{message}（节点：{', '.join(owners)}）")
        problems += 1
    for role in clonoth_channels.FALLBACK_ROLES:
        for cid in clonoth_channels.fallback_ids(cfg, role):
            if cid not in ids:
                report.add(f"channels.fallback.{role}.{cid}", "error", f"{role} 备用链路引用的渠道不存在：{cid}")
                problems += 1
    if not problems:
        report.add("channels", "ok")


# ---------------------------------------------------------------------------
#  6. Frontend build output
# ---------------------------------------------------------------------------

def check_frontend(report: Report, root: Path) -> None:
    if (root / "adapters" / "web" / "frontend" / "dist" / "index.html").is_file():
        report.add("frontend.dist", "ok")
    else:
        # 服务器不构建前端；缺产物时 Supervisor 启动会尝试自动构建，应在构建机构建后同步 dist/。
        report.add("frontend.dist", "warn", "缺少 adapters/web/frontend/dist/index.html，请在构建机 npm run build 后同步")


def run(root: Path, config_path: Path) -> Report:
    report = Report()
    check_dependencies(report)
    if report.count("error"):
        # 核心依赖缺失时后续检查会在导入阶段失败，只报依赖问题。
        return report
    cfg = check_config(report, root, config_path)
    nodes = check_nodes(report, root)
    check_presets(report, root, nodes)
    check_delegates(report, root, nodes)
    check_channels(report, cfg, nodes)
    check_frontend(report, root)
    check_permissions(report, root)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clonoth offline install/config self-check")
    parser.add_argument("--root", default=str(ROOT), help="workspace root (default: this repository)")
    parser.add_argument("--config", default="data/config.yaml", help="config path, relative to --root")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--strict", action="store_true", help="warnings also fail")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = root / config_path
    # 运行期日志不混进报告；加载失败另由 _ErrorLogCapture 收集。
    logging.basicConfig(level=logging.CRITICAL)
    report = run(root, config_path)

    errors, warns = report.count("error"), report.count("warn")
    failed = bool(errors or (args.strict and warns))
    if args.json:
        print(json.dumps({"ok": not failed, "errors": errors, "warnings": warns, "checks": report.items},
                         ensure_ascii=False, indent=2))
    else:
        for item in report.items:
            if item["level"] == "ok" and not item["detail"]:
                continue
            print(f"[{item['level'].upper():5}] {item['name']}" + (f": {item['detail']}" if item["detail"] else ""))
        print(f"doctor: {errors} error(s), {warns} warning(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
