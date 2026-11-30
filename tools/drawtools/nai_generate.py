from __future__ import annotations

"""NovelAI image generation tool for Clonoth drawtools.

薄入口：读参数、找预设与密钥、输出工具结果；编译与请求执行都在 plugins/draw/backends/novelai.py
（compile_tool_args → compile_task → generate_image），与绘图 agent、面板快速测试走同一条路径。
配置按工作区（工具子进程的 cwd）定位 tools/drawtools/settings.yaml，私有文件缺失时用 example 模板。
"""

SPEC = {
    "name": "nai_generate",
    "description": "使用 NovelAI 生成 anime 图片。读取 tools/drawtools/settings.yaml 中的 API 和默认参数，支持 V4/V4.5 角色级 prompt，返回图片附件路径。",
    "async_mode": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "正面提示词 / base scene prompt"},
            "negative_prompt": {"type": "string", "description": "负面提示词 / base negative prompt"},
            "character_prompts": {
                "type": "array",
                "description": "NovelAI V4+ 角色提示词数组，每项含 prompt/uc/center{x,y}",
                "items": {"type": "object"},
            },
            "size_label": {"type": "string", "description": "横图 / 竖图 / 方图", "enum": ["横图", "竖图", "方图"]},
            "width": {"type": "integer", "description": "图片宽度；不填时由 size_label 决定"},
            "height": {"type": "integer", "description": "图片高度；不填时由 size_label 决定"},
            "preset": {"type": "string", "description": "预设 id/name/alias；覆盖 settings.yaml 的 selected_preset_id"},
            "preset_id": {"type": "string", "description": "同 preset"},
            "model": {"type": "string", "description": "NovelAI 模型，默认使用配置预设"},
            "sampler": {"type": "string"},
            "scheduler": {"type": "string"},
            "steps": {"type": "integer"},
            "scale": {"type": "number", "description": "CFG"},
            "qualityToggle": {"type": "boolean", "description": "质量增强"},
            "ucPreset": {"type": "integer", "description": "负面预设：0=Heavy,1=Light,2=Human Focus,3=None"},
            "autoSmea": {"type": "boolean", "description": "自动 SMEA"},
            "cfg_rescale": {"type": "number", "description": "CFG 重缩放 0~1"},
            "variety_boost": {"type": "boolean", "description": "多样性增强 (V4.5)"},
            "seed": {"type": "integer"},
            "filename": {"type": "string", "description": "输出文件名（不含路径），默认自动生成"},
            "params": {"type": "object", "description": "覆盖配置预设中的底层 NovelAI 参数"},
        },
        "required": ["prompt"],
    },
}

TIMEOUT_SEC = 180.0


if __name__ == "__main__":
    import asyncio
    import json
    import sys
    from pathlib import Path

    def output(result):
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0)

    def fail(error):
        print(json.dumps({"ok": False, "error": str(error), "data": {"result": f"ERROR: {error}"}}, ensure_ascii=False))
        sys.exit(1)

    _code_root = Path(__file__).resolve().parents[2]
    if str(_code_root) not in sys.path:
        sys.path.insert(0, str(_code_root))
    from cleanup import maybe_cleanup_novelai_attachments
    from plugins.draw.agent.config import find_preset, load_draw_settings, resolve_api_key, resolve_base_url, selected_preset
    from plugins.draw.backends import novelai
    from plugins.draw.taglint import active_rules

    args = json.loads(sys.stdin.read() or "{}")
    workspace_root = Path.cwd()
    settings = load_draw_settings(workspace_root)
    preset = find_preset(settings, str(args.get("preset") or args.get("preset_id") or "")) or selected_preset(settings)
    try:
        compiled = novelai.compile_tool_args(args, preset=preset, settings=settings, rules=active_rules(workspace_root, settings))
        image = asyncio.run(novelai.generate_image(
            compiled, api_key=resolve_api_key(settings, workspace_root), base_url=resolve_base_url(settings),
            workspace_root=workspace_root, settings=settings, filename=str(args.get("filename") or ""),
        ))
    except novelai.NovelAIError as error:
        fail(error.message)
    maybe_cleanup_novelai_attachments()
    parameters = compiled["payload"]["parameters"]
    rel_path = image["path"]
    output({
        "ok": True,
        "data": {
            "result": f"✅ NovelAI image generated: {rel_path}",
            "success": True,
            "path": rel_path,
            "attachments": [image["attachment"]],
            "seed": image["seed"],
            "width": image["width"],
            "height": image["height"],
            "size_label": compiled["size_label"],
            "steps": parameters.get("steps"),
            "sampler": parameters.get("sampler"),
            "scale": parameters.get("scale"),
            "model": image["model"],
            "preset_id": str(preset.get("id") or ""),
            "preset_name": str(preset.get("name") or ""),
            "prompt": image["prompt"],
            "negative_prompt": image["negative_prompt"],
            "taglint": image["taglint"],
        },
        "attachments": [image["attachment"]],
    })
