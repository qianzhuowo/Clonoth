"""面板图片管理的交互逻辑（plugins/draw/web/gallery.js）：单击勾选、双击 / 放大镜打开大图、全选、刷新后清理选中、
写入用户选定文件夹时不覆盖同名文件。面板是无构建的原生脚本，不在主前端的 vitest 里，这里用 node 直接跑。
需要本机有 node；没有时整个文件跳过。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 才能运行面板脚本")

GALLERY_JS = Path(__file__).resolve().parents[1] / "plugins" / "draw" / "web" / "gallery.js"

RUNNER = r"""
const fs = require('fs');
const vm = require('vm');
const window = {};
vm.runInNewContext(fs.readFileSync(process.argv[process.argv.length - 1], 'utf8'), { window });
const G = window.DrawGallery;
const view = s => ({ selected: [...s.selected].sort(), open: s.open });
const run = (names, events) => {
  let s = { selected: new Set(), open: null, names };
  const trace = [];
  for (const e of events) {
    if (e.type === 'reload') { names = e.names; s = { ...s, names }; } // 与 app.js 一致：先换列表再 reload
    s = { ...G.gridReducer(s, e), names }; trace.push(view(s));
  }
  return trace;
};
// 假的目录句柄：只实现 saveFilesToDirectory 用到的 getFileHandle / createWritable。
function fakeDir(existing) {
  const files = new Map(existing.map(n => [n, 'old']));
  return { name: 'pics', files, async getFileHandle(name, opts) {
    if (!files.has(name) && !(opts && opts.create)) { const e = new Error('nf'); e.name = 'NotFoundError'; throw e; }
    if (!files.has(name)) files.set(name, '');
    return { async createWritable() { let buf = ''; return { async write(b) { buf += b; }, async close() { files.set(name, buf); } }; } };
  } };
}
(async () => {
  const names = ['a.png', 'b.png', 'c.png'];
  const dir = fakeDir(['a.png', 'a_2.png']);
  const saved = await G.saveFilesToDirectory(dir, [{ name: 'a.png', blob: 'A' }, { name: 'b.png', blob: 'B' }, { name: 'noext', blob: 'N' }]);
  const out = {
    single: run(names, [{ type: 'click', name: 'a.png' }, { type: 'click', name: 'b.png' }, { type: 'click', name: 'a.png' }]),
    // 浏览器里的双击 = click, click, dblclick：勾选状态不变，打开大图
    double: run(names, [{ type: 'click', name: 'c.png' }, { type: 'click', name: 'b.png' }, { type: 'click', name: 'b.png' }, { type: 'dblclick', name: 'b.png' }]),
    zoom: run(names, [{ type: 'zoom', name: 'a.png' }, { type: 'close' }]),
    all: run(names, [{ type: 'click', name: 'a.png' }, { type: 'toggleAll' }, { type: 'toggleAll' }]),
    reload: run(names, [{ type: 'toggleAll' }, { type: 'zoom', name: 'b.png' }, { type: 'reload', names: ['a.png', 'c.png'] }]),
    saved, files: Object.fromEntries(dir.files),
    params: G.formatGenerationParams({ model: 'NAI', sampler: 'k_euler', steps: 28, cfg: 6, seed: 0, width: 832, height: 1216, noise: null, strength: '' }),
  };
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def result() -> dict:
    proc = subprocess.run([NODE, "-e", RUNNER, str(GALLERY_JS)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_single_click_toggles_selection(result):
    assert [s["selected"] for s in result["single"]] == [["a.png"], ["a.png", "b.png"], ["b.png"]]
    assert all(s["open"] is None for s in result["single"])


def test_double_click_opens_without_changing_selection(result):
    assert result["double"][-1] == {"selected": ["c.png"], "open": "b.png"}


def test_zoom_button_opens_and_close_keeps_selection(result):
    assert result["zoom"] == [{"selected": [], "open": "a.png"}, {"selected": [], "open": None}]


def test_toggle_all_selects_everything_then_clears(result):
    assert [s["selected"] for s in result["all"]] == [["a.png"], ["a.png", "b.png", "c.png"], []]


def test_reload_drops_vanished_images_and_closes_their_detail(result):
    assert result["reload"][-1] == {"selected": ["a.png", "c.png"], "open": None}


def test_saving_into_folder_never_overwrites(result):
    assert result["saved"] == ["a_3.png", "b.png", "noext"]
    assert result["files"] == {"a.png": "old", "a_2.png": "old", "a_3.png": "A", "b.png": "B", "noext": "N"}


def test_generation_params_are_labeled_in_order(result):
    assert result["params"] == [["模型", "NAI"], ["采样器", "k_euler"], ["步数", "28"], ["提示词引导强度（CFG）", "6"],
                                ["种子", "0"], ["尺寸", "832×1216"]]
