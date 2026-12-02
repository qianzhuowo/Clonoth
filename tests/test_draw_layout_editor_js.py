"""面板请求结构编辑器（plugins/draw/web/layout-editor.js）的条目操作与后端预设校验的一致性。

结构约束只在后端（plugins/draw/planner/preset.py 的 TARGET_SPEC + engine/prompt_presets.parse_preset）；
编辑器由同一份 spec 配置，只接收后端校验过的条目。这里检查：它的每个编辑操作的结果仍是 parse_preset
接受的 draw.planner 预设，阶段先后不会被打乱，阶段投影、链预览取段与后端拼装（主预览接口的段）一致。
需要本机有 node；没有时整个文件跳过。
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from engine.faces.prompts import PluginPromptsFace, declared_target
from engine.prompt_presets import parse_preset
from plugins.draw.agent.texts import preview_messages
from engine.prompt_segments import flatten
from plugins.draw.planner.preset import NODE_ID, STAGE_SLOTS, TARGET, TARGET_SPEC

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 才能运行面板脚本")

REPO = Path(__file__).resolve().parents[1]
EDITOR_JS = REPO / "plugins" / "draw" / "web" / "layout-editor.js"
TEMPLATE = yaml.safe_load((REPO / "config" / "prompts" / "draw.novelai_planner.example.yaml").read_text(encoding="utf-8"))

RUNNER = r"""
const fs = require('fs');
const vm = require('vm');
const window = {};
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), { window });
const E = window.DrawLayoutEditor;
const c = E.entries;
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
E.configure(input.spec);
const mk = (id, role, name) => ({ id, name, role, enabled: true, content: 'text of ' + id });
const S = slot => 'slot:' + slot;

