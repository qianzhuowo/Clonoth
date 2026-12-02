// 提示词页的纯逻辑：草稿条目的排序/启停/校验、预览段 → 着色与条目定位。
// 校验规则与 engine/prompt_presets.py 的 parse_preset 同义（前端只为就地提示，最终以后端 422 为准）。
import type { PresetData, PresetEntryData, PreviewSegment, PromptTargetSpec, TargetSlotSpec } from '../../../api/supervisor/prompts';

export const SLOT_HISTORY = 'history';
export const SECTION_PREFIX = 'section:';
const DEFAULT_ID_PATTERN = '^[A-Za-z0-9_-]{1,64}$';
const FRAGMENT_RE = /^[A-Za-z0-9_-]+(?:\/[A-Za-z0-9_-]+)*$/;

/** 编辑中的条目：key 只在页面内用（拖拽、展开、段跳转），不写入文件。 */
export interface DraftEntry {
  key: string;
  data: PresetEntryData;
}

let keySeq = 0;
export const newEntryKey = () => `e${++keySeq}`;

export const isSlot = (entry: PresetEntryData) => typeof entry.slot === 'string';
export const sectionOf = (entry: PresetEntryData) =>
  entry.slot && entry.slot.startsWith(SECTION_PREFIX) ? entry.slot.slice(SECTION_PREFIX.length) : '';

export function toDraftEntries(preset: PresetData | null | undefined): DraftEntry[] {
  return (preset?.entries || []).map((data) => ({ key: newEntryKey(), data: { ...data } }));
}

/** 草稿 → 写回的预设映射；未知顶层字段原样保留。 */
export function toPresetData(base: PresetData, entries: DraftEntry[]): PresetData {
  return { ...base, entries: entries.map((entry) => entry.data) };
}

/** 判断未保存用的指纹：缺省值（enabled: true、merge_adjacent_roles: true）与未定义字段不算差异。 */
export function presetFingerprint(data: PresetData | null | undefined): string {
  if (!data) return '';
  const { merge_adjacent_roles: merge, entries, ...rest } = data;
  const clean = (value: Record<string, unknown>) =>
    Object.fromEntries(Object.entries(value).filter(([, v]) => v !== undefined).sort(([a], [b]) => a.localeCompare(b)));
  return JSON.stringify({
    ...clean(rest),
    merge: merge !== false,
    entries: (entries || []).map(({ enabled, ...entry }) => ({ ...clean(entry), enabled: enabled !== false })),
  });
}

const historyIndex = (entries: DraftEntry[]) => entries.findIndex((entry) => entry.data.slot === SLOT_HISTORY);

/** 没有 target 词表时按引擎节点（node）的规则：有会话历史槽位、section 槽位。 */
const isNodeTarget = (target?: PromptTargetSpec) => !target || target.slots.some((slot) => slot.slot === SLOT_HISTORY);

/** 条目对应的槽位声明（section:<name> 对应 node 词表里的 section: 前缀项）。 */
export function slotSpecOf(entry: PresetEntryData, target?: PromptTargetSpec): TargetSlotSpec | undefined {
  if (!entry.slot || !target) return undefined;
  return target.slots.find((slot) => slot.slot === entry.slot)
    || (sectionOf(entry) ? target.slots.find((slot) => slot.slot.startsWith(SECTION_PREFIX)) : undefined);
}

const slotOrderOk = (entries: DraftEntry[], target?: PromptTargetSpec) => {
  if (!target?.ordered_slots) return true;
  const order = target.slots.map((slot) => slot.slot);
  const seen = entries.map((entry) => order.indexOf(entry.data.slot || '')).filter((index) => index >= 0);
  return seen.every((value, index) => index === 0 || seen[index - 1] <= value);
};

/** node：section 槽位只能在 history 之前；ordered_slots 的 target：槽位相对顺序固定。违反时拒绝这次移动（返回原数组）。 */
export function moveEntry(entries: DraftEntry[], from: number, to: number, target?: PromptTargetSpec): DraftEntry[] {
  if (from === to || from < 0 || to < 0 || from >= entries.length || to >= entries.length) return entries;
  const next = entries.slice();
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  if (isNodeTarget(target)) {
    const history = historyIndex(next);
    if (history >= 0 && next.some((entry, index) => sectionOf(entry.data) && index > history)) return entries;
  }
  return slotOrderOk(next, target) ? next : entries;
}

