// 提示词结构编辑器的视图模型（纯逻辑）：把预设条目分成可视化的「组」、组间/组内移动、多选、批量与新增。
// 组只是视图：由条目在数组里的位置与属性（slot / scope / depth）算出，不写入文件。
// 规则来源与后端一致：engine/prompt_presets.py（parse_preset）与 engine/prompt.py（merge_entry_texts）、
// engine/inference/message_assembly.py（发送顺序：history 前 → history（depth 倒插）→ 本轮输入 → Dynamic → history 后）。
import type { PresetEntryData, PromptTargetSpec } from '../../../api/supervisor/prompts';
import { SLOT_HISTORY, canDelete, canToggle, isNodeTarget as isNode, isSlot, newEntryKey, nextEntryId, sectionOf, type DraftEntry } from './promptPresetDraft';

export type NodeGroupKey = 'before' | 'history' | 'dynamic' | 'after';

export interface ViewGroup {
  key: string;
  label: string;
  /** 组说明（显示在组的末尾）。 */
  note: string;
  /** 可拖动 / 可编辑的条目（按显示顺序）。 */
  keys: string[];
  /** 组的锚点：会话历史槽位、插件 target 的阶段槽位。锚点固定在组首，不能拖动。 */
  anchor?: string;
  /** 这一组能否新增条目（以及新增的条目长什么样）。 */
  canAdd: boolean;
}

const NODE_GROUPS: Record<NodeGroupKey, { label: string; note: string }> = {
  before: { label: '前置区', note: '会话历史之前：静态条目与 section 槽位，相邻同角色的静态条目可合并；可缓存。' },
  history: { label: '会话历史', note: '带 depth 的条目按深度倒插进会话历史（depth 0 = 最后一条之后）；本轮输入固定紧跟历史。' },
  dynamic: { label: '动态区', note: 'scope: dynamic 的条目每轮重算，放进本轮输入之后的 Dynamic 消息（与插件的 dynamic section 一起）。' },
  after: { label: '后置区', note: '会话历史之后、不带 depth 的静态条目：追加在本轮输入与 Dynamic 之后（相当于酒馆的 Post-History）。' },
};

/** 条目在引擎节点预设里属于哪一组。 */
export function nodeGroupOf(entries: DraftEntry[], index: number): NodeGroupKey {
  const data = entries[index].data;
  if (data.slot === SLOT_HISTORY) return 'history';
  if (!isSlot(data) && data.scope === 'dynamic') return 'dynamic';
  const history = entries.findIndex((entry) => entry.data.slot === SLOT_HISTORY);
  if (history < 0 || index < history) return 'before';
  if (!isSlot(data) && data.depth !== undefined) return 'history';
  return 'after';
}

/** 条目 → 组。node：前置 / 会话历史 / 动态 / 后置；插件 target：以槽位（阶段）分段，槽位之间的条目属于前一个槽位。 */
export function groupEntries(entries: DraftEntry[], target?: PromptTargetSpec): ViewGroup[] {
  if (isNode(target)) {
    const groups = (Object.keys(NODE_GROUPS) as NodeGroupKey[]).map((key): ViewGroup => ({ key, ...NODE_GROUPS[key], keys: [], canAdd: true }));
    const byKey = Object.fromEntries(groups.map((group) => [group.key, group])) as Record<NodeGroupKey, ViewGroup>;
    entries.forEach((entry, index) => {
      const group = byKey[nodeGroupOf(entries, index)];
      if (entry.data.slot === SLOT_HISTORY) group.anchor = entry.key;
      else group.keys.push(entry.key);
    });
    return groups;
  }
  const groups: ViewGroup[] = [{ key: 'head', label: '开头', note: '所有阶段之前的自定义消息。', keys: [], canAdd: true }];
  for (const entry of entries) {
    if (isSlot(entry.data)) {
      const spec = target?.slots.find((slot) => slot.slot === entry.data.slot);
      groups.push({ key: `slot:${entry.key}`, label: spec?.label || entry.data.slot || '', note: spec?.note || '', keys: [], anchor: entry.key, canAdd: true });
    } else groups[groups.length - 1].keys.push(entry.key);
  }
  return groups;
}

