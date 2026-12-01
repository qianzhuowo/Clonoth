"""绘图图片文件：落盘命名与原子占位（backends/novelai.reserve_output_path）、图片详情（image_meta / admin.image_info）。"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from plugins.draw import admin
from plugins.draw.backends import novelai as nai
from plugins.draw.image_meta import read_image_info

NOW = 1764494100.0  # 固定时间戳；文件名按本地时间格式化
STAMP = time.strftime("%Y%m%d%H%M%S", time.localtime(NOW))


def test_default_name_is_prefix_and_local_timestamp(tmp_path: Path):
    path = nai.reserve_output_path(tmp_path / "out", now=NOW)
    assert path.name == f"nai_{STAMP}.png" and path.is_file() and path.stat().st_size == 0
    assert nai.reserve_output_path(tmp_path / "out", prefix="nai_edit", now=NOW).name == f"nai_edit_{STAMP}.png"


def test_collisions_append_counter_and_never_reuse(tmp_path: Path):
    names = [nai.reserve_output_path(tmp_path, now=NOW).name for _ in range(4)]
    assert names == [f"nai_{STAMP}.png", f"nai_{STAMP}_2.png", f"nai_{STAMP}_3.png", f"nai_{STAMP}_4.png"]


def test_requested_name_is_sanitized_and_does_not_overwrite(tmp_path: Path):
    (tmp_path / "my_pic.png").write_bytes(b"keep")
    assert nai.reserve_output_path(tmp_path, "../../my_pic.png").name == "my_pic_2.png"
    assert (tmp_path / "my_pic.png").read_bytes() == b"keep"
    assert nai.reserve_output_path(tmp_path, "a b?").name == "a_b.png"
    assert nai.reserve_output_path(tmp_path, ".png", now=NOW).name == f"nai_{STAMP}.png"


def test_concurrent_reservations_get_distinct_names(tmp_path: Path):
    got: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait()
        name = nai.reserve_output_path(tmp_path, now=NOW).name
        with lock:
            got.append(name)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(got)) == 12
    assert all(re.fullmatch(rf"nai_{STAMP}(_\d+)?\.png", n) for n in got)


def _png(path: Path, text: dict[str, str] | None = None, size=(40, 60)) -> Path:
    info = PngInfo()
    for k, v in (text or {}).items():
        info.add_text(k, v)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 20, 30)).save(path, format="PNG", pnginfo=info)
    return path


NAI_COMMENT = {
    "prompt": "best quality, indoors", "uc": "lowres", "steps": 28, "scale": 6.0, "cfg_rescale": 0.0, "seed": 1234,
    "width": 832, "height": 1216, "sampler": "k_euler_ancestral", "noise_schedule": "karras", "n_samples": 1,
    "v4_prompt": {"caption": {"base_caption": "best quality, indoors",
                              "char_captions": [{"char_caption": "girl, blonde hair", "centers": [{"x": 0.3, "y": 0.5}]},
                                                {"char_caption": "boy", "centers": [{"x": 0.7, "y": 0.5}]}]}},
    "v4_negative_prompt": {"caption": {"base_caption": "lowres, bad hands",
                                       "char_captions": [{"char_caption": "glasses", "centers": [{"x": 0.3, "y": 0.5}]},
                                                         {"char_caption": "", "centers": [{"x": 0.7, "y": 0.5}]}]}},
}


def test_novelai_png_metadata_becomes_generation_info(tmp_path: Path):
    path = _png(tmp_path / "nai.png", {"Comment": json.dumps(NAI_COMMENT), "Source": "NovelAI Diffusion V4.5 4BDE2A90",
                                       "Software": "NovelAI", "Description": "best quality, indoors"})
    info = read_image_info(path)
    assert (info["width"], info["height"], info["format"]) == (40, 60, "PNG")
    g = info["generation"]
    assert g["positive"] == "best quality, indoors" and g["negative"] == "lowres, bad hands"
    assert g["characters"] == [
        {"positive": "girl, blonde hair", "negative": "glasses", "center": {"x": 0.3, "y": 0.5}},
        {"positive": "boy", "negative": "", "center": {"x": 0.7, "y": 0.5}},
    ]
    assert g["params"] == {"model": "NovelAI Diffusion V4.5 4BDE2A90", "sampler": "k_euler_ancestral", "scheduler": "karras",
                           "steps": 28, "cfg": 6.0, "cfg_rescale": 0.0, "seed": 1234, "width": 832, "height": 1216}
    assert info["text"] == {}  # NovelAI 自己的块已经拆进 generation，不重复列出


def test_v3_style_comment_without_v4_captions(tmp_path: Path):
    comment = {"prompt": "1girl", "uc": "lowres", "seed": 1, "steps": 20}
    g = read_image_info(_png(tmp_path / "v3.png", {"Comment": json.dumps(comment)}))["generation"]
    assert (g["positive"], g["negative"], g["characters"], g["params"]["model"]) == ("1girl", "lowres", [], "")


def test_images_without_generation_metadata(tmp_path: Path):
    plain = read_image_info(_png(tmp_path / "plain.png"))
    assert plain["generation"] is None and plain["text"] == {}
    other = read_image_info(_png(tmp_path / "gpt.png", {"parameters": "made elsewhere", "Comment": "not json"}))
    assert other["generation"] is None and other["text"] == {"parameters": "made elsewhere", "Comment": "not json"}
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not an image")
    assert read_image_info(broken)["generation"] is None and read_image_info(broken)["width"] is None


def test_admin_image_info_only_serves_the_output_folder(tmp_path: Path):
    folder = tmp_path / admin.ATTACHMENTS_REL
    _png(folder / "nai_x.png", {"Comment": json.dumps(NAI_COMMENT)})
    _png(tmp_path / "data" / "attachments" / "secret.png")
    assert admin.image_info(tmp_path, "nai_x.png")["generation"]["params"]["seed"] == 1234
    for bad in ("../secret.png", "missing.png", "..\\secret.png"):
        try:
            admin.image_info(tmp_path, bad)
        except admin.AdminError as error:
            assert error.status == 404
        else:
            raise AssertionError(bad)
