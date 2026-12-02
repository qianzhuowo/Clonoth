/* 请求结构编辑器：绘图规划预设（target draw.planner）的可视化编辑器。
 *
 * 移植自 LittleWhiteBox（Apache-2.0，Copyright 2025 biex）modules/draw/shared/ 下的三个文件：
 *   scene-planner-layout.js  → 第一部分：条目操作（纯函数）
 *   sortable-list.js         → 第二部分：指针拖拽 + 键盘排序
 *   prompt-layout-editor.js  → 第三部分：编辑器界面
 *
 * 与原版的差异：
 *   - ES module 改为无依赖 IIFE，挂 window.DrawLayoutEditor；
 *   - 去掉“附带工具”（沙盒代码）、世界书块、网格排序、多列表 scope、宿主停用说明；
 *   - 编辑的是预设 config/prompts/<id>.yaml 的 entries：四个阶段槽位（draw.stage.* / draw.approval）+ 文本条目
 *     （自定义消息）。阶段、阶段里的块、角色取自 target 声明（plugins/draw/planner/preset.py 的 TARGET_SPEC，
 *     GET /v1/admin/config/prompts/targets），校验只在后端（engine/prompt_presets.parse_preset）；
 *   - 固定消息原文与内置块的组装文本取自主预览接口 POST /v1/admin/config/prompts/preview 的消息与来源段；
 *   - 内置块的就地编辑 = 编辑阶段槽位片段位引用的片段（私有文件），读写经 options.prompts。
 *
 * 用法：window.DrawLayoutEditor.configure(spec) 后 mount(container, { preview, say, confirm?, prompts?, onChange?, collapseId? })
 *   spec                        GET /prompts/targets 的 targets['draw.planner']
 *   preview({ entries, fragments }) → Promise<主预览接口的响应>（宿主补上节点、预设 id 与示例输入）
 *   say(text, kind)             面板的提示条；只用来报错
 *   prompts.get(name)           → { content, isDefault, canReset } | undefined（同步，已载入的片段）
 *   prompts.load(name)          → Promise（载入后 get 可用）
 *   prompts.save(name, content, { force })  → Promise；409 时抛出 status=409 的错误，force 为 true 时按最新版本覆盖
 *   prompts.reset(name)         → Promise（删私有片段，回到模板）
 * 返回 { setEntries, getEntries, isDirty, hasUnsavedText, getDraftTexts, refreshBuiltinTexts, refreshPreview, destroy }
 */