/** 组 → 条目数组（组的显示顺序就是写回顺序）。 */
export function flattenGroups(groups: ViewGroup[], entries: DraftEntry[]): DraftEntry[] {
  const byKey = new Map(entries.map((entry) => [entry.key, entry]));
  const out: DraftEntry[] = [];
  for (const group of groups) {
    for (const key of group.anchor ? [group.anchor, ...group.keys] : group.keys) {
      const entry = byKey.get(key);
      if (entry) out.push(entry);
    }
  }
  return out;
}

/** 条目能否放进某组（不改变条目自身属性：组是条目属性的结果，不靠拖拽偷偷改 scope / depth）。 */
export function canPlace(entry: PresetEntryData, groupKey: string, fromGroup: string, target?: PromptTargetSpec): boolean {
  if (!isNode(target)) return !isSlot(entry);
  if (groupKey === fromGroup) return true;
  // section 槽位只能在前置区（放错位置的可以拖回去）；会话历史是锚点，不在 keys 里。
  if (isSlot(entry)) return groupKey === 'before';
  if (entry.scope === 'dynamic' || fromGroup === 'dynamic' || groupKey === 'dynamic') return false;
  if (groupKey === 'history') return entry.depth !== undefined;
  // 带 depth 的条目落到会话历史之后就是倒插，留在会话历史组里调整。
  return groupKey === 'before' || entry.depth === undefined;
}

export interface MoveResult {
  entries: DraftEntry[];
  /** 拒绝原因；为空表示已移动。 */
  blocked: string;
}

const BLOCK_REASON: Record<string, string> = {
  slot: 'section 槽位只能放在会话历史之前（前置区）',
  dynamic: '动态条目只在动态区内排序；要改成静态条目，在条目里把 scope 改为 static',
  history: '只有带 depth 的条目会倒插进会话历史；在条目里填写 depth 后再移动',
  depth: '带 depth 的条目放在会话历史之后就是倒插，请在「会话历史」组里调整',
  anchor: '这一行是固定结构，不能移动',
};

function blockReason(entry: PresetEntryData, groupKey: string, target?: PromptTargetSpec): string {
  if (isSlot(entry)) return isNode(target) ? BLOCK_REASON.slot : BLOCK_REASON.anchor;
  if (entry.scope === 'dynamic' || groupKey === 'dynamic') return BLOCK_REASON.dynamic;
  return groupKey === 'history' ? BLOCK_REASON.history : BLOCK_REASON.depth;
}

/** 把条目 key 移到 toGroup 的第 toIndex 位（toIndex 按目标组移除自身后的位置计）。 */
export function moveInView(entries: DraftEntry[], key: string, toGroup: string, toIndex: number, target?: PromptTargetSpec): MoveResult {
  const groups = groupEntries(entries, target);
  const from = groups.find((group) => group.keys.includes(key));
  const dest = groups.find((group) => group.key === toGroup);
  const entry = entries.find((item) => item.key === key);
  if (!entry || !dest) return { entries, blocked: '' };
  if (!from) return { entries, blocked: BLOCK_REASON.anchor };
  if (!canPlace(entry.data, dest.key, from.key, target)) return { entries, blocked: blockReason(entry.data, dest.key, target) };
  from.keys = from.keys.filter((item) => item !== key);
  dest.keys.splice(Math.max(0, Math.min(toIndex, dest.keys.length)), 0, key);
  const next = flattenGroups(groups, entries);
  return { entries: next.every((item, index) => item === entries[index]) ? entries : next, blocked: '' };
}

/** 组内上下移一位（键盘 ↑↓ / Alt+↑↓）。 */
export function moveWithinGroup(entries: DraftEntry[], key: string, delta: -1 | 1, target?: PromptTargetSpec): DraftEntry[] {
  const group = groupEntries(entries, target).find((item) => item.keys.includes(key));
  if (!group) return entries;
  const index = group.keys.indexOf(key) + delta;
  if (index < 0 || index >= group.keys.length) return entries;
  return moveInView(entries, key, group.key, index, target).entries;
}

/** 显示顺序里 a 到 b（含两端）之间的可选条目 key：Shift 点击的范围多选。 */
export function rangeKeys(visual: string[], a: string, b: string): string[] {
  const i = visual.indexOf(a);
  const j = visual.indexOf(b);
  if (i < 0 || j < 0) return [b];
  return visual.slice(Math.min(i, j), Math.max(i, j) + 1);
}