export const canMove = (entries: DraftEntry[], from: number, to: number, target?: PromptTargetSpec) =>
  moveEntry(entries, from, to, target) !== entries;

/** 槽位能否停用看词表 can_disable（缺省不能）；文本条目随意。 */
export const canToggle = (entry: PresetEntryData, target?: PromptTargetSpec) =>
  !isSlot(entry) || slotSpecOf(entry, target)?.can_disable === true;

/** 必需槽位（required）不能删；其它条目随意。 */
export const canDelete = (entry: PresetEntryData, target?: PromptTargetSpec) =>
  !isSlot(entry) || (isNodeTarget(target) ? entry.slot !== SLOT_HISTORY : !slotSpecOf(entry, target)?.required);

export function toggleEntry(entries: DraftEntry[], key: string, target?: PromptTargetSpec): DraftEntry[] {
  return entries.map((entry) => (entry.key === key && canToggle(entry.data, target)
    ? { ...entry, data: { ...entry.data, enabled: entry.data.enabled === false } }
    : entry));
}

export interface DraftIssues {
  /** 条目 key → 问题列表。 */
  entries: Record<string, string[]>;
  /** 整个预设层面的问题（槽位数量、顺序、section 重复等）。 */
  preset: string[];
}

export function validateDraft(entries: DraftEntry[], target?: PromptTargetSpec): DraftIssues {
  const idRe = new RegExp(target?.entry.id_pattern || DEFAULT_ID_PATTERN);
  const node = isNodeTarget(target);
  const issues: DraftIssues = { entries: {}, preset: [] };
  const add = (key: string, text: string) => { (issues.entries[key] ||= []).push(text); };
  const idCount = new Map<string, number>();
  for (const entry of entries) if (!isSlot(entry.data)) idCount.set(entry.data.id || '', (idCount.get(entry.data.id || '') || 0) + 1);
  const history = historyIndex(entries);
  const sections = new Set<string>();
  entries.forEach((entry, index) => {
    const data = entry.data;
    if (isSlot(data)) {
      const section = node ? sectionOf(data) : '';
      const spec = slotSpecOf(data, target);
      if (node ? data.slot !== SLOT_HISTORY && !section : !spec) add(entry.key, `未知槽位 ${data.slot}`);
      if (section) {
        if (sections.has(section)) add(entry.key, `section 槽位 ${section} 重复`);
        sections.add(section);
        if (history >= 0 && index > history) add(entry.key, 'section 槽位只能放在会话历史之前');
      }
      if (data.enabled === false && spec?.can_disable !== true) add(entry.key, '这个槽位不能停用');
      const parts = spec?.parts || [];
      const given = data.fragments || {};
      for (const key of Object.keys(given)) if (!parts.some((part) => part.key === key)) add(entry.key, `没有片段位 ${key}`);
      for (const part of parts) {
        const value = given[part.key];
        if (value === undefined) add(entry.key, `缺少片段位 ${part.label}`);
        else if (value === null) { if (!part.optional) add(entry.key, `${part.label} 不能停用`); }
        else if (!FRAGMENT_RE.test(value)) add(entry.key, `${part.label}：请选择或填写合法的片段名`);
      }
      return;
    }
    const id = data.id || '';
    if (!idRe.test(id)) add(entry.key, 'id 只能用字母、数字、_ 与 -（1–64 字符）');
    else if ((idCount.get(id) || 0) > 1) add(entry.key, `id ${id} 重复`);
    const hasContent = data.content !== undefined;
    const hasFragment = data.fragment !== undefined;
    if (hasContent === hasFragment) add(entry.key, '内容与片段必须二选一');
    if (hasFragment && !FRAGMENT_RE.test(data.fragment || '')) add(entry.key, '请选择或填写合法的片段名');
    if (data.depth !== undefined) {
      if (!node) add(entry.key, '这类预设没有会话历史，不能设 depth');
      else if (!Number.isInteger(data.depth) || data.depth < 0) add(entry.key, 'depth 必须是非负整数');
      if (data.scope === 'dynamic') add(entry.key, '动态条目不能设 depth');
    }
    if (!node && data.scope === 'dynamic') add(entry.key, '这类预设只支持静态条目');
  });
  if (node) {
    const historyCount = entries.filter((entry) => entry.data.slot === SLOT_HISTORY).length;
    if (historyCount !== 1) issues.preset.push('会话历史槽位必须且只能出现一次');
  } else {
    for (const spec of target?.slots || []) {
      const count = entries.filter((entry) => entry.data.slot === spec.slot).length;
      if (spec.required && count === 0) issues.preset.push(`缺少槽位「${spec.label}」`);
      if (spec.max !== undefined && count > spec.max) issues.preset.push(`槽位「${spec.label}」最多出现 ${spec.max} 次`);
    }
    if (!slotOrderOk(entries, target)) issues.preset.push(`槽位顺序必须是：${(target?.slots || []).map((slot) => slot.label).join(' → ')}`);
  }
  return issues;
}