(() => {
'use strict';

/* ════════════════════════════ 一、预设条目 ════════════════════════════ */
// 结构约束（阶段槽位齐全且各一次、先后固定、不能停用；文本条目的字段）只在后端校验。编辑器只接收后端读出的
// 条目，自己的编辑操作只维护交互需要的一条：阶段槽位之间的先后不变（会改变它的移动 / 拖放不生效）。
// 文本条目（自定义消息）可放在最前、各阶段之后；排在 draw.approval 之后的就是“提交确认之后”的消息。

let SLOTS = Object.freeze([]); // [{ slot, label, stageId, blocks: [{ key, label, role, parts }] }]
let SLOT_INDEX = new Map();
let CUSTOM_BLOCK_ROLES = Object.freeze([]);

function configure(spec) {
  if (!spec || !Array.isArray(spec.slots) || !Array.isArray(spec.roles)) {
    throw new TypeError('缺少绘图规划的 target 声明（GET /prompts/targets 的 draw.planner）');
  }
  SLOTS = Object.freeze(spec.slots.map(slot => Object.freeze({
    slot: String(slot.slot),
    label: String(slot.label || slot.slot),
    stageId: String(slot.slot).split('.').pop(),
    blocks: Object.freeze((slot.blocks || []).map(block => Object.freeze({
      key: String(block.key), label: String(block.label), role: String(block.role), parts: Object.freeze([...(block.parts || [])]),
    }))),
  })));
  SLOT_INDEX = new Map(SLOTS.map((slot, index) => [slot.slot, index]));
  CUSTOM_BLOCK_ROLES = Object.freeze([...spec.roles]);
}

const PREBUILT_MESSAGE_LABELS = Object.freeze({ call: '预构建调用', result: '预构建返回' });
const CUSTOM_LABEL_FALLBACK = '自定义消息';
const SLOT_ID_PREFIX = 'slot:';
const CUSTOM_ID_PREFIX = 'msg-';
const CUSTOM_ID_DIGITS = 6;
const CUSTOM_ID_SPACE = 36 ** CUSTOM_ID_DIGITS;
const RANDOM_ATTEMPTS = 32; // random 连续撞库时的上限；超过后改走确定性扫描

const lastOf = list => list[list.length - 1];
const isRecord = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const isSlotEntry = entry => isRecord(entry) && typeof entry.slot === 'string';
const textOf = value => (typeof value === 'string' ? value : '');
const formatCustomId = n => CUSTOM_ID_PREFIX + n.toString(36).padStart(CUSTOM_ID_DIGITS, '0');
/** 排序与选择用的 id：阶段槽位是 slot:<槽位名>，文本条目是它的 id。 */
const unitId = entry => (isSlotEntry(entry) ? SLOT_ID_PREFIX + entry.slot : String(entry.id));
const slotOfUnit = id => (typeof id === 'string' && id.startsWith(SLOT_ID_PREFIX) ? SLOTS[SLOT_INDEX.get(id.slice(SLOT_ID_PREFIX.length))] : undefined);
const isSlotUnit = id => Boolean(slotOfUnit(id));

function toIdSet(existingIds) {
  if (existingIds instanceof Set) return new Set(existingIds);
  return new Set(Array.isArray(existingIds) ? existingIds : []);
}

// 在 used 里找一个未占用的 id：先用 random，撞满次数后顺序扫描（确定性，必然终止）。
function pickFreeId(used, random) {
  if (typeof random === 'function') {
    for (let i = 0; i < RANDOM_ATTEMPTS; i += 1) {
      const r = Number(random());
      const n = Number.isFinite(r) ? Math.min(CUSTOM_ID_SPACE - 1, Math.max(0, Math.floor(r * CUSTOM_ID_SPACE))) : 0;
      const id = formatCustomId(n);
      if (!used.has(id)) return id;
    }
  }
  for (let n = 1; ; n += 1) {
    const id = formatCustomId(n);
    if (!used.has(id)) return id;
  }
}

/** 阶段槽位是否齐全且按声明的先后排列（交互需要的唯一顺序检查；其余约束由后端校验）。 */
function slotOrderOk(entries) {
  const order = entries.filter(isSlotEntry).map(entry => SLOT_INDEX.get(entry.slot));
  return order.length === SLOTS.length && order.every((value, index) => value === index);
}

/** 复制一份条目列表（不改入参）。trimName=false 供编辑中使用：边打字边调用时不吃掉刚输入的空格。 */
function orderEntries(entries, { trimName = false } = {}) {
  return (Array.isArray(entries) ? entries : []).filter(isRecord).map((entry) => {
    if (isSlotEntry(entry)) return { ...entry };
    return trimName ? { ...entry, name: textOf(entry.name).trim() } : { ...entry };
  });
}

/** 写回预设的形式：名称为空不写（后端按 id 显示）；enabled 只在停用时写 false。 */
function storedEntry(entry) {
  if (isSlotEntry(entry)) return { ...entry };
  const out = { ...entry, name: textOf(entry.name).trim() };
  if (!out.name) delete out.name;
  if (out.enabled === false) out.enabled = false; else delete out.enabled;
  return out;
}

const storedEntries = entries => orderEntries(entries, { trimName: true }).map(storedEntry);
const entriesFingerprint = entries => JSON.stringify(storedEntries(entries));
/** 默认结构：只有阶段槽位（槽位里的片段引用照旧），没有自定义消息。 */
const defaultEntries = entries => orderEntries(entries).filter(isSlotEntry);
const isDefaultEntries = entries => orderEntries(entries).every(isSlotEntry);

function createCustomEntry({ role = 'user', name = '', content = '', enabled = true } = {}, existingIds = [], random = Math.random) {
  return {
    id: pickFreeId(toIdSet(existingIds), random),
    name: textOf(name).trim(),
    role: CUSTOM_BLOCK_ROLES.includes(role) ? role : 'user',
    enabled: enabled !== false,
    content: textOf(content),
  };
}

/** 编辑器和预览共用的阶段投影：每个阶段 = 它的槽位条目 + 紧随其后的自定义消息；第一阶段之前的在 leading。 */
function projectEntries(raw) {
  const entries = orderEntries(raw);
  return SLOTS.map((slot, index) => {
    const start = entries.findIndex(entry => isSlotEntry(entry) && entry.slot === slot.slot);
    const next = SLOTS[index + 1];
    const end = next ? entries.findIndex(entry => isSlotEntry(entry) && entry.slot === next.slot) : entries.length;
    return {
      ...slot,
      entry: entries[start],
      leading: index === 0 ? entries.slice(0, start) : [],
      customs: entries.slice(start + 1, end),
    };
  });
}

function describeEntry(entry) {
  if (isSlotEntry(entry)) {
    const slot = SLOTS[SLOT_INDEX.get(entry.slot)];
    return { id: unitId(entry), builtin: true, role: 'system', label: slot ? slot.label : entry.slot };
  }
  const id = isRecord(entry) && typeof entry.id === 'string' ? entry.id : '';
  const role = isRecord(entry) && CUSTOM_BLOCK_ROLES.includes(entry.role) ? entry.role : 'system';
  const name = isRecord(entry) ? textOf(entry.name).trim() : '';
  return { id, builtin: false, role, label: name || CUSTOM_LABEL_FALLBACK };
}

// ---- 纯操作：先复制再改副本；改动若打乱了阶段先后则不生效（原样返回副本），永远不改入参 ----

function editEntries(entries, edit) {
  const copy = orderEntries(entries);
  const next = edit(orderEntries(copy)) || copy;
  return slotOrderOk(next) ? orderEntries(next) : copy;
}

/** 插到 afterId（条目 id 或 slot:<槽位名>）那一项的正下方；afterId 不存在（或没给）时放到最后（提交确认之后）。 */
function addEntryAfter(entries, entry, afterId) {
  return editEntries(entries, (list) => {
    if (!isRecord(entry) || isSlotEntry(entry)) return list;
    const at = list.findIndex(item => unitId(item) === afterId);
    list.splice(at === -1 ? list.length : at + 1, 0, { ...entry });
    return list;
  });
}

const toIdList = ids => (Array.isArray(ids) ? ids.filter(id => typeof id === 'string') : []);

/** 复制自定义消息：每个副本紧跟在原消息后面；阶段和不存在的 id 放进 skipped。 */
function duplicateEntries(entries, ids, random = Math.random) {
  const wanted = new Set(toIdList(ids));
  const copies = [];
  const current = orderEntries(entries);
  const customIds = new Set(current.filter(entry => !isSlotEntry(entry)).map(entry => entry.id));
  const skipped = Array.from(wanted).filter(id => !customIds.has(id));
  const used = new Set(current.map(unitId));
  const next = editEntries(entries, list => list.flatMap((entry) => {
    if (isSlotEntry(entry) || !wanted.has(entry.id)) return [entry];
    const id = pickFreeId(used, random);
    used.add(id);
    copies.push({ sourceId: entry.id, id });
    return [entry, { ...entry, id }];
  }));
  return { entries: next, copies, skipped };
}

/** 批量删除自定义消息；阶段永远不删，放进 skipped。 */
function removeEntries(entries, ids) {
  const wanted = new Set(toIdList(ids));
  const current = orderEntries(entries);
  const removedIds = current.filter(entry => !isSlotEntry(entry) && wanted.has(entry.id)).map(entry => entry.id);
  const skipped = Array.from(wanted).filter(id => !removedIds.includes(id));
  const removed = new Set(removedIds);
  return { entries: editEntries(entries, list => list.filter(entry => isSlotEntry(entry) || !removed.has(entry.id))), removedIds, skipped };
}

function setEntriesEnabled(entries, ids, enabled) {
  const wanted = new Set(toIdList(ids));
  return editEntries(entries, list => list.map(entry => (
    !isSlotEntry(entry) && wanted.has(entry.id) ? { ...entry, enabled: enabled !== false } : entry
  )));
}

/**
 * 把自定义消息（或 slot:<槽位名>，即整个固定阶段）整体上移 / 下移一格。
 * 上移 / 下移是相对“组外的项”算的：组里不连续时会先并拢到同一处。已在边界、或会越过另一个阶段时原样返回。
 */
function moveEntries(entries, ids, direction) {
  return editEntries(entries, (list) => {
    const wanted = new Set(toIdList(ids));
    const group = list.filter(entry => wanted.has(unitId(entry)));
    const step = direction > 0 ? 1 : direction < 0 ? -1 : 0;
    if (!group.length || step === 0) return list;
    const rest = list.filter(entry => !wanted.has(unitId(entry)));
    const outsideBefore = index => list.slice(0, index).filter(entry => !wanted.has(unitId(entry))).length;
    const first = list.findIndex(entry => wanted.has(unitId(entry)));
    const last = list.length - 1 - list.slice().reverse().findIndex(entry => wanted.has(unitId(entry)));
    const at = step < 0 ? Math.max(0, outsideBefore(first) - 1) : Math.min(rest.length, outsideBefore(last) + 1);
    return [...rest.slice(0, at), ...group, ...rest.slice(at)];
  });
}

function removeEntry(entries, id) {
  return editEntries(entries, list => list.filter(entry => isSlotEntry(entry) || entry.id !== id));
}

function updateEntry(entries, id, patch) {
  return editEntries(entries, (list) => {
    if (!isRecord(patch)) return list;
    return list.map((entry) => {
      if (isSlotEntry(entry) || entry.id !== id) return entry;
      const next = { ...entry };
      if (CUSTOM_BLOCK_ROLES.includes(patch.role)) next.role = patch.role;
      if (typeof patch.name === 'string') next.name = patch.name;
      // 引用片段的条目内容在片段文件里，这里不改。
      if (typeof patch.content === 'string' && typeof entry.fragment !== 'string') next.content = patch.content;
      if (typeof patch.enabled === 'boolean') next.enabled = patch.enabled;
      return next;
    });
  });
}

function reorderEntries(entries, orderedIds) {
  return editEntries(entries, (list) => {
    if (!Array.isArray(orderedIds)) return list;
    const byId = new Map(list.map(entry => [unitId(entry), entry]));
    const placed = new Set();
    const head = [];
    for (const id of orderedIds) {
      if (!byId.has(id) || placed.has(id)) continue;
      placed.add(id);
      head.push(byId.get(id));
    }
    // 没被列出的项保持原有相对顺序排在后面：只重排，绝不增删。
    return head.concat(list.filter(entry => !placed.has(unitId(entry))));
  });
}

/* ════════════════════════════ 二、拖拽排序 ════════════════════════════ */
// 纵向列表的拖拽排序（指针事件：鼠标与触屏通用）+ 键盘排序。拖拽过程中不改 DOM，只给行打 dragging / 落点标记；
// 松手时才一次性回调，所以拖到一半被 Esc 取消不会留下痕迹。

const DRAG_THRESHOLD_PX = 3;

/** 指针 Y 对应的“被拖项最终落在第几位”（0 起）：指针越过几条其余行的中线就排在第几位。 */
function computeInsertIndex(pointerY, rects, fromIndex) {
  if (!Array.isArray(rects) || fromIndex < 0 || fromIndex >= rects.length || !Number.isFinite(pointerY)) return fromIndex;
  let passed = 0;
  rects.forEach((rect, index) => {
    if (index === fromIndex) return;
    if (pointerY >= (rect.top + rect.bottom) / 2) passed += 1;
  });
  return passed;
}

/** 落点指示线画在哪一行的哪一侧（索引是原列表里的位置）；只有一行或索引非法时为 null。 */
function dropMarkFor(count, fromIndex, toIndex) {
  if (count < 2 || fromIndex < 0 || fromIndex >= count || toIndex < 0 || toIndex >= count) return null;
  const others = [];
  for (let i = 0; i < count; i += 1) if (i !== fromIndex) others.push(i);
  if (toIndex >= others.length) return { index: lastOf(others), side: 'after' };
  return { index: others[toIndex], side: 'before' };
}

/** 把 id 挪到新的位置 toIndex（挪完之后它所在的下标）；id 不存在或位置没变时原样返回副本。 */
function moveIdToIndex(ids, id, toIndex) {
  const list = [...ids];
  const from = list.indexOf(id);
  if (from < 0) return list;
  const to = Math.max(0, Math.min(list.length - 1, Math.trunc(toIndex)));
  if (to === from) return list;
  list.splice(from, 1);
  list.splice(to, 0, id);
  return list;
}

/** 一组一起拖时，整组最终插在“组外的行”里第几位（0 起）。 */
function computeGroupInsertIndex(pointerY, rects, groupIndexes) {
  if (!Array.isArray(rects) || !Array.isArray(groupIndexes) || !Number.isFinite(pointerY)) return 0;
  const inGroup = new Set(groupIndexes);
  let passed = 0;
  rects.forEach((rect, index) => {
    if (inGroup.has(index)) return;
    if (pointerY >= (rect.top + rect.bottom) / 2) passed += 1;
  });
  return passed;
}

function dropMarkForGroup(count, groupIndexes, insertAt) {
  const inGroup = new Set(groupIndexes);
  const others = [];
  for (let i = 0; i < count; i += 1) if (!inGroup.has(i)) others.push(i);
  if (!others.length || insertAt < 0) return null;
  if (insertAt >= others.length) return { index: lastOf(others), side: 'after' };
  return { index: others[insertAt], side: 'before' };
}

/** 把一组 id 整体挪到“组外那些 id”的第 insertAt 位；组内保持原有先后顺序。 */
function moveGroupToIndex(ids, groupIds, insertAt) {
  const inGroup = new Set(groupIds);
  const group = ids.filter(id => inGroup.has(id));
  if (!group.length) return [...ids];
  const rest = ids.filter(id => !inGroup.has(id));
  const at = Math.max(0, Math.min(rest.length, Math.trunc(Number(insertAt)) || 0));
  return [...rest.slice(0, at), ...group, ...rest.slice(at)];
}

/** 可排序列表控制器。事件委托在 container 上，行被整体重绘后无需重新绑定。 */
function createSortableList({
  container, rowSelector, handleSelector, getId, onReorder, document: doc,
  moveStep = null, getGroupIds = null, moveGroupStep = null, autoScroll = null,
  draggingClass = 'dragging', beforeClass = 'drop-before', afterClass = 'drop-after', bodyClass = 'sortable-dragging',
} = {}) {
  if (!container || !doc) throw new TypeError('缺少 container / document');
  let drag = null; // { pointerId, id, startY, lastY, moved, handle, group }
  const removers = [];

  const rowsOf = () => Array.from(container.querySelectorAll(rowSelector));
  const idsOf = rows => rows.map(row => String(getId(row)));
  // 这一行是否带着一组一起动：getGroupIds 返回含自己的多项时才算。
  const groupOf = (id) => {
    const group = getGroupIds ? getGroupIds(id) : null;
    return Array.isArray(group) && group.length > 1 && group.map(String).includes(id) ? group.map(String) : null;
  };

  function clearMarks() {
    for (const row of rowsOf()) row.classList.remove(draggingClass, beforeClass, afterClass);
  }

  /** 按指针当前位置实时读一遍行矩形；被拖行已不在列表里时返回 null。 */
  function locate(pointerY) {
    const rows = rowsOf();
    const ids = idsOf(rows);
    const fromIndex = ids.indexOf(drag.id);
    if (fromIndex < 0) return null;
    const rects = rows.map(row => row.getBoundingClientRect());
    if (drag.group) {
      const groupIndexes = ids.map((id, index) => (drag.group.includes(id) ? index : -1)).filter(index => index >= 0);
      return { rows, ids, fromIndex, groupIndexes, insertAt: computeGroupInsertIndex(pointerY, rects, groupIndexes), toIndex: -1 };
    }
    return { rows, ids, fromIndex, toIndex: computeInsertIndex(pointerY, rects, fromIndex) };
  }

  function listen(target, type, handler, capture) {
    target.addEventListener(type, handler, capture);
    return () => target.removeEventListener(type, handler, capture);
  }

  function finish({ cancelled }) {
    if (!drag) return;
    const { moved, lastY } = drag;
    const found = cancelled || !moved ? null : locate(lastY);
    drag = null;
    removers.splice(0).forEach(off => off());
    if (doc.body) doc.body.classList.remove(bodyClass);
    clearMarks();
    if (!found) return;
    if (found.groupIndexes) {
      const group = found.groupIndexes.map(index => found.ids[index]);
      const next = moveGroupToIndex(found.ids, group, found.insertAt);
      if (next.every((id, index) => id === found.ids[index])) return;
      onReorder(next, { group });
      return;
    }
    if (found.toIndex === found.fromIndex) return;
    onReorder(moveIdToIndex(found.ids, found.ids[found.fromIndex], found.toIndex));
  }

  function onPointerMove(event) {
    if (!drag || event.pointerId !== drag.pointerId) return;
    drag.lastY = event.clientY;
    if (Math.abs(event.clientY - drag.startY) > DRAG_THRESHOLD_PX) drag.moved = true;
    if (!drag.moved) return;
    if (autoScroll) autoScroll(event);
    // 自动滚动之后再量：落点要按滚动后的实时位置算。
    const found = locate(drag.lastY);
    if (!found) { finish({ cancelled: true }); return; }
    for (const row of found.rows) row.classList.remove(beforeClass, afterClass);
    const mark = found.groupIndexes
      ? dropMarkForGroup(found.rows.length, found.groupIndexes, found.insertAt)
      : dropMarkFor(found.rows.length, found.fromIndex, found.toIndex);
    if (mark) found.rows[mark.index].classList.add(mark.side === 'before' ? beforeClass : afterClass);
  }

  function onPointerDown(event) {
    if (drag) return;
    if (event.button !== undefined && event.button !== 0) return;
    const handle = event.target && event.target.closest ? event.target.closest(handleSelector) : null;
    const row = handle ? handle.closest(rowSelector) : null;
    if (!handle || !row || !container.contains(row)) return;
    event.preventDefault();
    const id = String(getId(row));
    drag = { pointerId: event.pointerId, id, startY: event.clientY, lastY: event.clientY, moved: false, handle, group: groupOf(id) };
    try { if (handle.setPointerCapture) handle.setPointerCapture(event.pointerId); } catch (error) { /* 捕获失败不影响拖拽：事件监听挂在 document 上 */ }
    if (doc.body) doc.body.classList.add(bodyClass);
    for (const item of rowsOf()) {
      if (item === row || (drag.group && drag.group.includes(String(getId(item))))) item.classList.add(draggingClass);
    }
    removers.push(
      listen(doc, 'pointermove', onPointerMove),
      listen(doc, 'pointerup', (e) => {
        if (!drag || e.pointerId !== drag.pointerId) return;
        drag.lastY = Number.isFinite(e.clientY) ? e.clientY : drag.lastY;
        finish({ cancelled: false });
      }),
      listen(doc, 'pointercancel', (e) => { if (drag && e.pointerId === drag.pointerId) finish({ cancelled: true }); }),
      // Esc：在捕获阶段拦下，只取消这次拖拽，不再传给页面里其它的 Esc 处理。
      listen(doc, 'keydown', (e) => {
        if (e.key !== 'Escape') return;
        e.preventDefault();
        e.stopPropagation();
        finish({ cancelled: true });
      }, true),
    );
  }

  function onKeyDown(event) {
    if (drag || !moveStep || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return;
    const handle = event.target && event.target.closest ? event.target.closest(handleSelector) : null;
    const row = handle ? handle.closest(rowSelector) : null;
    if (!handle || !row || !container.contains(row)) return;
    event.preventDefault();
    const ids = idsOf(rowsOf());
    const id = String(getId(row));
    const group = moveGroupStep ? groupOf(id) : null;
    const direction = event.key === 'ArrowUp' ? -1 : 1;
    const next = group ? moveGroupStep(ids, group, direction) : moveStep(ids, id, direction);
    if (!Array.isArray(next) || next.length !== ids.length || next.every((item, index) => item === ids[index])) return; // 边界处不动
    onReorder(next, group ? { group } : undefined);
    // 调用方重绘后旧手柄已被换掉：把焦点还给同一行的手柄，便于连续按键。
    const moved = rowsOf().find(item => String(getId(item)) === id);
    const movedHandle = moved ? moved.querySelector(handleSelector) : null;
    if (movedHandle && movedHandle.focus) movedHandle.focus();
    if (moved && moved.scrollIntoView) moved.scrollIntoView({ block: 'nearest' });
  }

  const offs = [listen(container, 'pointerdown', onPointerDown), listen(container, 'keydown', onKeyDown)];
  return {
    isDragging: () => !!drag,
    cancel: () => finish({ cancelled: true }),
    destroy() { finish({ cancelled: true }); offs.splice(0).forEach(off => off()); },
  };
}

/* ════════════════════════════ 三、编辑器界面 ════════════════════════════ */
// 只用 createElement / textContent / 属性赋值，不拼 HTML 字符串，用户文本不会被当成标记解析。
// 重绘规则（输入法与焦点）：input / change 只改数据和原地更新文字，绝不重建 DOM；
// 只有结构变化（添加 / 删除 / 移动 / 恢复默认 / 展开收起）才重建列表，且重建前后会还原焦点与选区。
// 展开（手风琴，同一时间最多编辑一条）与选择（多选 / Ctrl / Shift 点击行头）只存在于本页面，不进预设。

const PREVIEW_LENGTH = 40;
const EMPTY_TITLE = '（空消息）';
const ROW_SELECTOR = '.lwb-ple-row';
const HANDLE_SELECTOR = '[data-ple-drag]';
const ROLE_BADGE = Object.freeze({ system: '系统', user: '用户', assistant: '模型', tool: '工具返回' });
const TOOL_ROLE_HINT = '工具返回：对上一条工具调用的回复（不是工具定义）';
// 点这些控件时即使按着 Ctrl / Shift 也不当作“选择行”。
const MODIFIER_IGNORE_SELECTOR = 'textarea, select, input[type="text"], [data-ple-field="toggle"], [data-ple-field="select"], [data-ple-field="edit"], [data-ple-field="delete"]';
const COLLAPSE_PREFIX = 'clonoth-draw-list-collapsed:';
const TOOLS_BLOCK = 'tools';
const TOOLS_SUMMARY = '原生工具协议时整段删除；文本协议时替换为工具说明';
const PREVIEW_DEBOUNCE_MS = 400;

/** 标题里的内容预览：取第一个非空行，压成单行并截断。 */
function previewText(content, limit = PREVIEW_LENGTH) {
  const firstLine = String(content == null ? '' : content).split(/\r?\n/).map(line => line.trim()).find(Boolean) || '';
  const chars = Array.from(firstLine);
  return chars.length > limit ? `${chars.slice(0, limit).join('')}…` : firstLine;
}

/** 排序后哪一项被移动了：新旧顺序里各自拿掉某一项后其余相同的那一项。 */
function findMovedId(oldIds, newIds) {
  const at = oldIds.findIndex((id, index) => id !== newIds[index]);
  if (at < 0) return null;
  const same = (a, b) => a.length === b.length && a.every((id, index) => id === b[index]);
  for (const candidate of [oldIds[at], newIds[at]]) {
    if (same(oldIds.filter(id => id !== candidate), newIds.filter(id => id !== candidate))) return candidate;
  }
  return null;
}

/** 段在消息原文里的那一截；tool 返回是 JSON 包装，段切出来的是 JSON 转义后的文本，还原成原文。 */
function segmentText(message, segment) {
  if (!message || !segment || !Array.isArray(segment.range)) return '';
  const slice = String(message.content || '').slice(segment.range[0], segment.range[1]);
  if (message.role !== 'tool' || segment.label === '工具返回包装') return slice;
  try { return JSON.parse(`"${slice}"`); } catch (error) { return slice; }
}

/** 工具返回 JSON 包装里那句话（行内灰字用）；不是 JSON 时原样。 */
function unwrapToolText(content) {
  try {
    const data = JSON.parse(String(content || ''));
    return isRecord(data) && typeof data.content === 'string' ? data.content : String(content || '');
  } catch (error) { return String(content || ''); }
}

/** 从主预览接口的回包里取出内置块的组装文本、固定消息原文，以及 TAG 指南当前用的是哪个片段。 */
function digestPreview(data) {
  const out = { builtin: {}, fragments: {}, action: '', calls: {}, approvalResult: '', approvalRendered: '' };
  const messages = data && Array.isArray(data.messages) ? data.messages : [];
  const labels = new Map(SLOTS.flatMap(slot => slot.blocks.map(block => [block.label, block.key])));
  for (const segment of data && Array.isArray(data.segments) ? data.segments : []) {
    const message = messages[segment.message_index];
    if (!message || segment.owner !== 'draw') continue;
    const ref = isRecord(segment.ref) ? segment.ref : {};
    const key = labels.get(segment.label);
    if (key) {
      out.builtin[key] = segmentText(message, segment);
      if (typeof ref.fragment === 'string') out.fragments[key] = ref.fragment;
      continue;
    }
    const section = typeof ref.section === 'string' ? ref.section : '';
    if (!section.startsWith('draw.stage.') || segment.label === '工具返回包装') continue;
    const stageId = section.slice('draw.stage.'.length);
    const content = String(message.content || '');
    if (message.role === 'user') out.action = content;
    else if (message.role === 'assistant') out.calls[stageId] = content;
    else if (message.role === 'tool' && stageId === 'approval') {
      out.approvalRendered = content;
      out.approvalResult = unwrapToolText(content);
    }
  }
  return out;
}

function el(doc, tag, { className, text, attrs } = {}, children = []) {
  const node = doc.createElement(tag);
  if (className) node.setAttribute('class', className);
  if (text !== undefined) node.textContent = String(text);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    node.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children) if (child) node.appendChild(child);
  return node;
}

function clearNode(node) { while (node.firstChild) node.removeChild(node.firstChild); }
function setHidden(node, hidden) { if (hidden) node.setAttribute('hidden', ''); else node.removeAttribute('hidden'); }
function setDisabled(node, disabled) { node.disabled = Boolean(disabled); if (disabled) node.setAttribute('disabled', ''); else node.removeAttribute('disabled'); }

// 笔形图标（与 LWB character-action-icons.js 的 edit 同形）。
function penIcon(doc) {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = doc.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  for (const d of ['M12 20h9', 'M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z']) {
    const path = doc.createElementNS(NS, 'path');
    path.setAttribute('d', d);
    svg.appendChild(path);
  }
  return svg;
}

function mount(container, options) {
  if (!container) throw new TypeError('缺少 container');
  const opts = options || {};
  const doc = container.ownerDocument;
  const view = doc.defaultView;
  const requestPreview = typeof opts.preview === 'function' ? opts.preview : null;
  const toast = typeof opts.say === 'function' ? opts.say : () => {};
  const ask = typeof opts.confirm === 'function' ? opts.confirm : text => view.confirm(text);
  const prompts = opts.prompts && typeof opts.prompts.get === 'function' ? opts.prompts : null;
  const onChange = typeof opts.onChange === 'function' ? opts.onChange : () => {};
  const random = typeof opts.random === 'function' ? opts.random : Math.random;
  const collapseId = String(opts.collapseId || 'prompt-layout');
  const create = (tag, spec, children) => el(doc, tag, spec, children);

  let ownEntries = [];
  let ownSaved = ownEntries; // setEntries 最近一次设置的值：判断“未保存”徽标的基准
  const readEntries = () => ownEntries;

  const expanded = new Set(); // 正在编辑的行 id（最多一个）：文本条目 id 或内置块 key
  const previewOpen = new Set(); // 已展开预览的行 id
  const previewSources = new Map(); // 行 id → 取预览原文的函数
  const fixedSummaries = new Map(); // 固定消息行 id → 取行内灰字的函数
  const selected = new Set(); // 选中的自定义消息 id
  let selectMode = false;
  let anchorId = null; // Shift 选范围的起点
  let lastSelectedId = null; // 最近一次选中的消息：没有展开项时，新消息插在它下方
  let undoState = null; // { entries } 删除 / 批量复制前的整份条目
  let pendingFocus = null; // 重建后要聚焦的 { id, field }
  let sortable = null;
  let destroyed = false;
  const listeners = [];

  let previewData = digestPreview(null);
  let previewLoaded = false;
  let previewSeq = 0;
  let previewTimer = 0;

  function readCollapsed() {
    try { return view.localStorage.getItem(COLLAPSE_PREFIX + collapseId) === '1'; } catch (error) { return false; }
  }
  function writeCollapsed(value) {
    try {
      if (value) view.localStorage.setItem(COLLAPSE_PREFIX + collapseId, '1');
      else view.localStorage.removeItem(COLLAPSE_PREFIX + collapseId);
    } catch (error) { /* 存储不可用时只在本次页面内生效 */ }
  }
  let collapsed = readCollapsed();

  // ── 外壳：只建一次，列表在里面重建，状态行（aria-live）因此不会被换掉 ──
  const root = create('div', { className: 'lwb-ple', attrs: { 'data-ple': '' } });
  const collapseButton = create('button', { className: 'lwb-ple-collapse', attrs: { type: 'button', 'data-ple-collapse': '', title: '折叠 / 展开' } }, [
    create('span', { className: 'lwb-ple-collapse-icon', text: '▾', attrs: { 'aria-hidden': 'true' } }),
  ]);
  const collapsedCount = create('span', { className: 'lwb-ple-collapsed-count', attrs: { hidden: true, 'data-ple-collapsed-count': '' } });
  const titleNode = create('span', { className: 'lwb-ple-title', text: '请求结构' });
  const dirtyBadge = create('span', { className: 'lwb-ple-dirty', text: '未保存', attrs: { hidden: true, 'data-ple-dirty': '' } });
  const addButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-primary', text: '添加消息', attrs: { type: 'button', 'data-ple-add': '', title: '在当前展开的消息下方添加一条自定义消息（没有展开项时，加在最近选中的消息下方，再没有就加在末尾）' } });
  const selectModeButton = create('button', { className: 'lwb-ple-btn', text: '多选', attrs: { type: 'button', 'data-ple-select-mode': '', 'aria-pressed': 'false', title: '显示选择框；也可以按住 Ctrl / Shift 点击消息行选择（Shift 选范围）' } });
  const resetButton = create('button', { className: 'lwb-ple-btn', text: '恢复默认结构', attrs: { type: 'button', 'data-ple-reset': '', title: '移除全部自定义消息，只留固定阶段（只改草稿，保存后才生效）' } });
  const hint = create('p', { className: 'lwb-ple-hint', text: '主流程固定，自定义消息可放在最前、各环节之间或最后，也可以拖动调整。结构改动点“保存结构”后生效；内置块的文本在各自的行里单独保存。' });
  const selectionCount = create('span', { className: 'lwb-ple-selection-count', attrs: { 'data-ple-selection-count': '' } });
  const copyButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: '复制', attrs: { type: 'button', 'data-ple-bulk': 'copy', title: '复制选中的自定义消息，副本放在原消息下方' } });
  const bulkDeleteButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small lwb-ple-btn-danger', text: '删除', attrs: { type: 'button', 'data-ple-bulk': 'delete', title: '删除选中的自定义消息' } });
  const bulkEnableButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: '停用', attrs: { type: 'button', 'data-ple-bulk': 'enable' } });
  const clearSelectionButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: '取消选择', attrs: { type: 'button', 'data-ple-bulk': 'clear' } });
  const selectionNote = create('span', { className: 'lwb-ple-selection-note', attrs: { 'data-ple-selection-note': '' } });
  const selectionBar = create('div', { className: 'lwb-ple-selection-bar', attrs: { hidden: true, 'data-ple-selection-bar': '' } }, [
    selectionCount, copyButton, bulkDeleteButton, bulkEnableButton, clearSelectionButton, selectionNote,
  ]);
  const list = create('div', { className: 'lwb-ple-list', attrs: { role: 'list', 'aria-label': '请求结构' } });
  const undoText = create('span', { className: 'lwb-ple-undo-text', attrs: { 'data-ple-undo-text': '' } });
  const undoButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: '撤销', attrs: { type: 'button', 'data-ple-undo': '' } });
  const undoClose = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: '×', attrs: { type: 'button', 'data-ple-undo-close': '', 'aria-label': '关闭撤销提示' } });
  const undoBar = create('div', { className: 'lwb-ple-undo-bar', attrs: { hidden: true, role: 'status', 'data-ple-undo-bar': '' } }, [undoText, undoButton, undoClose]);
  const status = create('div', { className: 'lwb-ple-status', attrs: { role: 'status', 'aria-live': 'polite', 'data-ple-status': '' } });
  // 折叠时保留内置表单节点的隐藏容器：收起、排序都不销毁输入值与事件绑定。
  const parking = create('div', { attrs: { hidden: true, 'data-ple-parking': '' } });
  root.appendChild(create('div', { className: 'lwb-ple-head' }, [
    create('div', { className: 'lwb-ple-headline' }, [collapseButton, titleNode, dirtyBadge, collapsedCount]),
    create('div', { className: 'lwb-ple-actions' }, [addButton, selectModeButton, resetButton]),
  ]));
  for (const node of [hint, selectionBar, list, undoBar, status, parking]) root.appendChild(node);

  function announce(text) { status.textContent = text; }
  function listen(target, type, handler) {
    target.addEventListener(type, handler);
    listeners.push(() => target.removeEventListener(type, handler));
  }
  const errorText = error => String((error && error.message) || error || '未知错误');

  // ── 内置块：阶段里的块；有片段位（parts）的可就地编辑它引用的片段 ──

  const BLOCKS = SLOTS.flatMap(slot => slot.blocks.map(block => ({ ...block, slot: slot.slot })));
  const BLOCK_BY_KEY = new Map(BLOCKS.map(block => [block.key, block]));

  /** 内置块现在读写哪个片段：所在阶段槽位的片段位；有两个片段位（V4.5 / V5 TAG 指南）时用预览里实际用到的那个。 */
  function fragmentNameOf(key) {
    const block = BLOCK_BY_KEY.get(key);
    if (!block || !block.parts.length) return null;
    const slotEntry = readEntries().find(entry => isSlotEntry(entry) && entry.slot === block.slot);
    const parts = slotEntry && isRecord(slotEntry.fragments) ? slotEntry.fragments : {};
    const used = previewData.fragments[key];
    if (used && block.parts.some(part => parts[part] === used)) return used;
    const part = block.parts.find(item => typeof parts[item] === 'string');
    return part ? parts[part] : null;
  }

  const builtinEditors = {}; // 块 key → 表单节点
  const builtinState = {}; // 块 key → { textarea, stateNode, saveButton, resetButton, conflictNode, name, saved, isDefault, canReset, loaded, busy, conflict }

  function builtinLabel(key) { return BLOCK_BY_KEY.get(key).label; }
  function builtinDirty(key) {
    const state = builtinState[key];
    return Boolean(state && state.loaded && state.textarea.value !== state.saved);
  }

  function updateBuiltinState(key) {
    const state = builtinState[key];
    if (!state) return;
    const dirty = builtinDirty(key);
    state.stateNode.textContent = !state.name ? '预设里这一块已停用（片段位为 null）'
      : !state.loaded ? '' : dirty ? '有未保存的修改' : state.isDefault ? '当前为默认内容' : '已自定义';
    state.stateNode.setAttribute('data-dirty', String(dirty));
    setDisabled(state.textarea, !state.name);
    setDisabled(state.saveButton, state.busy || !dirty);
    setDisabled(state.resetButton, state.busy || !state.canReset || (state.isDefault && !dirty));
    setHidden(state.conflictNode, !state.conflict);
  }

  // 从宿主取已保存的文本。没有未保存的修改（或 force）时覆盖输入框；有的话只更新基准，不动用户正在写的内容。
  function syncBuiltin(key, { force = false } = {}) {
    const state = builtinState[key];
    if (!state) return;
    const name = fragmentNameOf(key);
    if (name !== state.name) { state.name = name; state.loaded = false; state.conflict = false; }
    if (!name) { state.textarea.value = ''; updateBuiltinState(key); return; }
    const saved = prompts.get(name);
    if (!saved) {
      prompts.load(name).then(() => { if (!destroyed && builtinState[key].name === name) { syncBuiltin(key); refreshSummaries(); } }, error => announce(`载入片段 ${name} 失败：${errorText(error)}`));
      updateBuiltinState(key);
      return;
    }
    const dirty = builtinDirty(key);
    state.saved = String(saved.content == null ? '' : saved.content);
    state.isDefault = saved.isDefault !== false;
    state.canReset = saved.canReset === true;
    if (!state.loaded || !dirty || force) state.textarea.value = state.saved;
    state.loaded = true;
    updateBuiltinState(key);
  }

  async function runBuiltinAction(key, action) {
    const state = builtinState[key];
    const label = builtinLabel(key);
    if (!state || state.busy || !state.name) return;
    if (action === 'reset' && !ask(`把“${label}”恢复为默认内容？将删除私有片段 ${state.name}.md，自定义内容和未保存的修改都会丢失。`)) return;
    state.busy = true;
    updateBuiltinState(key);
    try {
      if (action === 'reset') await prompts.reset(state.name);
      else await prompts.save(state.name, state.textarea.value, { force: action === 'overwrite' });
      state.conflict = false;
      syncBuiltin(key, { force: true });
      announce(action === 'reset' ? `“${label}”已恢复默认内容` : `已保存“${label}”`);
      refreshSummaries();
      schedulePreview(0);
    } catch (error) {
      if (error && error.status === 409) {
        state.conflict = true;
        announce(`片段 ${state.name} 已被其他地方修改`);
      } else {
        toast(errorText(error), 'err');
        announce(`${action === 'reset' ? '恢复默认' : '保存'}“${label}”失败：${errorText(error)}`);
      }
    } finally {
      state.busy = false;
      updateBuiltinState(key);
    }
  }

  async function reloadBuiltin(key) {
    const state = builtinState[key];
    if (!state || !state.name) return;
    try {
      await prompts.load(state.name);
      state.conflict = false;
      syncBuiltin(key, { force: true });
      refreshSummaries();
      schedulePreview(0);
      announce(`已重新载入“${builtinLabel(key)}”`);
    } catch (error) { toast(errorText(error), 'err'); }
  }

  function buildBuiltinEditor(key) {
    const label = builtinLabel(key);
    const block = BLOCK_BY_KEY.get(key);
    const textarea = create('textarea', { className: 'lwb-ple-textarea', attrs: { rows: '12', spellcheck: 'false', 'data-ple-field': 'builtin-text', 'aria-label': `${label} 的内容` } });
    const stateNode = create('span', { className: 'lwb-ple-builtin-state', attrs: { role: 'status' } });
    const saveButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-primary', text: '保存', attrs: { type: 'button' } });
    const resetBuiltinButton = create('button', { className: 'lwb-ple-btn', text: '恢复默认', attrs: { type: 'button' } });
    const reloadButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: '重新加载', attrs: { type: 'button' } });
    const overwriteButton = create('button', { className: 'lwb-ple-btn lwb-ple-btn-small lwb-ple-btn-danger', text: '覆盖', attrs: { type: 'button' } });
    const conflictNode = create('div', { className: 'lwb-ple-conflict', attrs: { hidden: true, role: 'alert' } }, [
      create('span', { text: '这段内容已被其他地方修改。重新加载会丢弃这里的修改；覆盖会用这里的内容替换磁盘上的新版本。' }),
      reloadButton, overwriteButton,
    ]);
    builtinState[key] = { textarea, stateNode, saveButton, resetButton: resetBuiltinButton, conflictNode, name: null, saved: '', isDefault: true, canReset: false, loaded: false, busy: false, conflict: false };
    listen(textarea, 'input', () => { updateBuiltinState(key); refreshSummaries(); schedulePreview(); });
    listen(saveButton, 'click', () => runBuiltinAction(key, 'save'));
    listen(resetBuiltinButton, 'click', () => runBuiltinAction(key, 'reset'));
    listen(reloadButton, 'click', () => reloadBuiltin(key));
    listen(overwriteButton, 'click', () => runBuiltinAction(key, 'overwrite'));
    const placeholders = SLOTS.flatMap(slot => (slot.slot === block.slot ? [slot] : []));
    const contentHint = key === 'content'
      ? '必须包含 {{characterInfo}}、{{drawRequest}} 两个占位符。'
      : block.parts.length > 1 ? 'V4.5 与 V5 各有一份，这里编辑当前默认画风预设的模型实际使用的那份。' : '';
    return create('div', { className: 'lwb-ple-body lwb-ple-builtin-editor', attrs: { 'data-ple-builtin-editor': key, 'data-ple-slot': placeholders.length ? block.slot : undefined } }, [
      create('label', { className: 'lwb-ple-field' }, [create('span', { text: '内容' }), textarea]),
      contentHint ? create('p', { className: 'lwb-ple-hint', text: contentHint }) : null,
      conflictNode,
      create('div', { className: 'lwb-ple-body-actions' }, [stateNode, saveButton, resetBuiltinButton]),
    ]);
  }

  if (prompts) {
    for (const block of BLOCKS) {
      if (!block.parts.length) continue;
      builtinEditors[block.key] = buildBuiltinEditor(block.key);
      parking.appendChild(builtinEditors[block.key]);
    }
  }

  function parkBuiltinEditors() {
    for (const editor of Object.values(builtinEditors)) parking.appendChild(editor);
  }

  /** 内置块的一行信息：summary 是行里的灰字，preview 是组装后的全文（来自预览），action 决定按钮。 */
  function builtinInfo(key) {
    const editable = Boolean(builtinEditors[key]);
    const assembled = String(previewData.builtin[key] || '');
    if (key === TOOLS_BLOCK) return { summary: TOOLS_SUMMARY, preview: '', action: null };
    const state = builtinState[key];
    if (editable && !state.name) return { summary: '（已停用）', preview: '', action: 'edit' };
    const source = editable && state.loaded ? state.textarea.value : assembled;
    return { summary: previewText(source) || (previewLoaded || (editable && state.loaded) ? '（空）' : '（加载中…）'), preview: assembled, action: editable ? 'edit' : null };
  }

  // ── 只读预览：按钮开合一块原文，不改结构 ──

  function previewControls(id, label, getText) {
    const open = previewOpen.has(id);
    previewSources.set(id, getText);
    // 预览复用可编辑消息的文本框外观（自动换行、等宽字体、可滚动、可选中复制），只是设为只读。
    const body = create('textarea', {
      className: 'lwb-ple-textarea lwb-ple-preview',
      attrs: { readonly: true, rows: '3', spellcheck: 'false', 'aria-label': `${label} 的内容（只读）`, 'data-ple-preview-body': '', hidden: !open },
    });
    body.value = open ? getText() : '';
    const button = create('button', {
      className: 'lwb-ple-btn lwb-ple-btn-small', text: open ? '收起' : '预览',
      attrs: { type: 'button', 'data-ple-preview': id, 'aria-expanded': String(open), 'aria-label': `预览：${label}` },
    });
    return { button, body };
  }

  // 预览框按内容撑高，最多 360px，更长的内容在框里滚动。测不到高度时（隐藏中）保持默认行数。
  function fitPreview(body) {
    if (!body.scrollHeight) return;
    body.style.height = 'auto';
    body.style.height = `${Math.min(body.scrollHeight + 2, 360)}px`;
  }

  function previewBodyOf(button) {
    const host = button.closest('.lwb-ple-row, .lwb-ple-fixed');
    return host ? host.querySelector('[data-ple-preview-body]') : null;
  }

  function togglePreview(button) {
    const id = button.getAttribute('data-ple-preview');
    const body = previewBodyOf(button);
    if (!body) return;
    const open = !previewOpen.has(id);
    if (open) {
      previewOpen.add(id);
      const source = previewSources.get(id);
      body.value = (source ? source() : '') || (previewLoaded ? '（空）' : '（预览加载中…）');
    } else previewOpen.delete(id);
    setHidden(body, !open);
    if (open) fitPreview(body);
    button.textContent = open ? '收起' : '预览';
    button.setAttribute('aria-expanded', String(open));
  }

  // 预览回包只更新已展开的原文和固定消息行的灰字，不重建列表、不触碰编辑草稿。
  function refreshPreviews() {
    for (const button of list.querySelectorAll('[data-ple-preview]')) {
      const id = button.getAttribute('data-ple-preview');
      if (!previewOpen.has(id)) continue;
      const body = previewBodyOf(button);
      const source = previewSources.get(id);
      const text = (source ? source() : '') || (previewLoaded ? '（空）' : '（预览加载中…）');
      if (!body || body.value === text) continue;
      body.value = text;
      fitPreview(body);
    }
    for (const node of list.querySelectorAll('[data-ple-fixed-summary]')) {
      const source = fixedSummaries.get(node.getAttribute('data-ple-fixed-summary'));
      node.textContent = previewText(source ? source() : '') || (previewLoaded ? '' : '（加载中…）');
    }
  }

  function schedulePreview(delay = PREVIEW_DEBOUNCE_MS) {
    if (!requestPreview || destroyed) return;
    view.clearTimeout(previewTimer);
    previewTimer = view.setTimeout(runPreview, delay);
  }

  /** 内置块里已载入的文本（片段名 → 文本）：预览与链预览按它组装，未保存的修改因此立即可见。 */
  function getDraftTexts() {
    const texts = {};
    for (const state of Object.values(builtinState)) {
      if (state.loaded && state.name) texts[state.name] = state.textarea.value;
    }
    return texts;
  }

  // 内置块的组装文本与固定消息原文只取决于片段文本和设置，与自定义消息无关，所以只在文本变化 / setEntries 时重取；
  // 请求里只带阶段槽位，结果就不受自定义消息影响（同角色的自定义消息不会和别的消息并成一条）。
  async function runPreview() {
    if (!requestPreview || destroyed) return;
    previewSeq += 1;
    const seq = previewSeq;
    try {
      const data = await requestPreview({ entries: storedEntries(defaultEntries(readEntries())), fragments: getDraftTexts() });
      if (seq !== previewSeq || destroyed) return;
      const before = JSON.stringify(previewData.fragments);
      previewData = digestPreview(data);
      previewLoaded = true;
      // TAG 指南用哪份（V4.5 / V5）由预览得知；变了就把编辑框换到对应片段上。
      if (JSON.stringify(previewData.fragments) !== before) for (const key of Object.keys(builtinEditors)) if (!builtinDirty(key)) syncBuiltin(key);
      refreshPreviews();
      refreshSummaries();
    } catch (error) {
      if (seq !== previewSeq || destroyed) return;
      announce(`预览更新失败：${errorText(error)}`);
    }
  }

  // ── 分组与固定消息行 ──

  // 固定阶段成组：左边是组名（也是整组的拖动把手，只支持鼠标 / 触摸），右边是行；自定义消息不进组。
  function buildGroup(label, rows, attrs, index) {
    const name = create('span', { className: 'lwb-ple-group-label', attrs: { 'data-ple-drag': attrs['data-ple-sort-id'], title: '拖动整组调整位置' } }, [
      create('span', { className: 'lwb-ple-group-grip', text: '⋮⋮', attrs: { 'aria-hidden': 'true' } }),
      create('span', { text: label }),
    ]);
    return create('section', { className: `lwb-ple-stage lwb-ple-group${index % 2 ? ' alt' : ''}`, attrs }, [
      name,
      create('div', { className: 'lwb-ple-group-rows' }, rows),
    ]);
  }

  // 行尾的按钮固定占两格：第一格“预览”，第二格“编辑 / 收起”。没有的那格留空，各行按钮因此上下对齐。
  function slot(button) {
    return create('span', { className: `lwb-ple-slot${button ? '' : ' empty'}`, attrs: button ? {} : { 'aria-hidden': 'true' } }, button ? [button] : []);
  }

  function roleBadge(role) {
    return create('span', { className: `lwb-ple-role ${role}`, text: ROLE_BADGE[role], attrs: { 'data-ple-role': '', title: role === 'tool' ? TOOL_ROLE_HINT : undefined } });
  }

  // getSummary 是行里那一小段灰字；缺省取预览全文的第一行。
  function buildFixedRow({ id, role, label, getText, getSummary = getText }) {
    const { button, body } = previewControls(id, label, getText);
    fixedSummaries.set(id, getSummary);
    return create('div', { className: 'lwb-ple-fixed', attrs: { role: 'listitem', 'data-ple-fixed': id } }, [
      create('div', { className: 'lwb-ple-line' }, [
        roleBadge(role),
        create('span', { className: 'lwb-ple-label', text: label }),
        create('span', { className: 'lwb-ple-summary', text: previewText(getSummary()) || (previewLoaded ? '' : '（加载中…）'), attrs: { 'data-ple-fixed-summary': id } }),
        slot(button),
        slot(null),
      ]),
      body,
    ]);
  }

  /** 各阶段里协议固定的消息行（不是预设内容，原文取自预览）。 */
  function fixedRowsBefore(stage) {
    const rows = [];
    if (stage.stageId === 'materials') rows.push(buildFixedRow({ id: 'fixed-action', role: 'user', label: '执行步骤', getText: () => previewData.action }));
    if (stage.stageId === 'approval') {
      rows.push(buildFixedRow({ id: 'fixed-approval-call', role: 'assistant', label: `${PREBUILT_MESSAGE_LABELS.call}：申请提交`, getText: () => previewData.calls.approval || '' }));
      // 预览显示真正发出去的内容（工具返回消息是带 approved 的 JSON 包装）；行里的灰字只放包装里面那句话。
      rows.push(buildFixedRow({
        id: 'fixed-approval-result', role: 'tool', label: `${PREBUILT_MESSAGE_LABELS.result}：确认提交`,
        getText: () => previewData.approvalRendered || previewData.approvalResult, getSummary: () => previewData.approvalResult,
      }));
    } else if (stage.stageId !== 'setup') {
      rows.push(buildFixedRow({ id: `fixed-${stage.stageId}-call`, role: 'assistant', label: `${PREBUILT_MESSAGE_LABELS.call}：${stage.label}`, getText: () => previewData.calls[stage.stageId] || '' }));
    }
    return rows;
  }

  // ── 行 ──

  function customTitle(entry) {
    const name = String(entry.name || '').trim();
    if (name) return name;
    if (typeof entry.fragment === 'string') return `片段 ${entry.fragment}`;
    return previewText(entry.content) || EMPTY_TITLE;
  }
  const countText = entry => (typeof entry.fragment === 'string' ? '片段' : `${String(entry.content || '').length} 字`);

  function buildHandle(entry, label) {
    return create('span', {
      className: 'lwb-ple-handle', text: '⋮⋮',
      attrs: { role: 'button', tabindex: '0', 'data-ple-drag': entry.id, 'data-ple-field': 'handle', title: '拖动调整顺序，也可聚焦后按 ↑ / ↓', 'aria-label': `拖动调整 ${label} 的顺序` },
    });
  }

  function buildSelectBox(label) {
    return create('label', { className: 'lwb-ple-select-box' }, [
      create('input', { attrs: { type: 'checkbox', 'data-ple-field': 'select', 'aria-label': `选择 ${label}`, title: '选中（Shift 点击选范围）' } }),
    ]);
  }

  function buildBuiltinRow(block) {
    const info = builtinInfo(block.key);
    const label = block.label;
    const editor = builtinEditors[block.key];
    const open = expanded.has(block.key);
    const row = create('div', {
      className: `lwb-ple-row lwb-ple-builtin${editor ? ' lwb-ple-editable' : ''}${open ? ' expanded' : ''}`,
      attrs: { role: 'listitem', 'data-block-id': block.key, 'data-builtin': 'true' },
    });
    const line = create('div', { className: 'lwb-ple-line' }, [
      roleBadge(block.role),
      create(editor ? 'button' : 'span', {
        className: editor ? 'lwb-ple-main lwb-ple-label' : 'lwb-ple-label', text: label,
        attrs: editor ? { type: 'button', 'data-ple-field': 'main', 'aria-expanded': String(open) } : {},
      }),
      create('span', { className: 'lwb-ple-summary', text: info.summary, attrs: { 'data-ple-summary': '' } }),
    ]);
    let previewBody = null;
    let previewButton = null;
    if (block.key !== TOOLS_BLOCK) {
      const preview = previewControls(block.key, label, () => builtinInfo(block.key).preview);
      previewButton = preview.button;
      previewBody = preview.body;
    }
    let actionButton = null;
    if (info.action) {
      const verb = open ? '收起' : '编辑';
      // 可编辑的行用笔形图标按钮；收起仍是文字按钮。
      actionButton = verb === '编辑'
        ? create('button', { className: 'lwb-ple-icon-btn', attrs: { type: 'button', 'data-ple-field': 'edit', title: verb, 'aria-label': `${verb}：${label}` } }, [penIcon(doc)])
        : create('button', { className: 'lwb-ple-btn lwb-ple-btn-small', text: verb, attrs: { type: 'button', 'data-ple-field': 'edit', 'aria-label': `${verb}：${label}` } });
    }
    line.appendChild(slot(previewButton));
    line.appendChild(slot(actionButton));
    row.appendChild(line);
    if (previewBody) row.appendChild(previewBody);
    if (editor && open) {
      if (!builtinState[block.key].loaded) syncBuiltin(block.key);
      row.appendChild(editor);
    }
    return row;
  }

  function buildCustomBody(entry) {
    const roleSelect = create('select', { className: 'lwb-ple-select', attrs: { 'data-ple-field': 'role' } });
    for (const role of CUSTOM_BLOCK_ROLES) {
      const option = create('option', { text: ROLE_BADGE[role], attrs: { value: role } });
      if (role === entry.role) option.setAttribute('selected', '');
      roleSelect.appendChild(option);
    }
    const nameInput = create('input', {
      className: 'lwb-ple-input',
      attrs: { type: 'text', 'data-ple-field': 'name', placeholder: '名称（可选，仅用于区分）', autocomplete: 'off' },
    });
    nameInput.value = entry.name || '';
    const byFragment = typeof entry.fragment === 'string';
    const textarea = create('textarea', { className: 'lwb-ple-textarea', attrs: { rows: '6', 'data-ple-field': 'content', placeholder: '消息内容', readonly: byFragment } });
    textarea.value = byFragment ? `（引用片段 ${entry.fragment}，内容在片段文件里；在预设原文中改成 content 后才能在这里编辑）` : entry.content || '';
    return create('div', { className: 'lwb-ple-body' }, [
      create('div', { className: 'lwb-ple-fields' }, [
        create('label', { className: 'lwb-ple-field' }, [create('span', { text: '角色' }), roleSelect]),
        create('label', { className: 'lwb-ple-field lwb-ple-field-grow' }, [create('span', { text: '名称' }), nameInput]),
      ]),
      create('label', { className: 'lwb-ple-field' }, [create('span', { text: '内容' }), textarea]),
      create('p', { className: 'lwb-ple-hint', text: '相邻且角色相同的自定义消息（中间没有固定环节）在发送时合并成一条（以换行连接，可在列表下方关闭）；内容为空或已停用的消息不发送。' }),
      create('div', { className: 'lwb-ple-body-actions' }, [
        create('button', { className: 'lwb-ple-btn lwb-ple-btn-danger', text: '删除此消息', attrs: { type: 'button', 'data-ple-field': 'delete' } }),
      ]),
    ]);
  }

  function buildCustomRow(entry) {
    const open = expanded.has(entry.id);
    const title = customTitle(entry);
    const enabled = entry.enabled !== false;
    const row = create('div', {
      className: `lwb-ple-row lwb-ple-custom${open ? ' expanded' : ''}${enabled ? '' : ' off'}`,
      attrs: { role: 'listitem', 'data-block-id': entry.id, 'data-builtin': 'false', 'data-ple-sort-id': entry.id },
    });
    const toggle = create('input', { attrs: { type: 'checkbox', 'data-ple-field': 'toggle', 'aria-label': `启用 ${title}`, title: '关闭后这条消息不会发送，但内容保留' } });
    toggle.checked = enabled;
    if (enabled) toggle.setAttribute('checked', '');
    const main = create('button', {
      className: 'lwb-ple-main',
      attrs: { type: 'button', 'data-ple-field': 'main', 'aria-expanded': open ? 'true' : 'false', title: open ? '收起' : '展开编辑' },
    }, [
      create('span', { className: `lwb-ple-label${String(entry.name || '').trim() ? '' : ' muted'}`, text: title, attrs: { 'data-ple-title': '' } }),
      create('span', { className: 'lwb-ple-count', text: countText(entry), attrs: { 'data-ple-count': '' } }),
      create('span', { className: 'lwb-ple-chevron', text: open ? '▾' : '▸', attrs: { 'aria-hidden': 'true' } }),
    ]);
    row.appendChild(create('div', { className: 'lwb-ple-line' }, [
      buildHandle(entry, title),
      buildSelectBox(title),
      roleBadge(describeEntry(entry).role),
      create('label', { className: 'lwb-ple-toggle' }, [toggle]),
      main,
    ]));
    if (open) row.appendChild(buildCustomBody(entry));
    return row;
  }

  // 输入时只改这一行的文字，不重建（保住输入法组字和焦点）。
  function patchCustomRow(row, entry) {
    const title = customTitle(entry);
    const hasName = Boolean(String(entry.name || '').trim());
    const titleNodeInRow = row.querySelector('[data-ple-title]');
    if (titleNodeInRow) {
      titleNodeInRow.textContent = title;
      titleNodeInRow.setAttribute('class', `lwb-ple-label${hasName ? '' : ' muted'}`);
    }
    const count = row.querySelector('[data-ple-count]');
    if (count) count.textContent = countText(entry);
    const badge = row.querySelector('[data-ple-role]');
    const role = describeEntry(entry).role;
    if (badge) {
      badge.setAttribute('class', `lwb-ple-role ${role}`);
      badge.textContent = ROLE_BADGE[role];
    }
    row.classList.toggle('off', entry.enabled === false);
    const labels = { '[data-ple-field="toggle"]': `启用 ${title}`, '[data-ple-drag]': `拖动调整 ${title} 的顺序`, '[data-ple-field="select"]': `选择 ${title}` };
    for (const [selector, text] of Object.entries(labels)) {
      const node = row.querySelector(selector);
      if (node) node.setAttribute('aria-label', text);
    }
  }

  // ── 焦点保持 ──

  function captureFocus() {
    const active = doc.activeElement;
    if (!active || !list.contains(active)) return null;
    const row = active.closest(ROW_SELECTOR);
    const field = active.getAttribute('data-ple-field');
    if (!row || !field) return null;
    return { id: row.getAttribute('data-block-id'), field, start: active.selectionStart, end: active.selectionEnd };
  }

  function restoreFocus(target) {
    if (!target) return;
    const row = Array.from(list.querySelectorAll(ROW_SELECTOR)).find(item => item.getAttribute('data-block-id') === target.id);
    const node = row && Array.from(row.querySelectorAll('[data-ple-field]')).find(item => item.getAttribute('data-ple-field') === target.field);
    if (!node) return;
    node.focus();
    if (typeof target.start === 'number' && typeof node.setSelectionRange === 'function') {
      try { node.setSelectionRange(target.start, target.end == null ? target.start : target.end); } catch (error) { /* 复选框等控件没有选区 */ }
    }
  }

  // ── 重建与刷新 ──

  const customEntries = () => readEntries().filter(entry => !isSlotEntry(entry));
  const isCustomId = id => customEntries().some(entry => entry.id === id);

  function rebuildList() {
    const entries = readEntries();
    const focusTarget = pendingFocus || captureFocus();
    pendingFocus = null;
    const known = new Set([...entries.map(unitId), ...BLOCKS.map(block => block.key)]);
    for (const id of Array.from(expanded)) if (!known.has(id)) expanded.delete(id);
    for (const id of Array.from(selected)) if (!isCustomId(id)) selected.delete(id);
    if (!known.has(anchorId)) anchorId = null;
    if (!known.has(lastSelectedId)) lastSelectedId = null;
    parkBuiltinEditors();
    clearNode(list);
    previewSources.clear();
    fixedSummaries.clear();
    const stages = projectEntries(entries);
    for (const entry of stages[0].leading) list.appendChild(buildCustomRow(entry));
    stages.forEach((stage, index) => {
      const rows = [...fixedRowsBefore(stage), ...stage.blocks.map(block => buildBuiltinRow(block))];
      list.appendChild(buildGroup(stage.label, rows, { 'data-ple-sort-id': SLOT_ID_PREFIX + stage.slot, 'data-ple-stage': stage.stageId }, index));
      for (const entry of stage.customs) list.appendChild(buildCustomRow(entry));
    });
    for (const body of list.querySelectorAll('[data-ple-preview-body]:not([hidden])')) fitPreview(body);
    refreshStatus();
    refreshSelectionUi();
    restoreFocus(focusTarget);
  }

  const entriesDirty = () => entriesFingerprint(readEntries()) !== entriesFingerprint(ownSaved);

  /** 未保存徽标、按钮可用性——不动列表。 */
  function refreshStatus() {
    setHidden(dirtyBadge, !entriesDirty());
    setDisabled(resetButton, isDefaultEntries(readEntries()));
    syncCollapse();
  }

  // ── 整个面板的折叠 ──

  function syncCollapse() {
    root.classList.toggle('collapsed', collapsed);
    collapseButton.classList.toggle('collapsed', collapsed);
    collapseButton.setAttribute('aria-expanded', String(!collapsed));
    collapseButton.setAttribute('aria-label', `${collapsed ? '展开' : '折叠'}请求结构`);
    collapsedCount.textContent = `共 ${readEntries().length} 条`;
    setHidden(collapsedCount, !collapsed);
  }

  function setCollapsed(value) {
    const next = Boolean(value);
    if (next === collapsed) return;
    collapsed = next;
    writeCollapsed(collapsed);
    syncCollapse();
    announce(collapsed ? '已折叠请求结构' : '已展开请求结构');
  }

  /** 内置块的摘要随文本框内容 / 预览回包变化：原地改字，不重建。 */
  function refreshSummaries() {
    for (const row of list.querySelectorAll(ROW_SELECTOR)) {
      if (row.getAttribute('data-builtin') !== 'true') continue;
      const node = row.querySelector('[data-ple-summary]');
      if (node) node.textContent = builtinInfo(row.getAttribute('data-block-id')).summary;
    }
  }

  // 拖到视口上下边缘时滚动页面（面板随窗口滚动）。
  function autoScroll(event) {
    const edge = 48;
    if (event.clientY < edge) view.scrollBy(0, -14);
    else if (event.clientY > view.innerHeight - edge) view.scrollBy(0, 14);
  }

  const sortableIds = entries => entries.map(unitId);

  // ── 用户操作 ──

  function commit(next, { rebuild = true } = {}) {
    clearUndo();
    ownEntries = next;
    onChange(next);
    if (rebuild) rebuildList(); else refreshStatus();
  }

  function labelOf(entry) {
    const meta = describeEntry(entry);
    return meta.builtin ? meta.label : customTitle(entry);
  }

  const orderedIds = () => readEntries().map(unitId);
  const selectedInOrder = () => orderedIds().filter(id => selected.has(id));
  const selectedCustomIds = () => customEntries().filter(entry => selected.has(entry.id)).map(entry => entry.id);
  const rowOf = id => Array.from(list.querySelectorAll(ROW_SELECTOR)).find(item => item.getAttribute('data-block-id') === id) || null;

  // ── 展开（手风琴）──

  function expandOnly(id) {
    expanded.clear();
    if (id) expanded.add(id);
  }

  function toggleExpanded(id) {
    if (expanded.has(id)) expanded.delete(id); else expandOnly(id);
    pendingFocus = { id, field: 'main' };
    rebuildList();
  }

  // ── 选择 ──

  function refreshSelectionUi() {
    root.classList.toggle('select-mode', selectMode);
    selectModeButton.setAttribute('aria-pressed', selectMode ? 'true' : 'false');
    for (const row of list.querySelectorAll(ROW_SELECTOR)) {
      const on = selected.has(row.getAttribute('data-block-id'));
      row.classList.toggle('selected', on);
      const box = row.querySelector('[data-ple-field="select"]');
      if (box) {
        box.checked = on;
        if (on) box.setAttribute('checked', ''); else box.removeAttribute('checked');
      }
    }
    const customSelected = customEntries().filter(entry => selected.has(entry.id));
    setHidden(selectionBar, selected.size === 0);
    selectionCount.textContent = `已选 ${selected.size} 项`;
    const noCustom = customSelected.length === 0;
    const anyEnabled = customSelected.some(entry => entry.enabled !== false);
    bulkEnableButton.textContent = anyEnabled || noCustom ? '停用' : '启用';
    bulkEnableButton.title = anyEnabled ? '停用选中的自定义消息（内容保留，但不发送）' : '启用选中的自定义消息';
    for (const button of [copyButton, bulkDeleteButton, bulkEnableButton]) setDisabled(button, noCustom);
    if (selected.size === 0) selectionNote.textContent = '';
  }

  function clearSelection({ leaveMode = false } = {}) {
    selected.clear();
    anchorId = null;
    lastSelectedId = null;
    if (!leaveMode) selectMode = false;
    selectionNote.textContent = '';
    refreshSelectionUi();
  }

  function afterSelectionChange() {
    if (selected.size > 0) selectMode = true;
    selectionNote.textContent = '';
    refreshSelectionUi();
    announce(selected.size ? `已选 ${selected.size} 项` : '已取消选择');
  }

  function selectOne(id, on = null) {
    if (!isCustomId(id)) return;
    const shouldAdd = on === null ? !selected.has(id) : on;
    if (shouldAdd) {
      selected.add(id);
      lastSelectedId = id;
    } else {
      selected.delete(id);
      if (lastSelectedId === id) lastSelectedId = lastOf(selectedInOrder()) || null;
    }
    anchorId = id;
    afterSelectionChange();
  }

  function selectRangeTo(id) {
    const ids = customEntries().map(entry => entry.id);
    const from = ids.indexOf(anchorId == null ? id : anchorId);
    const to = ids.indexOf(id);
    if (to < 0) return;
    const [lo, hi] = from < 0 ? [to, to] : [Math.min(from, to), Math.max(from, to)];
    for (const item of ids.slice(lo, hi + 1)) selected.add(item);
    lastSelectedId = id;
    if (anchorId === null) anchorId = id;
    afterSelectionChange();
  }

  function toggleSelectMode() {
    setCollapsed(false); // 折叠时看不到选择框：先展开
    if (selectMode) {
      clearSelection();
      announce('已退出多选');
    } else {
      selectMode = true;
      refreshSelectionUi();
      announce('已进入多选：点选择框，或按住 Shift 点击选范围');
    }
  }

  // ── 撤销条 ──

  function clearUndo() {
    undoState = null;
    setHidden(undoBar, true);
    undoText.textContent = '';
  }

  function showUndo(text, previous) {
    undoState = { entries: previous };
    undoText.textContent = text;
    setHidden(undoBar, false);
  }

  function handleUndo() {
    if (!undoState) return;
    commit(undoState.entries);
    announce('已撤销，结构恢复到操作之前');
  }

  // ── 添加 / 恢复 / 删除 / 排序 ──

  /** 新消息插在谁的下方：当前展开的消息（内置块展开时 = 它所在的阶段）→ 最近选中的消息 → 末尾（null）。 */
  function insertionAnchorId(entries) {
    const known = new Set(entries.map(unitId));
    for (const id of expanded) {
      if (known.has(id)) return id;
      const block = BLOCK_BY_KEY.get(id);
      if (block) return SLOT_ID_PREFIX + block.slot;
    }
    if (lastSelectedId && known.has(lastSelectedId)) return lastSelectedId;
    return lastOf(selectedInOrder()) || null;
  }

  function handleAdd() {
    setCollapsed(false); // 折叠时新消息会加在看不见的地方：先展开
    const entries = readEntries();
    const anchor = insertionAnchorId(entries);
    const anchorEntry = entries.find(entry => unitId(entry) === anchor) || null;
    const entry = createCustomEntry({ role: 'user' }, entries.map(unitId), random);
    expandOnly(entry.id);
    pendingFocus = { id: entry.id, field: 'content' };
    commit(addEntryAfter(entries, entry, anchorEntry ? anchor : undefined));
    const row = rowOf(entry.id);
    if (row && row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
    const total = list.querySelectorAll(ROW_SELECTOR).length;
    announce(anchorEntry
      ? `已在“${labelOf(anchorEntry)}”下方添加一条自定义消息，共 ${total} 项`
      : `已在末尾添加一条自定义消息，共 ${total} 项`);
  }

  function handleReset() {
    const entries = readEntries();
    const customCount = customEntries().length;
    if (customCount > 0 && !ask(`恢复默认结构会移除全部 ${customCount} 条自定义消息。\n只改当前草稿，点击“保存结构”后才会生效。确定吗？`)) return;
    expanded.clear();
    clearSelection({ leaveMode: true });
    commit(defaultEntries(entries));
    showUndo(customCount > 0 ? `已恢复默认结构，移除了 ${customCount} 条自定义消息` : '已恢复默认结构', entries);
    addButton.focus();
    announce(customCount > 0 ? `已恢复默认结构，移除了 ${customCount} 条自定义消息` : '已恢复默认结构');
  }

  function handleDelete(id) {
    const entries = readEntries();
    const index = entries.findIndex(entry => !isSlotEntry(entry) && entry.id === id);
    const entry = entries[index];
    if (!entry) return;
    if ((String(entry.content || '').trim() || typeof entry.fragment === 'string') && !ask(`确定删除“${customTitle(entry)}”吗？其中的内容会一并丢失。`)) return;
    const name = customTitle(entry);
    expanded.delete(id);
    selected.delete(id);
    // 删完后焦点落到原位置的下一项（没有就上一项）的手柄，键盘用户不至于丢到页面顶部。
    const neighbor = entries.slice(index + 1).find(item => !isSlotEntry(item))
      || entries.slice(0, index).reverse().find(item => !isSlotEntry(item));
    pendingFocus = neighbor ? { id: neighbor.id, field: 'handle' } : null;
    commit(removeEntry(entries, id));
    if (!neighbor) addButton.focus();
    showUndo(`已删除“${name}”`, entries);
    announce(`已删除“${name}”`);
  }

  function handleBulkCopy() {
    const entries = readEntries();
    const { entries: next, copies } = duplicateEntries(entries, selectedInOrder(), random);
    if (!copies.length) return;
    selected.clear();
    for (const copy of copies) selected.add(copy.id);
    lastSelectedId = lastOf(copies).id;
    anchorId = lastSelectedId;
    commit(next);
    showUndo(`已复制 ${copies.length} 条消息`, entries);
    announce(`已复制 ${copies.length} 条消息，副本放在原消息下方并已选中`);
  }

  function handleBulkDelete() {
    const entries = readEntries();
    const { entries: next, removedIds } = removeEntries(entries, selectedInOrder());
    if (!removedIds.length) return;
    for (const id of removedIds) {
      selected.delete(id);
      expanded.delete(id);
    }
    commit(next);
    showUndo(`已删除 ${removedIds.length} 条消息`, entries);
    announce(`已删除 ${removedIds.length} 条消息`);
  }

  function handleBulkEnable() {
    const ids = selectedCustomIds();
    if (!ids.length) return;
    const entries = readEntries();
    const anyEnabled = customEntries().some(entry => ids.includes(entry.id) && entry.enabled !== false);
    commit(setEntriesEnabled(entries, ids, !anyEnabled));
    announce(anyEnabled ? `已停用 ${ids.length} 条消息` : `已启用 ${ids.length} 条消息`);
  }

  function handleReorder(orderedIdsNext, meta) {
    const oldIds = sortableIds(readEntries());
    const next = reorderEntries(readEntries(), orderedIdsNext);
    const nextIds = sortableIds(next);
    if (nextIds.every((id, index) => id === oldIds[index])) {
      announce('固定环节之间的先后不能调整');
      rebuildList();
      return;
    }
    commit(next);
    if (meta && Array.isArray(meta.group) && meta.group.length > 1) {
      const positions = meta.group.map(id => nextIds.indexOf(id) + 1).filter(position => position > 0);
      announce(`已移动 ${meta.group.length} 项，现在位于第 ${Math.min(...positions)}–${Math.max(...positions)} 位，共 ${nextIds.length} 位`);
      return;
    }
    const movedId = findMovedId(oldIds, orderedIdsNext);
    const movedStage = slotOfUnit(movedId);
    if (movedStage) announce(movedStage.stageId === 'approval' ? '“提交确认”已移动位置' : `“${movedStage.label}”整组已移动位置`);
    else if (movedId) {
      const entry = next.find(item => unitId(item) === movedId);
      const position = nextIds.indexOf(movedId) + 1;
      announce(`“${entry ? labelOf(entry) : movedId}”已移到第 ${position} 位，共 ${nextIds.length} 位`);
    }
  }

  function handlePatch(id, patch, row) {
    const next = updateEntry(readEntries(), id, patch);
    commit(next, { rebuild: false });
    const entry = next.find(item => !isSlotEntry(item) && item.id === id);
    if (entry && row) patchCustomRow(row, entry);
  }

  function fieldOf(event) {
    const node = event.target && event.target.closest ? event.target.closest('[data-ple-field]') : null;
    const row = node ? node.closest(ROW_SELECTOR) : null;
    if (!node || !row || !list.contains(row)) return null;
    return { node, row, field: node.getAttribute('data-ple-field'), id: row.getAttribute('data-block-id') };
  }

  listen(list, 'click', (event) => {
    const target = event.target;
    if (!target || !target.closest) return;
    const previewButton = target.closest('[data-ple-preview]');
    if (previewButton) { togglePreview(previewButton); return; }
    // Ctrl / ⌘ / Shift 点击行头 = 选择（Shift 选范围），不触发展开、编辑等原有操作。
    const modifier = event.ctrlKey || event.metaKey || event.shiftKey;
    const row = target.closest(ROW_SELECTOR);
    if (modifier && row && list.contains(row) && target.closest('.lwb-ple-line') && !target.closest(MODIFIER_IGNORE_SELECTOR)) {
      event.preventDefault();
      const id = row.getAttribute('data-block-id');
      if (event.shiftKey) selectRangeTo(id); else selectOne(id);
      return;
    }
    const hit = fieldOf(event);
    if (!hit) return;
    if (hit.field === 'select') {
      if (event.shiftKey) selectRangeTo(hit.id); else selectOne(hit.id, Boolean(hit.node.checked));
    } else if (hit.field === 'main') toggleExpanded(hit.id);
    else if (hit.field === 'edit') { if (builtinEditors[hit.id]) toggleExpanded(hit.id); }
    else if (hit.field === 'delete') handleDelete(hit.id);
  });
  listen(list, 'input', (event) => {
    const hit = fieldOf(event);
    if (!hit) return;
    if (hit.field === 'name') handlePatch(hit.id, { name: hit.node.value }, hit.row);
    else if (hit.field === 'content') handlePatch(hit.id, { content: hit.node.value }, hit.row);
  });
  listen(list, 'change', (event) => {
    const hit = fieldOf(event);
    if (!hit) return;
    if (hit.field === 'toggle') handlePatch(hit.id, { enabled: Boolean(hit.node.checked) }, hit.row);
    else if (hit.field === 'role') handlePatch(hit.id, { role: hit.node.value }, hit.row);
  });
  listen(collapseButton, 'click', () => setCollapsed(!collapsed));
  listen(addButton, 'click', handleAdd);
  listen(resetButton, 'click', handleReset);
  listen(selectModeButton, 'click', toggleSelectMode);
  listen(copyButton, 'click', handleBulkCopy);
  listen(bulkDeleteButton, 'click', handleBulkDelete);
  listen(bulkEnableButton, 'click', handleBulkEnable);
  listen(clearSelectionButton, 'click', () => { clearSelection({ leaveMode: true }); announce('已取消选择'); });
  listen(undoButton, 'click', handleUndo);
  listen(undoClose, 'click', clearUndo);

  clearNode(container);
  container.appendChild(root);
  sortable = createSortableList({
    container: list,
    rowSelector: '[data-ple-sort-id]',
    handleSelector: HANDLE_SELECTOR,
    getId: row => row.getAttribute('data-ple-sort-id'),
    onReorder: handleReorder,
    moveStep: (_ids, id, direction) => sortableIds(moveEntries(readEntries(), [id], direction)),
    // 拖动 / 键盘移动选中的行之一时，整组一起动。
    getGroupIds: id => (selected.size > 1 && selected.has(id) ? selectedInOrder() : null),
    moveGroupStep: (_ids, group, direction) => sortableIds(moveEntries(readEntries(), group, direction)),
    autoScroll,
    document: doc,
    draggingClass: 'dragging',
    beforeClass: 'drop-before',
    afterClass: 'drop-after',
    bodyClass: 'lwb-ple-dragging',
  });
  rebuildList();

  return {
    /** 设置条目（同时当作“已保存”的基准）并重绘；内置块文本没有未保存修改的会跟着宿主刷新。 */
    setEntries(entries) {
      clearUndo();
      ownEntries = orderEntries(entries, { trimName: true });
      ownSaved = ownEntries;
      for (const key of Object.keys(builtinEditors)) syncBuiltin(key);
      rebuildList();
      schedulePreview(0);
    },
    /** 当前草稿，写回预设的形式（名称去掉首尾空格，空名称与 enabled: true 不写）。 */
    getEntries: () => storedEntries(readEntries()),
    isDirty: entriesDirty,
    hasUnsavedText: () => Object.keys(builtinEditors).some(builtinDirty),
    getDraftTexts,
    /** 宿主在别处改了片段文本后调用：没有未保存修改的输入框跟着更新。 */
    refreshBuiltinTexts() {
      for (const key of Object.keys(builtinEditors)) syncBuiltin(key);
      refreshSummaries();
      schedulePreview(0);
    },
    refreshPreview: () => schedulePreview(0),
    isCollapsed: () => collapsed,
    setCollapsed,
    destroy() {
      destroyed = true;
      view.clearTimeout(previewTimer);
      if (sortable) sortable.destroy();
      sortable = null;
      listeners.splice(0).forEach(off => off());
      if (root.parentNode) root.parentNode.removeChild(root);
    },
  };
}

window.DrawLayoutEditor = {
  configure,
  mount,
  previewText,
  findMovedId,
  digestPreview,
  entries: {
    get SLOTS() { return SLOTS; },
    createCustomEntry, orderEntries, storedEntries, entriesFingerprint, defaultEntries, isDefaultEntries, projectEntries, describeEntry,
    addEntryAfter, duplicateEntries, removeEntries, setEntriesEnabled, moveEntries, removeEntry, updateEntry, reorderEntries, slotOrderOk,
  },
  sortable: { computeInsertIndex, dropMarkFor, moveIdToIndex, computeGroupInsertIndex, dropMarkForGroup, moveGroupToIndex, createSortableList },
};
})();
