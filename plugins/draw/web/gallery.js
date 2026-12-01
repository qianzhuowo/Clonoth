/* 图片管理的交互逻辑（无 DOM 依赖，tests/test_draw_gallery_js.py 用 node 直接跑）。
 *
 *   gridReducer(state, event)  单击 = 勾选 / 取消勾选；双击或放大镜 = 打开大图。
 *       双击在浏览器里是 click、click、dblclick：两次 click 已把勾选状态切回原样，dblclick 只负责打开，
 *       所以不用定时器区分单双击，单击立即响应。
 *   saveFilesToDirectory(dir, files)  把 [{ name, blob }] 逐个写进 File System Access 的目录句柄；
 *       同名已存在时追加 _2、_3…，不覆盖用户文件夹里已有的文件。
 *   formatGenerationParams(params)  模型与采样信息 → [[标签, 值]]（展示与复制共用）。
 * 挂在 window.DrawGallery。
 */
(() => {
'use strict';

function gridReducer(state, event) {
  const selected = new Set(state.selected);
  const names = state.names || [];
  switch (event.type) {
    case 'click':
      if (selected.has(event.name)) selected.delete(event.name); else selected.add(event.name);
      return { selected, open: state.open };
    case 'dblclick':
    case 'zoom':
      return { selected, open: event.name };
    case 'close':
      return { selected, open: null };
    case 'toggleAll': {
      const all = names.length > 0 && names.every(n => selected.has(n));
      return { selected: all ? new Set() : new Set(names), open: state.open };
    }
    case 'reload': // 列表刷新后只保留仍然存在的选中项
      return { selected: new Set([...selected].filter(n => names.includes(n))), open: names.includes(state.open) ? state.open : null };
    default:
      return state;
  }
}

function splitName(name) {
  const dot = name.lastIndexOf('.');
  return dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, ''];
}

async function freeName(dir, name) {
  const [stem, ext] = splitName(name);
  for (let n = 1; ; n += 1) {
    const candidate = n === 1 ? name : `${stem}_${n}${ext}`;
    try { await dir.getFileHandle(candidate); } catch (e) {
      if (e && e.name === 'NotFoundError') return candidate;
      throw e;
    }
  }
}

async function saveFilesToDirectory(dir, files) {
  const saved = [];
  for (const file of files) {
    const name = await freeName(dir, file.name);
    const handle = await dir.getFileHandle(name, { create: true });
    const writable = await handle.createWritable();
    await writable.write(file.blob);
    await writable.close();
    saved.push(name);
  }
  return saved;
}

const PARAM_LABELS = [
  ['model', '模型'], ['sampler', '采样器'], ['scheduler', '调度器'], ['steps', '步数'], ['cfg', '提示词引导强度（CFG）'],
  ['cfg_rescale', 'CFG 重缩放'], ['seed', '种子'], ['size', '尺寸'], ['request_type', '请求类型'],
  ['strength', '改图强度'], ['noise', '噪声'],
];

function formatGenerationParams(params) {
  const p = { ...(params || {}) };
  if (p.width != null && p.height != null) p.size = `${p.width}×${p.height}`;
  return PARAM_LABELS.filter(([key]) => p[key] !== undefined && p[key] !== null && p[key] !== '').map(([key, label]) => [label, String(p[key])]);
}

const api = { gridReducer, saveFilesToDirectory, formatGenerationParams };
if (typeof window !== 'undefined') window.DrawGallery = api;
})();
