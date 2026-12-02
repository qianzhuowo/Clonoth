"""drawtools 文件定位：私有文件优先，模板兜底。

Why: tools/drawtools/ 下的用户配置（settings.yaml、character_tags.yaml、taglint.yaml）
是 gitignore 的私有文件，仓库只版本化 *.example.* 模板（规划提示词不在这里，是 config/prompts 的预设与片段）。
插件运行在 engine 进程里，不能 import tools/（工具是独立子进程协议，不是引擎可依赖的包），
所以这里只给出 drawtools 的目录位置；「私有优先/模板兜底」与模板命名统一用
clonoth_runtime.local_or_template / example_template_path（节点 include 用的同一规则）。
运行期只读，不创建用户文件。
"""
from __future__ import annotations

from pathlib import Path

from clonoth_runtime import local_or_template

# 与 tools/drawtools/common.py 的 DRAWTOOLS_DIR 对应（相对工作区根）。
DRAWTOOLS_REL = Path("tools") / "drawtools"


def drawtools_file(workspace_root: Path | str, rel_path: str) -> Path | None:
    """返回 drawtools 下 rel_path 的私有文件；不存在则返回 example 模板；都没有返回 None。"""
    return local_or_template(Path(workspace_root) / DRAWTOOLS_REL / rel_path)
