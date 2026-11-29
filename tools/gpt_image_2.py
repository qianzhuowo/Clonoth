from __future__ import annotations

"""
GPT Image 2 生图工具 (Clonoth external tool)

运行方式：通过 stdin 接收 JSON 参数，stdout 输出 JSON 结果

发图机制（完全对齐 NovelAI 插件）：
  - async_mode=False：同步执行，出图后只返回 attachments。
  - 图片发送统一交给 supervisor 的 dispatch_attachment 路由（子节点任务完成时
    自动把 attachments 发给用户，不占用 bot 最终回复）。
  - 【重要】工具本身**不再** POST intermediate_reply 推图，否则会与 dispatch_attachment
    双发（同一张图发两次）——这正是 NovelAI 插件当年修复过的坑。

API 渠道：data/config.yaml 的 image_gpt 渠道及其备用链（设置 → 模型 → GPT 生图，可开关）；
选路与失败转移见 plugins/draw/channels.py。
"""

SPEC = {
    'name': 'gpt_image_2',
    'description': '使用 gpt-image-2 模型生成图片。支持自定义分辨率（宽高需被16整除）、quality 参数。图片生成后会自动发送给用户。',
    'async_mode': False,
    'input_schema': {
        'type': 'object',
        'required': ['prompt'],
        'properties': {
            'prompt': {
                'type': 'string',
                'description': '图片描述文本（支持中英文）'
            },
            'size': {
                'type': 'string',
                'default': '1024x1024',
                'description': '分辨率，格式 WxH（宽高均需被16整除）。常用值：1024x1536（竖版）、1920x1088（横版）'
            },
            'quality': {
                'type': 'string',
                'default': 'low',
                'description': '生成质量：low, medium, high, auto（注意：部分网关对 high/auto 有约90秒超时，推荐用 low）'
            },
            'filename': {
                'type': 'string',
                'description': '输出文件名（不含路径），默认自动生成'
            },
            'image_paths': {
                'type': 'array',
                'items': {'type': 'string'},
                'description': '可选，本地图片路径列表，作为参考垫图传入模型'
            }
        }
    }
}

# 工具总超时（supervisor 读取）；选路、单次超时与失败转移见 plugins/draw/channels.py。
TIMEOUT_SEC = 300.0