export const issueCount = (issues: DraftIssues) =>
  issues.preset.length + Object.values(issues.entries).reduce((sum, list) => sum + list.length, 0);

/** 生成未占用的条目 id（新建条目用）。 */
export function nextEntryId(entries: DraftEntry[], base = 'entry'): string {
  const used = new Set(entries.map((entry) => entry.data.id));
  for (let n = 1; ; n += 1) if (!used.has(`${base}_${n}`)) return `${base}_${n}`;
}

// ----- 预览段 -----

export interface SegmentTone {
  /** 段背景/边框用的 --duties-* 变量。 */
  color: string;
  label: string;
}

const TONES: Record<string, SegmentTone> = {
  preset_entry: { color: '--duties-accent', label: '预设条目' },
  fragment: { color: '--duties-success', label: '片段' },
  slot_section: { color: '--duties-info', label: 'section 槽位' },
  dynamic_section: { color: '--duties-special', label: '动态 section' },
  history: { color: '--duties-secondary', label: '会话历史' },
  turn_input: { color: '--duties-warning', label: '本轮输入' },
  runtime: { color: '--duties-tertiary', label: '运行时' },
  separator: { color: '--duties-border', label: '分隔' },
  unknown: { color: '--duties-danger', label: '未知来源' },
};

export const segmentTone = (kind: string): SegmentTone => TONES[kind] || { color: '--duties-tertiary', label: kind };

/** 预览段 → 当前草稿里对应条目的 key（预设条目/片段按 entry_id，section 按槽位名）；没有对应条目返回 ''。 */
export function segmentEntryKey(segment: PreviewSegment, entries: DraftEntry[]): string {
  const ref = segment.ref && typeof segment.ref === 'object' ? segment.ref : {};
  const entryId = typeof ref.entry_id === 'string' ? ref.entry_id : '';
  if (entryId && (segment.kind === 'preset_entry' || segment.kind === 'fragment')) {
    return entries.find((entry) => !isSlot(entry.data) && entry.data.id === entryId)?.key || '';
  }
  // 插件 target 的槽位片段位：段只带片段名，定位到引用它的槽位条目。
  const fragment = typeof ref.fragment === 'string' ? ref.fragment : '';
  if (fragment && segment.kind === 'fragment') {
    const slotEntry = entries.find((entry) => isSlot(entry.data) && Object.values(entry.data.fragments || {}).includes(fragment));
    if (slotEntry) return slotEntry.key;
  }
  const section = typeof ref.section === 'string' ? ref.section : '';
  if (section && segment.kind === 'slot_section') {
    return entries.find((entry) => sectionOf(entry.data) === section)?.key || '';
  }
  if (segment.kind === 'history') return entries.find((entry) => entry.data.slot === SLOT_HISTORY)?.key || '';
  return '';
}

/** 一条消息按段切成连续片段（段之间的空隙作为无来源片段保留，保证原文完整显示）。 */
export function splitMessageBySegments(content: string, segments: PreviewSegment[]): Array<{ text: string; segment: PreviewSegment | null }> {
  const ranged = segments
    .filter((segment) => segment.range && segment.range[1] > segment.range[0])
    .sort((a, b) => a.range![0] - b.range![0]);
  if (!ranged.length) return [{ text: content, segment: segments[0] || null }];
  const out: Array<{ text: string; segment: PreviewSegment | null }> = [];
  let pos = 0;
  for (const segment of ranged) {
    const [start, end] = segment.range!;
    if (start < pos) continue;
    if (start > pos) out.push({ text: content.slice(pos, start), segment: null });
    out.push({ text: content.slice(start, end), segment });
    pos = end;
  }
  if (pos < content.length) out.push({ text: content.slice(pos), segment: null });
  return out;
}
