"""nai_edit：img2img 请求体、区域贴回（区域外像素不变）、输入路径校验、规划循环里的终结工具。"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import random
import re
from pathlib import Path

import pytest
from PIL import Image

from plugins.draw.agent.protocol import create_tool_protocol
from plugins.draw.agent.runtime import PlannerRequest, PlannerRuntime
from plugins.draw.backends import novelai as nai
from plugins.draw.backends import region
from providers.base import ProviderResponse, ToolCall

PRESET = {"positive_prefix": "", "negative_prefix": "lowres", "override_size": "auto",
          "params": {"model": "nai-diffusion-4-5-full"}}
SETTINGS = {"generation": {"retry_max_attempts": 0, "lock_retry_max_attempts": 0, "request_delay_sec": 0}}


def _png(size, color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _noise_image(path: Path, size=(256, 192)) -> Image.Image:
    rnd = random.Random(7)
    image = Image.frombytes("RGB", size, bytes(rnd.randrange(256) for _ in range(size[0] * size[1] * 3)))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG")
    return image


@pytest.fixture
def fake_curl(monkeypatch):
    """替换 curl：记录请求体，往 -o 路径写一张固定的纯红 PNG。"""
    sent: list[dict] = []

    def run(cmd, **_kw):
        payload = Path(next(a for a in cmd if str(a).startswith("@"))[1:])
        sent.append(json.loads(payload.read_text(encoding="utf-8")))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(_png((64, 64), (255, 0, 0)))
        return type("R", (), {"stdout": "200", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(nai, "_curl_command", lambda: ["curl"])
    monkeypatch.setattr(nai.subprocess, "run", run)
    return sent


def _edit(root: Path, **kw):
    args = {"mode": "region", "bbox": {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}, "preset": PRESET,
            "settings": SETTINGS, "workspace_root": root, "api_key": "k", "base_url": "https://nai.test", "seed": 3}
    args.update(kw)
    return asyncio.run(nai.edit_image("data/attachments/in.png", "red dress", **args))


def test_build_img2img_body_sets_action_image_and_strength():
    payload = nai.compile_task({"scene": "a"}, preset=PRESET, known_characters=None, seed=5)["payload"]
    body = nai.build_img2img_body(payload, image_png=b"png", width=640, height=512, strength=0.4, noise=0.1, seed=5)
    params = body["parameters"]
    assert body["action"] == "img2img" and base64.b64decode(params["image"]) == b"png"
    assert (params["width"], params["height"], params["strength"], params["noise"], params["extra_noise_seed"]) == (640, 512, 0.4, 0.1, 5)
    assert "image" not in payload["parameters"] and payload.get("action") != "img2img"  # 原请求不被改


def test_region_edit_keeps_pixels_outside_bbox_and_feathers_inside(tmp_path, fake_curl):
    original = _noise_image(tmp_path / "data" / "attachments" / "in.png")
    result = _edit(tmp_path)
    box = tuple(result["box"])
    assert box == (64, 48, 192, 144)
    assert result["path"].startswith("data/attachments/novelai/")
    sent = fake_curl[0]
    assert sent["action"] == "img2img"
    w, h = sent["parameters"]["width"], sent["parameters"]["height"]
    assert w % 64 == 0 and h % 64 == 0 and w * h <= region.MAX_REQUEST_PIXELS
    out = Image.open(tmp_path / result["path"]).convert("RGB")
    assert out.size == original.size
    feather = region.feather_width(box)
    a, b = original.load(), out.load()
    for y in range(out.height):
        for x in range(out.width):
            inside = box[0] <= x < box[2] and box[1] <= y < box[3]
            if not inside:
                assert a[x, y] == b[x, y], (x, y)
            elif box[0] + feather <= x < box[2] - feather and box[1] + feather <= y < box[3] - feather:
                assert all(abs(c - r) <= 6 for c, r in zip(b[x, y], (255, 0, 0))), (x, y)


def test_full_edit_returns_original_size(tmp_path, fake_curl):
    _noise_image(tmp_path / "data" / "attachments" / "in.png", size=(300, 200))
    result = _edit(tmp_path, mode="full", bbox=None)
    assert result["box"] == [0, 0, 300, 200] and fake_curl[0]["parameters"]["strength"] == 0.5
    assert Image.open(tmp_path / result["path"]).size == (300, 200)


@pytest.mark.parametrize("mode", ["full", "region"])
def test_edit_output_is_named_nai_edit_and_keeps_novelai_metadata(tmp_path, monkeypatch, mode):
    """改图要贴回 / 缩放后重存：NovelAI 写在 PNG 里的生成信息要跟着带过去（图片详情只读它）。"""
    from PIL.PngImagePlugin import PngInfo

    def run(cmd, **_kw):
        info = PngInfo()
        info.add_text("Comment", json.dumps({"prompt": "red dress", "seed": 3, "request_type": "Img2ImgRequest"}))
        info.add_text("Source", "NovelAI Diffusion V4.5")
        Image.new("RGB", (64, 64), (255, 0, 0)).save(cmd[cmd.index("-o") + 1], format="PNG", pnginfo=info)
        return type("R", (), {"stdout": "200", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(nai, "_curl_command", lambda: ["curl"])
    monkeypatch.setattr(nai.subprocess, "run", run)
    _noise_image(tmp_path / "data" / "attachments" / "in.png", size=(300, 200))
    result = _edit(tmp_path, mode=mode, bbox=None if mode == "full" else {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5})
    assert re.fullmatch(r"nai_edit_\d{14}\.png", Path(result["path"]).name)
    with Image.open(tmp_path / result["path"]) as out:
        assert out.size == (300, 200)
        assert out.text["Source"] == "NovelAI Diffusion V4.5" and json.loads(out.text["Comment"])["seed"] == 3


@pytest.mark.parametrize("rel", ["outside.png", "data/attachments/../outside.png", "data/attachments/big.png",
                                 "data/attachments/note.txt"])
def test_edit_source_outside_attachments_or_too_large_is_rejected(tmp_path, rel):
    (tmp_path / "data" / "attachments").mkdir(parents=True)
    (tmp_path / "outside.png").write_bytes(_png((8, 8), (0, 0, 0)))
    (tmp_path / "data" / "attachments" / "note.txt").write_text("x", encoding="utf-8")
    with open(tmp_path / "data" / "attachments" / "big.png", "wb") as f:
        f.truncate(nai.EDIT_MAX_INPUT_BYTES + 1)
    with pytest.raises(nai.NovelAIError) as info:
        nai.resolve_edit_source(tmp_path, rel)
    assert info.value.code == "EDIT_SOURCE_INVALID"


class _Provider:
    name, model = "fake", "m"

    def __init__(self, calls):
        self.calls = list(calls)

    async def chat(self, *, messages, tools=None):
        name, args = self.calls.pop(0)
        return ProviderResponse(ok=True, text="", tool_calls=[ToolCall(id="c0", name=name, arguments=args)], usage={})


def test_successful_nai_edit_ends_planning_without_scene_plan():
    async def execute(name, args):
        return {"ok": True, "attachments": [{"type": "image", "path": "data/attachments/novelai/x.png"}]}

    edit_tool = {"type": "function", "function": {"name": "nai_edit", "description": "", "parameters": {"type": "object"}}}
    request = PlannerRequest(messages=[{"role": "user", "content": "改图"}], tools=[edit_tool],
                             validate=lambda calls: {"tasks": []}, custom_tool_names=frozenset({"nai_edit"}),
                             final_tool_names=frozenset({"nai_edit"}))
    runtime = PlannerRuntime(provider=_Provider([("nai_edit", {"image_path": "a.png", "prompt": "p"})]),
                             protocol=create_tool_protocol("native"), rctx=object(), node_id="n", execute_tool=execute)
    result = asyncio.run(runtime.run(request))
    assert result.tasks == [] and result.final_tool_results[0]["attachments"][0]["path"].endswith("x.png")
