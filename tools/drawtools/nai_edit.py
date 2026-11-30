from __future__ import annotations

"""NovelAI image edit tool for Clonoth drawtools.

薄入口：读参数、找预设与密钥、输出工具结果；改图逻辑在 plugins/draw/backends/novelai.py 的 edit_image
（提示词经 compile_task，请求 / 重试 / 落盘与出图共用一条路径，结果在 data/attachments/novelai/，由 nai_cleanup 清理）。
"""

SPEC = {
    "name": "nai_edit",
    "description": (
        "用 NovelAI 修改一张已有图片（img2img）。mode=full 整图重绘；mode=region 只重绘 bbox 区域"
        "（裁剪外扩后重绘，羽化贴回，区域外像素不变）。image_path 必须是对话里附件图片的路径（data/attachments/ 下）。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "image_path": {"type": "string", "description": "要修改的图片路径，取自 [Attached images: …] 或绘图结果，必须在 data/attachments/ 下"},
            "prompt": {"type": "string", "description": "修改后画面的完整 tag（不是修改指令）"},
            "mode": {"type": "string", "enum": ["full", "region"], "description": "full 整图；region 只改 bbox 区域。默认：给了 bbox 用 region，否则 full"},
            "bbox": {
                "type": "object",
                "description": "region 模式的区域，按图片宽高归一化到 0-1，左上角为原点",
                "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"}},
                "required": ["x", "y", "w", "h"],
            },
            "strength": {"type": "number", "description": "重绘强度 0.01-0.99，越大改动越多；默认 full 0.5 / region 0.6"},
            "noise": {"type": "number", "description": "额外噪声 0-0.99，默认 0"},
            "negative_prompt": {"type": "string", "description": "附加负面提示词（接在预设负面之后）"},
            "preset": {"type": "string", "description": "预设 id/name/alias；默认用当前选中的预设"},
            "seed": {"type": "integer"},
        },
        "required": ["image_path", "prompt"],
    },
}

TIMEOUT_SEC = 300.0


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
    preset = find_preset(settings, str(args.get("preset") or "")) or selected_preset(settings)
    try:
        image = asyncio.run(novelai.edit_image(
            args.get("image_path"), args.get("prompt"), mode=args.get("mode"), bbox=args.get("bbox"),
            strength=args.get("strength"), noise=args.get("noise"), negative_prompt=args.get("negative_prompt") or "",
            preset=preset, settings=settings, workspace_root=workspace_root,
            api_key=resolve_api_key(settings, workspace_root), base_url=resolve_base_url(settings),
            rules=active_rules(workspace_root, settings), seed=args.get("seed"),
        ))
    except novelai.NovelAIError as error:
        fail(error.message)
    maybe_cleanup_novelai_attachments()
    rel_path = image["path"]
    output({
        "ok": True,
        "data": {
            "result": f"✅ NovelAI image edited ({image['mode']}): {rel_path}",
            "success": True,
            "path": rel_path,
            "attachments": [image["attachment"]],
            "source": image["source"],
            "mode": image["mode"],
            "box": image["box"],
            "seed": image["seed"],
            "width": image["width"],
            "height": image["height"],
            "strength": image["strength"],
            "noise": image["noise"],
            "model": image["model"],
            "preset_id": str(preset.get("id") or ""),
            "prompt": image["prompt"],
            "negative_prompt": image["negative_prompt"],
            "taglint": image["taglint"],
        },
        "attachments": [image["attachment"]],
    })