/** 新增一条条目到组末尾（按组决定 role / scope / depth），返回新数组与新 key。 */
export function addToGroup(entries: DraftEntry[], groupKey: string, target?: PromptTargetSpec): { entries: DraftEntry[]; key: string } {
  const id = nextEntryId(entries);
  const node = isNode(target);
  const data: PresetEntryData = { id, name: '新条目', role: node ? 'system' : (target?.roles.includes('user') ? 'user' : target?.roles[0] || 'user'), content: '' };
  if (node && groupKey === 'dynamic') data.scope = 'dynamic';
  if (node && groupKey === 'history') data.depth = 4;
  const entry: DraftEntry = { key: newEntryKey(), data };
  const groups = groupEntries(entries, target);
  const group = groups.find((item) => item.key === groupKey);
  if (!group) return { entries: [...entries, entry], key: entry.key };
  group.keys.push(entry.key);
  // 没有会话历史槽位时（预设损坏），前置区之外的新条目只能追加到末尾。
  return { entries: flattenGroups(groups, [...entries, entry]), key: entry.key };
}

/** 放置一个未放置的静态 section：前置区末尾（会话历史之前）。 */
export function placeSection(entries: DraftEntry[], name: string, target?: PromptTargetSpec): DraftEntry[] {
  const entry: DraftEntry = { key: newEntryKey(), data: { slot: `section:${name}` } };
  const groups = groupEntries([...entries, entry], target);
  const before = groups.find((group) => group.key === 'before');
  if (!before) return [...entries, entry];
  groups.forEach((group) => { group.keys = group.keys.filter((key) => key !== entry.key); });
  before.keys.push(entry.key);
  return flattenGroups(groups, [...entries, entry]);
}

export type BatchAction = 'enable' | 'disable' | 'duplicate' | 'delete';

/** 批量操作选中的条目；不适用的条目（不能停用的槽位、必需槽位）跳过，返回跳过数。 */
export function applyBatch(entries: DraftEntry[], keys: Set<string>, action: BatchAction, target?: PromptTargetSpec): { entries: DraftEntry[]; skipped: number } {
  let skipped = 0;
  if (action === 'delete') {
    const next = entries.filter((entry) => {
      if (!keys.has(entry.key)) return true;
      if (canDelete(entry.data, target)) return false;
      skipped += 1;
      return true;
    });
    return { entries: next, skipped };
  }
  if (action === 'duplicate') {
    const out: DraftEntry[] = [];
    const taken = [...entries];
    for (const entry of entries) {
      out.push(entry);
      if (!keys.has(entry.key)) continue;
      if (isSlot(entry.data)) { skipped += 1; continue; }
      const copy: DraftEntry = { key: newEntryKey(), data: { ...entry.data, id: nextEntryId(taken, entry.data.id || 'entry'), name: entry.data.name ? `${entry.data.name}（副本）` : undefined } };
      if (copy.data.name === undefined) delete copy.data.name;
      taken.push(copy);
      out.push(copy);
    }
    return { entries: out, skipped };
  }
  const enabled = action === 'enable';
  return {
    entries: entries.map((entry) => {
      if (!keys.has(entry.key) || (entry.data.enabled !== false) === enabled) return entry;
      if (!canToggle(entry.data, target)) { skipped += 1; return entry; }
      const data = { ...entry.data };
      if (enabled) delete data.enabled; else data.enabled = false;
      return { ...entry, data };
    }),
    skipped,
  };
}

/** 条目的来源 kind：编辑器徽标与预览段共用同一套 kind（styles/prompt-layout.css 的 .ple-src[data-kind]）。 */
export function entryKind(entry: PresetEntryData): string {
  if (entry.slot === SLOT_HISTORY) return 'history';
  if (sectionOf(entry)) return 'slot_section';
  if (isSlot(entry)) return 'runtime';
  if (entry.scope === 'dynamic') return 'dynamic';
  return entry.fragment !== undefined ? 'fragment' : 'preset_entry';
}

/** 不阻止保存的提醒（后端接受，但写了不生效）。 */
export function entryNotes(entries: DraftEntry[], target?: PromptTargetSpec): Record<string, string[]> {
  const notes: Record<string, string[]> = {};
  if (!isNode(target)) return notes;
  entries.forEach((entry, index) => {
    if (!isSlot(entry.data) && entry.data.depth !== undefined && entry.data.scope !== 'dynamic' && nodeGroupOf(entries, index) === 'before') {
      (notes[entry.key] ||= []).push('depth 只对会话历史之后的条目生效；放在前置区时按普通静态条目发送');
    }
  });
  return notes;
}
