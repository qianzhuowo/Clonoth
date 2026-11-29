from __future__ import annotations

"""Gemini native image generation tool (Nano Banana).

Uses the Gemini generativeLanguage REST API with responseModalities=["TEXT","IMAGE"]
to generate images. The generated image is saved under data/attachments/ and returned
as an attachment path compatible with Clonoth's multimodal pipeline.

发图机制（参考 NovelAI 插件）：
  - async_mode=False：同步执行，出图后直接返回 attachments，引擎据此发图，
    finish_guard 也能正确记录“工具成功”。
  - 图片发送统一交给 supervisor 的 dispatch_attachment 路由（子节点任务完成时
    自动发送），工具本身不再 POST intermediate_reply，避免双发同一张图。

API 渠道：data/config.yaml 的 image 渠道及其备用链（设置 → 模型 → Gemini 生图，可开关）；
模型由渠道决定，选路与失败转移见 plugins/draw/channels.py。
"""

SPEC = {
    "name": "gemini_image",
    "async_mode": False,
    "description": (
        "Generate an image using Gemini (Nano Banana). "
        "Provide a text prompt describing the desired image. "
        "Optionally specify aspect_ratio (1:1, 3:4, 4:3, 9:16, 16:9). "
        "The generated image is sent to the user automatically."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Text description of the image to generate.",
            },
            "aspect_ratio": {
                "type": "string",
                "description": "Aspect ratio: 1:1, 3:4, 4:3, 9:16, 16:9. Default: 1:1",
                "enum": ["1:1", "3:4", "4:3", "9:16", "16:9"],
            },
            "image_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of paths to input images (relative to workspace root) to use as references.",
            },
        },
        "required": ["prompt"],
    },
}

# 工具总超时（supervisor 读取）；选路、单次超时与失败转移见 plugins/draw/channels.py。
TIMEOUT_SEC = 300

