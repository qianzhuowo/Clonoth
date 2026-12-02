"""绘图插件包：绘图节点相关的引擎侧能力集中于此。

- finish_requires_tool：节点声明的 finish 前置工具硬校验（after_tool_call 记录成功，
  terminal_tool 拦截未满足的 finish；异步工具靠历史占位判定）。
- gating：未配置生图渠道的工具 / draw.image_gen 委派目标对模型不可见
  （引擎通用 tool_visibility 注册面）。
- agent.entry：draw.novelai_planner 的独立规划+生图 agent（before_prompt_build 高优先级接管，返回 finish）；
  规划提示词是 config/prompts 的预设（target draw.planner，词表见 planner/preset.py）。
- image_gen_inject：draw.image_gen 生图渠道可用性说明（before_prompt_build）。
- character_tool：save_draw_character 内置工具，聊天里由平台管理员把角色录入角色库（工具自身校验管理员身份）。
- taglint：NovelAI 提示词自动整理（确定性修正 + findings），开关 settings.yaml generation.taglint_enabled（默认关），只在 backends/novelai.compile_task 里调用。

渠道判定只在 channels.py，drawtools 私有/模板文件定位只在 paths.py。
"""
from __future__ import annotations

from typing import Any

PLUGIN_META = {
    "name": "draw",
    "version": "2.0.0",
    "description": "绘图：NovelAI 场景规划 agent（提示词预设 target draw.planner）、finish 前置工具校验、生图渠道门控；管理面板（API/参数/角色/图片/工具字段说明）。",
    "author": "Clonoth",
    "processes": ["engine", "supervisor"],
    "web": {
        "panels": [
            {"id": "manager", "slot": "settings", "order": 55, "title": "绘图", "entry": "/v1/plugins/draw/web/"},
        ],
    },
}


def register(ctx: Any) -> None:
    get = getattr(ctx.contributions, "get", lambda _name: None)
    routes = get("routes")
    if routes is not None:
        # supervisor 进程：只挂管理 API 与面板静态页，不注册引擎钩子。
        from pathlib import Path

        from fastapi import APIRouter

        from engine.faces.routes import static_router

        from .routes import build_api_router

        routes.register(build_api_router(), description="draw 绘图管理 API（需鉴权）")
        client = APIRouter()
        client.include_router(static_router(Path(__file__).parent / "web"), prefix="/web")
        routes.register(client, description="draw 面板静态资源（需鉴权）")
    # 两个进程都挂 prompt_sections（supervisor 用于提示词预览），section 渲染是只读的。
    sections = get("prompt_sections")
    if sections is not None:
        from .image_gen_inject import SECTION_NAME, render_image_tools

        sections.register_section(SECTION_NAME, render_image_tools, order=40, scope="static")
    # 两个进程都注册规划提示词的预设 target：engine 加载预设、supervisor 校验与预览都要它。
    prompts = get("prompts")
    if prompts is not None:
        from .planner.preset import register_target

        register_target(prompts)
    if get("tool_visibility") is None:
        return  # 以下是引擎进程专有的钩子、工具与门控
    from .agent.entry import DrawAgentEntry
    from .finish_requires_tool import FinishRequiresToolGate, FinishSuccessRecorder
    from .gating import FILTER_NAME, image_gen_visibility

    ctx.hooks.register("after_tool_call", FinishSuccessRecorder())
    ctx.hooks.register("terminal_tool", FinishRequiresToolGate())
    # tools face 就是引擎的 ToolRegistry（engine/inference/ai_step.py mount），agent 用它执行 search_web 等自定义工具。
    ctx.hooks.register("before_prompt_build", DrawAgentEntry(registry=ctx.contributions.get("tools")))

    # 录入角色的内置工具：节点白名单决定哪个节点看得到（qq.orchestrator），管理员身份由工具自己校验。
    tools = get("tools")
    if tools is not None:
        from .character_tool import DESCRIPTION, INPUT_SCHEMA, TOOL_NAME, save_draw_character

        tools.register_builtin_tool(TOOL_NAME, DESCRIPTION, INPUT_SCHEMA, save_draw_character)

    get("tool_visibility").register_filter(FILTER_NAME, image_gen_visibility)