if __name__ == "__main__":
    import json, sys
    # Fix Windows GBK stdin encoding - must read as UTF-8
    _input = json.loads(sys.stdin.buffer.read().decode('utf-8'))
    def output(result): print(json.dumps(result, ensure_ascii=False)); sys.exit(0)
    def fail(error, data=None):
        print(json.dumps({"ok": False, "error": str(error), "data": {"result": f"ERROR: {error}", **(data or {})}},
                         ensure_ascii=False)); sys.exit(1)

    args = _input
    import base64, json, urllib.request, os, time, hashlib, re
    from pathlib import Path
    _code_root = Path(__file__).resolve().parent.parent
    if str(_code_root) not in sys.path:
        sys.path.insert(0, str(_code_root))
    from plugins.draw.channels import failure, http_failure, run_image_route

    # [2026-07-19] 方案 X：工具不再自己推图，发图统一交给 supervisor 的
    # dispatch_attachment 路由（和 NovelAI 一致），避免与它双发同一张图。

    prompt = args.get('prompt', '')
    size = args.get('size', '1024x1024')
    quality = args.get('quality', 'auto')
    filename = args.get('filename', '')
    raw_image_paths = args.get('image_paths') or []
    if isinstance(raw_image_paths, str):
        raw_image_paths = [raw_image_paths]

    if not prompt:
        fail('prompt is required')

    # === 分辨率校验 ===
    try:
        w, h = size.split('x')
        w, h = int(w), int(h)
        if w % 16 != 0 or h % 16 != 0:
            fail(f'Width ({w}) and height ({h}) must both be divisible by 16')
    except ValueError:
        fail(f'Invalid size format: {size}. Use WxH, e.g. 1024x1536')

    # === 构建消息体（支持垫图） ===
    content_parts = []
    for img_path in raw_image_paths:
        img_path = str(img_path).strip()
        if not img_path:
            continue
        img_file = Path.cwd() / img_path
        if not img_file.exists():
            fail(f'Input image not found: {img_path}')
        mime = 'image/png'
        ext = img_file.suffix.lower()
        if ext in ['.jpg', '.jpeg']:
            mime = 'image/jpeg'
        elif ext == '.webp':
            mime = 'image/webp'
        elif ext == '.gif':
            mime = 'image/gif'
        b64 = base64.b64encode(img_file.read_bytes()).decode('utf-8')
        content_parts.append({'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{b64}'}})
    content_parts.append({'type': 'text', 'text': prompt})

    msg_content = content_parts if len(content_parts) > 1 else prompt

    def _request(ch, timeout):
        """One channel: the image bytes, or a failure for plugins.draw.channels."""
        secrets = (ch.api_key,)
        base_url = ch.base_url.rstrip("/")
        if not ch.api_key or not base_url:
            return failure(f"渠道「{ch.name}」没有{'API Key' if not ch.api_key else '地址'}", kind="auth")
        url = base_url if base_url.endswith("/chat/completions") else base_url + "/chat/completions"
        payload = {
            'model': ch.model or "gpt-image-2",
            'messages': [{'role': 'user', 'content': msg_content}],
            'size': size,
            'quality': quality
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), method='POST', headers={
            'Content-Type': 'application/json', 'Authorization': f'Bearer {ch.api_key}'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read()
        except Exception as e:
            return http_failure(e, secrets=secrets)
        try:
            res_data = json.loads(raw_body.decode('utf-8'))
            msg = res_data.get('choices', [{}])[0].get('message', {})
        except Exception:
            return failure(f'Response is not JSON: {raw_body[:300]!r}', status=200, secrets=secrets)
        # === 从响应中提取图片数据 ===
        images = msg.get('images', [])
        if images:
            raw = images[0]
            return base64.b64decode(raw.split(',')[-1] if ',' in raw else raw)
        m = re.search(r'data:image/[^;]+;base64,([A-Za-z0-9+/=]+)', str(msg.get('content', '') or ''))
        if m:
            return base64.b64decode(m.group(1))
        return failure('No image data in response: ' + json.dumps(res_data)[:500], status=200, secrets=secrets)

    _root = Path(os.environ.get("CLONOTH_WORKSPACE") or _code_root)
    route = run_image_route(_root, "gpt", _request, budget_sec=TIMEOUT_SEC - 15)
    if route.value is None:
        fail(route.error, route.data())
    img_data = route.value

    # === 保存图片 ===
    if not filename:
        ts = str(time.time()).encode()
        h = hashlib.md5(ts + prompt[:50].encode()).hexdigest()[:10]
        filename = f'gpt_image_{h}.png'

    out_dir = os.path.join('data', 'attachments', 'gpt_image')
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, filename).replace('\\', '/')
    with open(out_path, 'wb') as f:
        f.write(img_data)

    try:
        from PIL import Image
        img = Image.open(out_path)
        actual_size = f'{img.size[0]}x{img.size[1]}'
    except Exception:
        actual_size = size

    # 附件结构（与 gemini_image / 平台附件路由兼容）
    attachment = {
        "type": "image",
        "path": out_path,
        "mime_type": "image/png",
        "name": os.path.basename(out_path),
    }

    # === 只返回 attachments，发图交给 supervisor 的 dispatch_attachment 统一处理 ===
    output({
        'ok': True,
        'data': {
            'result': (
                'Image generated and will be sent to the user automatically. '
                'Do NOT resend it via reply/finish.' + route.note()
            ),
            'path': out_path,
            'attachments': [attachment],
            'size': actual_size,
            'quality': quality,
            'bytes': len(img_data),
            **route.data(),
        },
        'attachments': [attachment]
    })