const L0 = input.entries;
const L1 = c.addEntryAfter(L0, mk('a', 'system', 'A'), S('draw.stage.setup'));
const L2 = c.addEntryAfter(L1, mk('b', 'user', 'B'));
const L3 = c.addEntryAfter(L2, mk('c', 'assistant', 'C'), S('draw.stage.setup'));
const dup = c.duplicateEntries(L3, ['a', S('draw.stage.setup')], () => 0.5);
const rem = c.removeEntries(L3, ['a', S('draw.stage.guide')]);
const out = {
  ops: {
    L1, L2, L3,
    moveDown: c.moveEntries(L3, ['a'], 1),
    moveStageUp: c.moveEntries(L3, [S('draw.stage.materials')], -1),
    moveStagePastStage: c.moveEntries(L3, [S('draw.stage.guide')], -1),
    moveAtEdge: c.moveEntries(L3, ['b'], 1),
    moveGroup: c.moveEntries(L3, ['c', 'a'], 1),
    reorderSwapStages: c.reorderEntries(L3, L3.map(e => (e.slot ? S(e.slot) : e.id)).reverse()),
    reorderPartial: c.reorderEntries(L3, ['a', 'c']),
    disabled: c.setEntriesEnabled(L3, ['a', S('draw.stage.setup')], false),
    updated: c.updateEntry(L3, 'a', { role: 'user', name: 'A2', content: 'new', enabled: false }),
    removedOne: c.removeEntry(L3, 'c'),
    reset: c.defaultEntries(L3),
    dup: dup.entries, removed: rem.entries,
  },
  meta: {
    dupCopies: dup.copies, dupSkipped: dup.skipped, removedIds: rem.removedIds, removeSkipped: rem.skipped,
    created: c.createCustomEntry({ role: 'nope', name: '  n  ' }, ['msg-000001'], () => 0),
    inputUntouched: JSON.stringify(L0) === JSON.stringify(input.entries),
    defaultIsDefault: c.isDefaultEntries(L0), customIsDefault: c.isDefaultEntries(L1),
    projected: c.projectEntries(L3).map(s => ({ slot: s.slot, leading: s.leading.map(e => e.id), customs: s.customs.map(e => e.id) })),
  },
  stored: c.storedEntries([{ id: 'x', name: '  ', role: 'user', enabled: true, content: 'c' }, { id: 'y', name: ' Y ', role: 'user', enabled: false, content: '' }]),
  digest: E.digestPreview(input.preview),
};
const SO = E.sortable;
out.sortable = {
  insert: SO.computeInsertIndex(25, [{ top: 0, bottom: 10 }, { top: 10, bottom: 20 }, { top: 20, bottom: 30 }], 0),
  move: SO.moveIdToIndex(['x', 'y', 'z'], 'x', 2),
  groupMove: SO.moveGroupToIndex(['x', 'y', 'z', 'w'], ['x', 'z'], 2),
  moved: E.findMovedId(['x', 'y', 'z'], ['y', 'z', 'x']),
  previewText: E.previewText('\n\n  第一行  \n第二行'),
};
process.stdout.write(JSON.stringify(out));
"""


def _preview_rows(root: Path) -> dict:
    """与主预览接口同形的 messages / segments（只取编辑器用到的字段）。"""
    preset = parse_preset(copy.deepcopy(TEMPLATE), preset_id=NODE_ID)
    messages = preview_messages(root, node=None, preset=preset, fragments=None, sample_input="画一张图")
    segments = [s.to_dict() for s in flatten(messages)]
    return {"messages": [{"role": m["role"], "content": m["content"]} for m in messages], "segments": segments}


@pytest.fixture(scope="module", autouse=True)
def _draw_target():
    dispose = None if declared_target(TARGET) else PluginPromptsFace().register_target(TARGET, TARGET_SPEC)
    yield
    if dispose:
        dispose()


@pytest.fixture(scope="module")
def js(_draw_target, tmp_path_factory):
    runner = tmp_path_factory.mktemp("layout_editor_js") / "runner.js"
    runner.write_text(RUNNER, encoding="utf-8")
    payload = {"spec": TARGET_SPEC, "entries": TEMPLATE["entries"], "preview": _preview_rows(REPO)}
    proc = subprocess.run([NODE, str(runner), str(EDITOR_JS)], input=json.dumps(payload).encode("utf-8"),
                          capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(proc.stdout.decode("utf-8"))


def _units(entries):
    return [e.get("slot") or e["id"] for e in entries]


SETUP, MATERIALS, GUIDE, APPROVAL = STAGE_SLOTS


def test_every_operation_yields_a_preset_the_backend_accepts(js):
    for name, entries in js["ops"].items():
        parse_preset({**TEMPLATE, "entries": entries}, preset_id=NODE_ID)  # 不抛即合法
        assert [u for u in _units(entries) if u in STAGE_SLOTS] == list(STAGE_SLOTS), name


def test_add_places_new_message_under_anchor(js):
    ops = js["ops"]
    assert _units(ops["L1"]) == [SETUP, "a", MATERIALS, GUIDE, APPROVAL]
    assert _units(ops["L2"])[-1] == "b"  # 没有锚点：放到最后（提交确认之后）
    assert _units(ops["L3"]) == [SETUP, "c", "a", MATERIALS, GUIDE, APPROVAL, "b"]
    assert js["meta"]["inputUntouched"] is True
    assert js["meta"]["projected"] == [
        {"slot": SETUP, "leading": [], "customs": ["c", "a"]}, {"slot": MATERIALS, "leading": [], "customs": []},
        {"slot": GUIDE, "leading": [], "customs": []}, {"slot": APPROVAL, "leading": [], "customs": ["b"]}]


def test_move_keeps_stage_order(js):
    ops = js["ops"]
    moved = [SETUP, "c", MATERIALS, "a", GUIDE, APPROVAL, "b"]
    assert _units(ops["moveDown"]) == moved
    assert _units(ops["moveStageUp"]) == moved  # 阶段整体上移一格 = 越过紧邻的自定义消息
    assert ops["moveStagePastStage"] == ops["L3"]  # 阶段之间的先后固定
    assert ops["moveAtEdge"] == ops["L3"]
    assert _units(ops["moveGroup"]) == [SETUP, MATERIALS, "c", "a", GUIDE, APPROVAL, "b"]
    assert ops["reorderSwapStages"] == ops["L3"]  # 会打乱阶段先后的重排不生效
    assert _units(ops["reorderPartial"]) == ["a", "c", SETUP, MATERIALS, GUIDE, APPROVAL, "b"]


def test_edit_operations_never_touch_stage_slots(js):
    ops, meta = js["ops"], js["meta"]
    slots = [e for e in ops["L3"] if "slot" in e]
    for name in ("disabled", "updated", "dup", "removed"):
        assert [e for e in ops[name] if "slot" in e] == slots, name
    assert meta["dupSkipped"] == [f"slot:{SETUP}"] and [c["sourceId"] for c in meta["dupCopies"]] == ["a"]
    assert meta["removedIds"] == ["a"] and meta["removeSkipped"] == [f"slot:{GUIDE}"]
    updated = next(e for e in ops["updated"] if e.get("id") == "a")
    assert (updated["role"], updated["name"], updated["content"], updated["enabled"]) == ("user", "A2", "new", False)
    assert ops["reset"] == TEMPLATE["entries"]
    assert meta["defaultIsDefault"] is True and meta["customIsDefault"] is False
    assert meta["created"] == {"id": "msg-000000", "name": "n", "role": "user", "enabled": True, "content": ""}


def test_stored_form_drops_defaults(js):
    assert js["stored"] == [{"id": "x", "role": "user", "content": "c"},
                            {"id": "y", "name": "Y", "role": "user", "enabled": False, "content": ""}]


def test_preview_digest_matches_backend_segments(js):
    digest = js["digest"]
    for key in ("opening", "frame", "content", "guide", "rules", "limits"):
        assert digest["builtin"].get(key), key
    assert digest["fragments"]["opening"] == "novelai/top-system"
    assert digest["fragments"]["content"] == "novelai/content"
    assert digest["fragments"]["guide"] in ("novelai/tag-guide", "novelai/tag-guide-v5")
    assert digest["action"] and set(digest["calls"]) == {"materials", "guide", "approval"}
    assert digest["approvalResult"] and digest["approvalRendered"].startswith("{")


def test_sortable_helpers(js):
    s = js["sortable"]
    assert s["insert"] == 2 and s["move"] == ["y", "z", "x"] and s["groupMove"] == ["y", "w", "x", "z"]
    assert s["moved"] == "x" and s["previewText"] == "第一行"
