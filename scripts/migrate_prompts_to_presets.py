"""一次性迁移：节点 YAML 的 prompt / {{include}} 片段 → config/prompts/ 预设与片段。

用法（在仓库根目录）：
    python scripts/migrate_prompts_to_presets.py --check   # 只报告，不写任何文件
    python scripts/migrate_prompts_to_presets.py           # 自检全部通过后才写

做什么：
1. config/nodes/*.yaml（含 .local.yaml）以及插件包内 nodes/*.yaml 里的 prompt：
   按 {{include:X}} 切成片段条目与文本条目（全部 system；拼装时相邻合并成一条，文字条目保留
   与相邻条目之间除一个换行外的原样空白），
   `# %%DYNAMIC%%` 之后的部分变成 `scope: dynamic` 条目，末尾补 `slot: history`。
   X.yaml → config/prompts/X.example.yaml；X.local.yaml → config/prompts/X.yaml（私有）；
   插件节点 → 插件包内 prompts/<id>.yaml（需在 PLUGIN_META 声明 prompts）。
   没有 prompt 的 AI 节点生成只含旧默认提示词的预设。随后从节点 YAML 删除 prompt（其余文本原样保留）。
2. config/nodes/_X.md 片段原文搬到 config/prompts/fragments/：有模板（_X.example.md 或
   fragments/X.example.md）的 _X.md 是私有文件 → fragments/X.md；没有模板的 _X.md 是入库片段 →
   fragments/X.example.md；_X.example.md → fragments/X.example.md。逐字节复制，校验后删除原文件。
3. 自检：对每个节点，用本脚本内冻结的旧拼装逻辑（include 展开、unicode_escape 解码、%%DYNAMIC%%
   拆分、变量替换）与新引擎 engine.prompt.assemble_prompt 各渲染一次固定输入，按顺序拼接各条消息
   正文比较：静态部分必须是逐字一致的一条 system；动态部分（各条进本轮动态上下文）只允许切分点空白不同；任何不一致、无法解析的
   include、含转义的共享片段都使整次运行失败，不写任何文件。prompt 含转义序列的节点单独列出。

幂等：目标文件已存在且内容相同视为已完成；内容不同则报错不覆盖。写入只经 clonoth_fs。

服务器运行条件与顺序：
- 必须先 `git pull` 到含本脚本的提交（脚本用新引擎渲染对照；旧代码读不了新格式，新代码读不了旧格式）。
- 用仓库自己的解释器（.venv），只读写 config/ 与插件包内文件，不访问网络、不需要 data/ 或 API key。
- 运行时可以不停服，但从 pull 到重启之间旧进程仍按内存里的旧节点工作；新进程必须在迁移
  完成后才启动（未迁移的节点 YAML 含 prompt 会加载失败）。顺序：pull → --check → 运行 → 重启。
- 失败时不写任何文件，修正后重跑即可；成功后再跑一次应输出“无需迁移”。
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clonoth_fs import atomic_write_text, remove_file  # noqa: E402
from clonoth_runtime import local_or_template  # noqa: E402

LEGACY_INCLUDE_RE = re.compile(r"\{\{include:([^}]+)\}\}")
LEGACY_DYNAMIC_MARKER = "# %%DYNAMIC%%"
LEGACY_DEFAULT_PROMPT = "你是一个 AI 节点。请根据指令完成处理。\n"
FRAGMENT_NAMES = {"shared": "通用规则", "persona": "人设"}
FIXED_VARS = {
    "now": "2000-01-01 00:00 UTC", "instruction": "<<本轮指令>>", "default_language": "zh-CN",
    "workspace_root": "/workspace", "os_name": "OS", "os_version": "1", "timezone": "UTC", "user_language": "zh_CN",
}


@dataclass
class Plan:
    writes: dict[Path, str] = field(default_factory=dict)       # 新文件 / 改写的节点 YAML
    removes: list[Path] = field(default_factory=list)
    fragments: dict[str, str] = field(default_factory=dict)     # 片段名 → 迁移后可读到的原文
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    escapes: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


# ---------------------------------------------------------------- 冻结的旧逻辑（仅自检用）

def _decode_escapes(text: str) -> str:
    return text.encode("raw_unicode_escape").decode("unicode_escape")


def _render(text: str, variables: dict[str, str]) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: variables.get(m.group(1).strip(), m.group(0)), text)


def _legacy_include(nodes_dir: Path, name: str, depth: int) -> str:
    if depth > 3:
        raise ValueError(f"{{{{include:{name}}}}} 嵌套超过 3 层")
    found = local_or_template((nodes_dir / name).resolve())
    if found is None:
        raise ValueError(f"{{{{include:{name}}}}} 无法解析")
    return _legacy_expand(found.read_text(encoding="utf-8"), nodes_dir, depth + 1)


def _legacy_expand(text: str, nodes_dir: Path, depth: int = 0) -> str:
    return LEGACY_INCLUDE_RE.sub(lambda m: _legacy_include(nodes_dir, m.group(1).strip(), depth), text)


def legacy_texts(prompt: str, nodes_dir: Path, variables: dict[str, str]) -> tuple[str, str]:
    """旧 engine/prompt.py 字符串模式的 (静态 system 文本, 动态段文本)。"""
    raw = prompt.strip()
    if not raw:
        return LEGACY_DEFAULT_PROMPT, ""
    pieces: list[str] = []
    pos = 0
    for m in LEGACY_INCLUDE_RE.finditer(raw):
        pieces.append(raw[pos:m.start()])
        pieces.append(_legacy_include(nodes_dir, m.group(1).strip(), 0))
        pos = m.end()
    pieces.append(raw[pos:])
    try:
        _decode_escapes("".join(pieces))
        pieces = [_decode_escapes(p) for p in pieces]
    except UnicodeDecodeError:
        pass
    text = "".join(pieces)
    at = text.find(LEGACY_DYNAMIC_MARKER)
    if at < 0:
        return _render(text, variables), ""
    static_vars = {k: v for k, v in variables.items() if k not in ("now", "instruction")}
    return _render(text[:at], static_vars).strip(), _render(text[at + len(LEGACY_DYNAMIC_MARKER):], variables).strip()


# ---------------------------------------------------------------- 比较

def same_modulo_cuts(old: str, parts: list[str]) -> bool:
    """old 与按顺序拼接的 parts 相同，只允许每个切分点两侧的空白不同。"""
    pos = 0
    for part in parts:
        while pos < len(old) and old[pos].isspace():
            pos += 1
        if not old.startswith(part, pos):
            return False
        pos += len(part)
    return not old[pos:].strip()


# ---------------------------------------------------------------- 生成

class _Dumper(yaml.SafeDumper):
    pass


def _str_repr(dumper: yaml.SafeDumper, value: str) -> Any:
    if "\n" in value:
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", value)


_Dumper.add_representer(str, _str_repr)


def dump_preset(preset: dict[str, Any]) -> str:
    return yaml.dump(preset, Dumper=_Dumper, allow_unicode=True, sort_keys=False, width=10_000)


def fragment_name(include: str) -> str:
    if not include.endswith(".md"):
        raise ValueError(f"{{{{include:{include}}}}} 不是 .md 文件，需手工迁移")
    parts = include[:-3].split("/")
    parts[-1] = parts[-1].lstrip("_")
    name = "/".join(parts)
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", name):
        raise ValueError(f"{{{{include:{include}}}}} 无法映射为合法片段名")
    return name


def build_entries(prompt: str) -> tuple[list[dict[str, Any]], set[str]]:
    raw = prompt.strip()
    if not raw:
        return [{"id": "main", "name": "主提示词", "role": "system", "content": LEGACY_DEFAULT_PROMPT.strip()},
                {"slot": "history"}], set()
    at = raw.find(LEGACY_DYNAMIC_MARKER)
    static, dynamic = (raw, "") if at < 0 else (raw[:at], raw[at + len(LEGACY_DYNAMIC_MARKER):])
    entries: list[dict[str, Any]] = []
    includes: set[str] = set()
    ids: set[str] = set()

    def new_id(base: str) -> str:
        eid, n = base, 2
        while eid in ids:
            eid, n = f"{base}-{n}", n + 1
        ids.add(eid)
        return eid

    def decode(text: str) -> str:
        try:
            return _decode_escapes(text)
        except UnicodeDecodeError:
            return text

    def fragment_entry(inc: str, scope: str) -> dict[str, Any]:
        includes.add(inc)
        name = fragment_name(inc)
        entry = {"id": new_id(name.replace("/", "-")), "name": FRAGMENT_NAMES.get(name, name), "role": "system", "fragment": name}
        if scope == "dynamic":
            entry["scope"] = "dynamic"
        return entry

    def add_static(text: str) -> None:
        """静态部分合并为一条 system（merge_adjacent_roles 缺省 true）：引擎把条目原文以一个换行连接。
        所以文字条目 = 两侧 include 之间的原文去掉与相邻条目之间的那一个换行，其余空白原样保留。"""
        cuts = list(LEGACY_INCLUDE_RE.finditer(text))
        literals = [text[(cuts[i - 1].end() if i else 0):(cuts[i].start() if i < len(cuts) else len(text))]
                    for i in range(len(cuts) + 1)]
        for i, literal in enumerate(literals):
            has_prev, has_next = i > 0, i < len(cuts)
            body = literal
            if (has_prev and has_next and body == "\n") or (not has_prev and not body):
                body = ""
            else:
                if has_prev:
                    if body and not body.startswith("\n"):
                        raise ValueError("include 之后不是换行，无法按「以换行连接」逐字还原，需手工迁移")
                    body = body[1:]
                if has_next:
                    if not body.endswith("\n"):
                        raise ValueError("include 之前不是换行，无法按「以换行连接」逐字还原，需手工迁移")
                    body = body[:-1]
            body = decode(body)
            if body.strip():
                entries.append({"id": new_id("main"), "name": "主提示词", "role": "system", "content": body})
            elif body:
                raise ValueError("include 之间只有空白，无法按「以换行连接」逐字还原，需手工迁移")
            if has_next:
                entries.append(fragment_entry(cuts[i].group(1).strip(), "static"))

    def add_dynamic(text: str) -> None:
        pos = 0
        for m in LEGACY_INCLUDE_RE.finditer(text):
            add_dynamic_text(text[pos:m.start()])
            entries.append(fragment_entry(m.group(1).strip(), "dynamic"))
            pos = m.end()
        add_dynamic_text(text[pos:])

    def add_dynamic_text(text: str) -> None:
        body = decode(text).strip()
        if body:
            entries.append({"id": new_id("dynamic"), "name": "动态提示（每轮）", "role": "system", "scope": "dynamic", "content": body})

    add_static(static)
    if at >= 0:
        add_dynamic(dynamic)
    entries.append({"slot": "history"})
    return entries, includes


def strip_prompt_key(text: str) -> str:
    """删掉顶层 prompt: 键及其缩进块，其余文本（含注释）原样保留。"""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        if re.match(r"^prompt\s*:", lines[i]):
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in (" ", "\t")):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "".join(out)


# ---------------------------------------------------------------- 片段

def plan_fragments(plan: Plan, root: Path) -> None:
    nodes_dir = root / "config" / "nodes"
    frag_dir = root / "config" / "prompts" / "fragments"
    sources = sorted(p for p in nodes_dir.glob("_*.md")) if nodes_dir.is_dir() else []
    for src in sources:
        if src.name.endswith(".example.md"):
            name = src.name[1:-len(".example.md")]
            target = frag_dir / f"{name}.example.md"
        else:
            name = src.name[1:-len(".md")]
            has_template = (nodes_dir / f"_{name}.example.md").is_file() or (frag_dir / f"{name}.example.md").is_file()
            target = frag_dir / (f"{name}.md" if has_template else f"{name}.example.md")
        body = src.read_text(encoding="utf-8")
        if target.is_file():
            if target.read_text(encoding="utf-8") != body:
                plan.errors.append(f"片段 {_rel(src)} → {_rel(target)}：目标已存在且内容不同，不覆盖")
                continue
            plan.notes.append(f"片段 {_rel(target)} 已存在且与 {_rel(src)} 相同，只删除原文件")
        else:
            plan.writes[target] = body
            plan.notes.append(f"片段 {_rel(src)} → {_rel(target)}（原文逐字复制）")
        plan.removes.append(src)
    # 迁移后每个片段名实际读到的文本（私有优先、模板兜底）
    names: set[str] = set()
    for path in [*plan.writes, *(frag_dir.rglob("*.md") if frag_dir.is_dir() else [])]:
        if path.parent == frag_dir or frag_dir in path.parents:
            rel = path.relative_to(frag_dir).as_posix()
            names.add(rel[:-len(".example.md")] if rel.endswith(".example.md") else rel[:-3])
    for name in sorted(names):
        private, template = frag_dir / f"{name}.md", frag_dir / f"{name}.example.md"
        for cand in (private, template):
            if cand in plan.writes:
                plan.fragments[name] = plan.writes[cand]
                break
            if cand.is_file() and cand not in plan.removes:
                plan.fragments[name] = cand.read_text(encoding="utf-8")
                break


# ---------------------------------------------------------------- 节点

def node_files(root: Path) -> list[tuple[Path, str, Path]]:
    """(节点文件, 节点 id, 预设输出路径)。"""
    out: list[tuple[Path, str, Path]] = []
    nodes_dir = root / "config" / "nodes"
    prompts_dir = root / "config" / "prompts"
    if nodes_dir.is_dir():
        for f in sorted(nodes_dir.glob("*.yaml")):
            if f.name.endswith(".local.yaml"):
                nid = f.name[:-len(".local.yaml")]
                out.append((f, nid, prompts_dir / f"{nid}.yaml"))
            else:
                out.append((f, f.stem, prompts_dir / f"{f.stem}.example.yaml"))
    for base in (root / "engine", root / "plugins"):
        for f in sorted(base.rglob("nodes/*.yaml")) if base.is_dir() else []:
            if "node_modules" in f.parts or f.parent.parent == root / "config":
                continue
            out.append((f, f.stem, f.parent.parent / "prompts" / f"{f.stem}.yaml"))
    return out


def plan_node(plan: Plan, root: Path, path: Path, nid: str, target: Path) -> None:
    from engine.node import Node
    from engine.prompt import PROMPT_DYNAMIC_KEY, assemble_prompt
    from engine.prompt_presets import PresetError, parse_preset

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or str(data.get("type") or "ai").strip().lower() != "ai":
        return
    nid = str(data.get("id") or nid).strip()
    preset_id = str(data.get("preset") or nid).strip()
    has_prompt = "prompt" in data
    if not has_prompt:
        if local_or_template(root / "config" / "prompts" / f"{preset_id}.yaml") is not None or target.is_file():
            return
        prompt = ""
        plan.notes.append(f"{_rel(path)}：没有 prompt，生成只含旧默认提示词的预设")
    else:
        prompt = data.get("prompt")
        if isinstance(prompt, list):
            plan.errors.append(f"{_rel(path)}：prompt 是 block 列表，需手工迁移")
            return
        prompt = str(prompt or "")
    if "preset" in data and has_prompt:
        plan.errors.append(f"{_rel(path)}：同时有 prompt 与 preset，需手工处理")
        return
    try:
        entries, includes = build_entries(prompt)
    except ValueError as exc:
        plan.errors.append(f"{_rel(path)}：{exc}")
        return
    if any(_has_escape(prompt, piece) for piece in [prompt]):
        plan.escapes.append(f"{nid}（{_rel(path)}）：prompt 含转义序列，已按旧逻辑解码后写入预设，请核对")
    nodes_dir = root / "config" / "nodes"
    for inc in sorted(includes):
        found = local_or_template((nodes_dir / inc).resolve())
        if found is not None and _has_escape(found.read_text(encoding="utf-8"), None):
            plan.errors.append(f"{nid}：共享片段 {inc} 含转义序列，旧逻辑会解码而新片段原样使用，需手工处理")
    preset = {"id": preset_id, "name": str(data.get("name") or nid), "target": "node", "entries": entries}
    body = dump_preset(preset)
    if yaml.safe_load(body) != preset:
        plan.errors.append(f"{nid}：预设 YAML 往返不一致")
        return
    try:
        parsed = parse_preset(yaml.safe_load(body), preset_id=preset_id, source=_rel(target))
    except PresetError as exc:
        plan.errors.append(f"{nid}：生成的预设不合法：{exc}")
        return
    # 自检：旧拼装 vs 新拼装
    node = Node(id=nid, type="ai", name=str(data.get("name") or nid).strip())
    variables = {"node_id": node.id, "node_name": node.name, **FIXED_VARS}
    try:
        old_static, old_dynamic = legacy_texts(prompt, nodes_dir, variables)
        items = assemble_prompt(root, node, variables=variables, preset=parsed, fragments=plan.fragments)
    except (ValueError, OSError) as exc:
        plan.errors.append(f"{nid}：自检渲染失败：{exc}")
        return
    new_static = [str(m["content"]) for m in items if "content" in m and not m.get(PROMPT_DYNAMIC_KEY)]
    new_dynamic = [str(m["content"]) for m in items if m.get(PROMPT_DYNAMIC_KEY)]
    if new_static != ([old_static] if old_static else []):
        plan.errors.append(f"{nid}：自检失败，静态提示词与迁移前不是逐字一致的一条 system")
        return
    if not same_modulo_cuts(old_dynamic, new_dynamic):
        plan.errors.append(f"{nid}：自检失败，动态提示与迁移前拼接文本不一致")
        return
    plan.checked.append(f"{nid}：静态 1 条，与迁移前逐字一致" + (f"；动态 {len(new_dynamic)} 条" if new_dynamic else "")
                        + f"（{len(old_static) + len(old_dynamic)} 字）")
    if target.is_file():
        if target.read_text(encoding="utf-8") != body:
            plan.errors.append(f"{_rel(target)} 已存在且内容不同，不覆盖")
            return
    else:
        plan.writes[target] = body
    if has_prompt:
        stripped = strip_prompt_key(text)
        expect = {k: v for k, v in data.items() if k != "prompt"}
        if yaml.safe_load(stripped) != expect:
            plan.errors.append(f"{_rel(path)}：删除 prompt 后 YAML 其余内容不一致，需手工处理")
            return
        plan.writes[path] = stripped
    if target.parent.name == "prompts" and target.parent.parent != root / "config":
        plan.notes.append(f"{nid}：插件预设 {_rel(target)}，所属插件 PLUGIN_META 需声明 prompts: [{{file: prompts/{target.name}}}]")


def _has_escape(text: str, _unused: Any) -> bool:
    try:
        return _decode_escapes(text) != text
    except UnicodeDecodeError:
        return False


def build_plan(root: Path) -> Plan:
    plan = Plan()
    plan_fragments(plan, root)
    for path, nid, target in node_files(root):
        try:
            plan_node(plan, root, path, nid, target)
        except Exception as exc:  # 报告而不是中断：一次列出全部问题
            plan.errors.append(f"{_rel(path)}：{type(exc).__name__}: {exc}")
    return plan


def apply(plan: Plan) -> None:
    for path, body in plan.writes.items():
        atomic_write_text(path, body)
        if path.read_text(encoding="utf-8") != body:
            raise RuntimeError(f"写入校验失败：{path}")
    for path in plan.removes:
        remove_file(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="迁移节点 prompt 到 config/prompts 预设")
    parser.add_argument("--check", action="store_true", help="只报告，不写文件")
    parser.add_argument("--root", default=str(ROOT), help="仓库根目录（默认本脚本所在仓库）")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    plan = build_plan(root)
    for line in plan.checked:
        print(f"[自检] {line}")
    for line in plan.notes:
        print(f"[说明] {line}")
    for line in plan.escapes:
        print(f"[转义] {line}")
    for path in plan.writes:
        print(f"[写入] {_rel(path)}")
    for path in plan.removes:
        print(f"[删除] {_rel(path)}")
    for line in plan.errors:
        print(f"[错误] {line}")
    if plan.errors:
        print(f"失败：{len(plan.errors)} 个问题，未写任何文件。")
        return 1
    if not plan.writes and not plan.removes:
        print("无需迁移：已是预设格式。")
        return 0
    if args.check:
        print(f"检查通过：将写入 {len(plan.writes)} 个文件、删除 {len(plan.removes)} 个文件（--check 未写）。")
        return 0
    apply(plan)
    print(f"完成：写入 {len(plan.writes)} 个文件、删除 {len(plan.removes)} 个文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
