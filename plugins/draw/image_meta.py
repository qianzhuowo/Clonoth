"""图片详情：从图片文件本身读出生成信息（面板「图片管理 → 大图」右侧信息栏的唯一数据来源）。

NovelAI 出的 PNG 自带文本块：Comment 是这次请求参数的 JSON（prompt / uc / v4_prompt / v4_negative_prompt /
sampler / noise_schedule / steps / scale / cfg_rescale / seed / width / height …），Source 是模型名，
Software 为 "NovelAI"。改图（nai_edit）重存时由 backends/novelai.png_text_info 原样带上这些块。
不另存平行元数据：文件里没有这些块（旧图被别的程序重存过、非 NovelAI 图片）就只给出文件本身的信息，
generation 为 None，面板显示“无生成信息”；有其它文本块的原样放进 text，有什么显示什么。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

# 采样信息的展示顺序：(输出键, Comment 里的键)
_PARAM_KEYS = (
    ("sampler", "sampler"), ("scheduler", "noise_schedule"), ("steps", "steps"), ("cfg", "scale"),
    ("cfg_rescale", "cfg_rescale"), ("seed", "seed"), ("width", "width"), ("height", "height"),
    ("request_type", "request_type"), ("strength", "strength"), ("noise", "noise"),
)
_NAI_KEYS = {"Comment", "Source", "Software", "Description", "Title", "Generation time"}


def _caption(block: Any) -> tuple[str | None, list[Mapping[str, Any]]]:
    caption = block.get("caption") if isinstance(block, Mapping) else None
    if not isinstance(caption, Mapping):
        return None, []
    chars = caption.get("char_captions")
    base = caption.get("base_caption")
    return (str(base) if base is not None else None), [c for c in chars if isinstance(c, Mapping)] if isinstance(chars, list) else []


def novelai_generation(text: Mapping[str, str]) -> dict[str, Any] | None:
    """PNG 文本块 → NovelAI 生成信息；不是 NovelAI 的元数据返回 None。"""
    try:
        comment = json.loads(text.get("Comment") or "")
    except ValueError:
        comment = None
    if not isinstance(comment, Mapping):
        return None
    positive, pos_chars = _caption(comment.get("v4_prompt"))
    negative, neg_chars = _caption(comment.get("v4_negative_prompt"))
    if positive is None:
        positive = str(comment.get("prompt") or text.get("Description") or "")
    if negative is None:
        negative = str(comment.get("uc") or comment.get("negative_prompt") or "")
    characters = []
    for i, char in enumerate(pos_chars):
        neg = neg_chars[i] if i < len(neg_chars) else {}
        centers = char.get("centers") if isinstance(char.get("centers"), list) else []
        center = centers[0] if centers and isinstance(centers[0], Mapping) else None
        characters.append({
            "positive": str(char.get("char_caption") or ""), "negative": str(neg.get("char_caption") or ""),
            "center": {"x": center.get("x"), "y": center.get("y")} if center else None,
        })
    params: dict[str, Any] = {"model": text.get("Source") or comment.get("model") or ""}
    for key, source in _PARAM_KEYS:
        if comment.get(source) is not None:
            params[key] = comment[source]
    return {"source": "novelai", "positive": positive, "negative": negative, "characters": characters, "params": params}


def read_image_info(path: Path) -> dict[str, Any]:
    """{name, size_bytes, mtime, format, width, height, generation, text}。读不了的图片只给文件信息。"""
    from PIL import Image

    path = Path(path)
    st = path.stat()
    info: dict[str, Any] = {"name": path.name, "size_bytes": st.st_size, "mtime": st.st_mtime,
                            "format": "", "width": None, "height": None, "generation": None, "text": {}}
    try:
        with Image.open(path) as image:
            info.update(format=image.format or "", width=image.width, height=image.height)
            text = {str(k): str(v) for k, v in (getattr(image, "text", None) or {}).items()}
    except (OSError, Image.DecompressionBombError):
        return info
    info["generation"] = novelai_generation(text)
    skip = _NAI_KEYS if info["generation"] else set()
    info["text"] = {k: v for k, v in text.items() if k not in skip}
    return info
