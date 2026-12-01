// 提示词页的纯逻辑：草稿条目的排序/启停/校验、预览段 → 着色与条目定位。
// 校验规则与 engine/prompt_presets.py 的 parse_preset 同义（前端只为就地提示，最终以后端 422 为准）。
import type { PresetData, PresetEntryData, PreviewSegment } from '../../../api/supervisor/prompts';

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

/** section 槽位只能在 history 之前；违反时拒绝这次移动（返回原数组）。 */
export function moveEntry(entries: DraftEntry[], from: number, to: number): DraftEntry[] {
  if (from === to || from < 0 || to < 0 || from >= entries.length || to >= entries.length) return entries;
  const next = entries.slice();
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  const history = historyIndex(next);
  if (history >= 0 && next.some((entry, index) => sectionOf(entry.data) && index > history)) return entries;
  return next;
}

export const canMove = (entries: DraftEntry[], from: number, to: number) => moveEntry(entries, from, to) !== entries;

/** 槽位不能停用（targets.slots[].can_disable 全为 false）；文本条目随意。 */
export const canToggle = (entry: PresetEntryData) => !isSlot(entry);

export function toggleEntry(entries: DraftEntry[], key: string): DraftEntry[] {
  return entries.map((entry) => (entry.key === key && canToggle(entry.data)
    ? { ...entry, data: { ...entry.data, enabled: entry.data.enabled === false } }
    : entry));
}

export interface DraftIssues {
  /** 条目 key → 问题列表。 */
  entries: Record<string, string[]>;
  /** 整个预设层面的问题（history 数量、section 重复等）。 */
  preset: string[];
}

export function validateDraft(entries: DraftEntry[], idPattern = DEFAULT_ID_PATTERN): DraftIssues {
  const idRe = new RegExp(idPattern);
  const issues: DraftIssues = { entries: {}, preset: [] };
  const add = (key: string, text: string) => { (issues.entries[key] ||= []).push(text); };
  const idCount = new Map<string, number>();
  for (const entry of entries) if (!isSlot(entry.data)) idCount.set(entry.data.id || '', (idCount.get(entry.data.id || '') || 0) + 1);
  const history = historyIndex(entries);
  const sections = new Set<string>();
  entries.forEach((entry, index) => {
    const data = entry.data;
    if (isSlot(data)) {
      const section = sectionOf(data);
      if (data.slot !== SLOT_HISTORY && !section) add(entry.key, `未知槽位 ${data.slot}`);
      if (section) {
        if (sections.has(section)) add(entry.key, `section 槽位 ${section} 重复`);
        sections.add(section);
        if (history >= 0 && index > history) add(entry.key, 'section 槽位只能放在会话历史之前');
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
      if (!Number.isInteger(data.depth) || data.depth < 0) add(entry.key, 'depth 必须是非负整数');
      if (data.scope === 'dynamic') add(entry.key, '动态条目不能设 depth');
    }
  });
  const historyCount = entries.filter((entry) => entry.data.slot === SLOT_HISTORY).length;
  if (historyCount !== 1) issues.preset.push('会话历史槽位必须且只能出现一次');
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
