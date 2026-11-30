"""改图的区域几何与贴回（只用 Pillow）。

- ``region_boxes``：归一化 bbox → 像素框 box 与外扩 padding 后的裁剪框 crop（都夹在图内）；
- ``request_size``：裁剪区域按比例缩放到 NovelAI 可用的尺寸（边长 64 的倍数、面积不超过 1024×1024）；
- ``blend_region``：把重绘结果按羽化蒙版贴回原图。蒙版只在 box 内非零，过渡带宽
  ``feather_width(box)`` = max(6, 10%·min(w, h))，全部落在 box 内侧，所以 box 外的像素一个不变。
内存：原图一份 + 裁剪大小的几份副本，1024×1536 RGBA 约 6MB。
"""
from __future__ import annotations

import math
from typing import Any, Mapping

MAX_REQUEST_PIXELS = 1024 * 1024
DIM_STEP = 64
MIN_REGION_PX = 16
DEFAULT_PADDING = 0.15

Box = tuple[int, int, int, int]


def _unit(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"bbox.{name} 应为 0-1 之间的数字") from None
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise ValueError(f"bbox.{name} 应为 0-1 之间的数字")
    return number


def region_boxes(size: tuple[int, int], bbox: Mapping[str, Any], padding: float = DEFAULT_PADDING) -> tuple[Box, Box]:
    """返回 (box, crop)。bbox = {x, y, w, h}，按图片宽高归一化，左上角为原点。"""
    width, height = size
    x, y, w, h = (_unit(bbox.get(k), k) for k in ("x", "y", "w", "h"))
    left, top = int(x * width), int(y * height)
    right, bottom = min(width, math.ceil((x + w) * width)), min(height, math.ceil((y + h) * height))
    if right - left < MIN_REGION_PX or bottom - top < MIN_REGION_PX:
        raise ValueError(f"改图区域太小（至少 {MIN_REGION_PX}×{MIN_REGION_PX} 像素）")
    pad = int(round(max(right - left, bottom - top) * max(0.0, padding)))
    crop = (max(0, left - pad), max(0, top - pad), min(width, right + pad), min(height, bottom + pad))
    return (left, top, right, bottom), crop


def request_size(width: int, height: int) -> tuple[int, int]:
    """保持比例缩放到面积约 1024×1024，两边取 64 的倍数（至少 64）。"""
    scale = math.sqrt(MAX_REQUEST_PIXELS / max(1, width * height))
    out_w = max(DIM_STEP, int(width * scale) // DIM_STEP * DIM_STEP)
    out_h = max(DIM_STEP, int(height * scale) // DIM_STEP * DIM_STEP)
    return out_w, out_h


def feather_width(box: Box) -> int:
    return max(6, int(0.10 * min(box[2] - box[0], box[3] - box[1])))


def region_mask(crop: Box, box: Box) -> Any:
    """crop 大小的 L 蒙版：box 内由边缘向里在 feather 宽度内从 0 过渡到 255，box 外恒为 0。"""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    size = (crop[2] - crop[0], crop[3] - crop[1])
    local = (box[0] - crop[0], box[1] - crop[1], box[2] - crop[0], box[3] - crop[1])
    feather = feather_width(box)
    half = feather // 2
    soft = Image.new("L", size, 0)
    inner = (local[0] + half, local[1] + half, local[2] - half - 1, local[3] - half - 1)
    if inner[2] >= inner[0] and inner[3] >= inner[1]:
        ImageDraw.Draw(soft).rectangle(inner, fill=255)
    soft = soft.filter(ImageFilter.GaussianBlur(max(1.0, feather / 4)))
    hard = Image.new("L", size, 0)
    ImageDraw.Draw(hard).rectangle((local[0], local[1], local[2] - 1, local[3] - 1), fill=255)
    return ImageChops.multiply(soft, hard)


def blend_region(base: Any, generated: Any, crop: Box, box: Box) -> None:
    """generated（已缩放到 crop 大小）按 region_mask 混进 base 的 crop 位置，原地修改 base。"""
    from PIL import Image

    original = base.crop(crop)
    patch = generated.convert(base.mode)
    if patch.size != original.size:
        patch = patch.resize(original.size, Image.LANCZOS)
    base.paste(Image.composite(patch, original, region_mask(crop, box)), crop[:2])