if __name__ == "__main__":
    import json
    import sys
    import os
    import base64
    import uuid
    from pathlib import Path
    from urllib import request as urllib_request

    _input = json.loads(sys.stdin.read())

    def output(result):
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0)

    def fail(error, data=None):
        # [AutoC 2026-05-31] Why: image generation errors must be visible through
        # data.result as well as error. How: emit the unified failure wrapper before
        # exiting non-zero. Purpose: let the registry preserve detailed API errors.
        print(json.dumps({"ok": False, "error": str(error), "data": {"result": f"ERROR: {error}", **(data or {})}},
                         ensure_ascii=False))
        sys.exit(1)

    _code_root = Path(__file__).resolve().parent.parent
    if str(_code_root) not in sys.path:
        sys.path.insert(0, str(_code_root))
    from plugins.draw.channels import failure, http_failure, run_image_route

    # [2026-07-19] 方案 X：工具不再自己推图，发图统一交给 supervisor 的
    # dispatch_attachment 路由（和 NovelAI 一致），避免与它双发同一张图。

    args = _input

    # ---- 参数 ----
    prompt_text = str(args.get("prompt") or "").strip()
    if not prompt_text:
        fail("prompt is required")

    aspect_ratio = str(args.get("aspect_ratio") or "1:1").strip()
    if aspect_ratio not in {"1:1", "3:4", "4:3", "9:16", "16:9"}:
        aspect_ratio = "1:1"

    raw_image_paths = args.get("image_paths") or args.get("image_path") or []
    if isinstance(raw_image_paths, str):
        image_paths = [raw_image_paths]
    elif isinstance(raw_image_paths, list):
        image_paths = raw_image_paths
    else:
        image_paths = []

    parts = []
    for img_path in image_paths:
        img_path = str(img_path).strip()
        if not img_path:
            continue

        img_file = Path.cwd() / img_path
        if not img_file.exists():
            fail(f"Input image not found: {img_path}")

        mime_type = "image/png"
        ext = img_file.suffix.lower()
        if ext in [".jpg", ".jpeg"]:
            mime_type = "image/jpeg"
        elif ext == ".webp":
            mime_type = "image/webp"
        elif ext == ".gif":
            mime_type = "image/gif"

        try:
            b64_data = base64.b64encode(img_file.read_bytes()).decode("utf-8")
            parts.append({
                "inlineData": {
                    "mimeType": mime_type,
                    "data": b64_data
                }
            })
        except Exception as e:
            fail(f"Failed to read input image {img_path}: {e}")

    parts.append({"text": prompt_text})

    body = {
        "contents": [
            {
                "role": "user",
                "parts": parts
            }
        ],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {
                "aspectRatio": aspect_ratio,
            },
        },
    }

    req_data = json.dumps(body).encode("utf-8")

    def _request(ch, timeout):
        """One channel: the response parts that carry an image, or a failure for plugins.draw.channels."""
        secrets = (ch.api_key,)
        if not ch.api_key:
            return failure(f"渠道「{ch.name}」没有 API Key", kind="auth")
        base_url = ch.base_url.rstrip("/")
        for suffix in ("/v1beta", "/v1"):
            if base_url.endswith(suffix):
                base_url = base_url[: -len(suffix)]
                break
        base_url = base_url or "https://generativelanguage.googleapis.com"
        model = ch.model or "gemini-3-pro-image-preview"
        url = f"{base_url}/v1beta/models/{model}:generateContent?key={ch.api_key}"
        req = urllib_request.Request(url, data=req_data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib_request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read()
        except Exception as e:
            return http_failure(e, secrets=secrets)
        try:
            resp_data = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return failure(f"Response is not JSON: {raw_body[:300]!r}", status=200, secrets=secrets)
        candidates = resp_data.get("candidates") if isinstance(resp_data, dict) else None
        if not isinstance(candidates, list) or not candidates:
            return failure(f"No candidates in response: {json.dumps(resp_data)[:500]}", status=200, secrets=secrets)
        parts = (candidates[0].get("content") or {}).get("parts") or []
        if not isinstance(parts, list):
            parts = []
        if not any(isinstance(p, dict) and isinstance(p.get("inlineData"), dict) and p["inlineData"].get("data")
                   for p in parts):
            text = " ".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
            return failure(f"Gemini did not return any image. Text response: {text[:500]}", status=200, secrets=secrets)
        return parts

    _root = Path(os.environ.get("CLONOTH_WORKSPACE") or _code_root)
    route = run_image_route(_root, "gemini", _request, budget_sec=TIMEOUT_SEC - 15)
    if route.value is None:
        fail(route.error, route.data())
    parts = route.value

    text_parts = []
    image_saved = []

    # 确定保存目录
    # 工具运行时 cwd 是 workspace_root
    workspace_root = Path.cwd()
    attachments_dir = workspace_root / "data" / "attachments" / "gemini_image"
    attachments_dir.mkdir(parents=True, exist_ok=True)

    for part in parts:
        if not isinstance(part, dict):
            continue

        # 文本部分
        if "text" in part and isinstance(part["text"], str):
            text_parts.append(part["text"])

        # 图片部分
        inline_data = part.get("inlineData")
        if isinstance(inline_data, dict):
            b64_data = inline_data.get("data", "")
            mime_type = str(inline_data.get("mimeType") or "image/png")

            if not b64_data:
                continue

            # 确定扩展名
            ext = ".png"
            if "jpeg" in mime_type or "jpg" in mime_type:
                ext = ".jpg"
            elif "webp" in mime_type:
                ext = ".webp"
            elif "gif" in mime_type:
                ext = ".gif"

            filename = f"{uuid.uuid4().hex}{ext}"
            file_path = attachments_dir / filename

            try:
                img_bytes = base64.b64decode(b64_data)
                file_path.write_bytes(img_bytes)
            except Exception as e:
                fail(f"Failed to decode/save image: {e}")

            rel_path = file_path.relative_to(workspace_root).as_posix()
            image_saved.append({
                "type": "image",
                "path": rel_path,
                "mime_type": mime_type,
                "name": filename,
            })

    if not image_saved:
        fail(f"Gemini did not return any image. Text response: {' '.join(text_parts)[:500]}")

    text = "\n".join(text_parts).strip()

    # === 只返回 attachments，发图交给 supervisor 的 dispatch_attachment 统一处理 ===
    # [AutoC 2026-05-31] Why: generated image tools now expose their primary text
    # and attachment metadata under data, but legacy attachment collection still
    # reads the top-level field. How: store text, attachments, and image metadata in
    # data and mirror attachments at the top level. Purpose: migrate schema without
    # breaking final image delivery.
    output({
        "ok": True,
        "data": {
            "result": (
                "Image generated and will be sent to the user automatically. "
                "Do NOT resend it via reply/finish." + route.note()
            ),
            "text": text,
            "attachments": image_saved,
            "image_path": image_saved[0]["path"] if image_saved else "",
            "image_count": len(image_saved),
            **route.data(),
        },
        "attachments": image_saved,
    })
