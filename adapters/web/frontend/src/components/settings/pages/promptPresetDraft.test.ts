import { describe, expect, it } from 'vitest';

import type { PreviewSegment, PromptTargetSpec } from '../../../api/supervisor/prompts';
import {
  canDelete, canToggle, moveEntry, segmentEntryKey, segmentTone, splitMessageBySegments, toDraftEntries, toggleEntry, validateDraft,
} from './promptPresetDraft';

const draft = () => toDraftEntries({
  id: 'p',
  entries: [
    { id: 'main', role: 'system', content: '你是助手' },
    { slot: 'section:knowledge_static' },
    { id: 'persona', fragment: 'persona/cat' },
    { slot: 'history' },
    { id: 'tail', role: 'user', content: '尾巴', depth: 1 },
  ],
});

describe('moveEntry', () => {
  it('moves text entries freely', () => {
    const entries = draft();
    const moved = moveEntry(entries, 4, 0);
    expect(moved.map((e) => e.data.id || e.data.slot)).toEqual(['tail', 'main', 'section:knowledge_static', 'persona', 'history']);
  });

  it('refuses to put a section slot after history', () => {
    const entries = draft();
    expect(moveEntry(entries, 1, 4)).toBe(entries);
    expect(moveEntry(entries, 3, 0)).toBe(entries);
  });
});

describe('toggle', () => {
  it('slots cannot be disabled; text entries flip', () => {
    const entries = draft();
    expect(canToggle(entries[3].data)).toBe(false);
    expect(toggleEntry(entries, entries[3].key)[3].data.enabled).toBeUndefined();
    expect(toggleEntry(entries, entries[0].key)[0].data.enabled).toBe(false);
  });
});

describe('validateDraft', () => {
  it('accepts a valid preset', () => {
    const issues = validateDraft(draft());
    expect(issues.preset).toEqual([]);
    expect(issues.entries).toEqual({});
  });

  it('flags duplicate ids, content/fragment conflicts, bad depth and missing history', () => {
    const entries = draft();
    entries[2].data = { id: 'main', content: 'x', fragment: 'a' };
    entries[4].data = { id: 'tail', scope: 'dynamic', depth: 2, content: 'y' };
    const issues = validateDraft(entries.filter((e) => e.data.slot !== 'history'));
    expect(issues.preset).toHaveLength(1);
    expect(issues.entries[entries[0].key]).toEqual(['id main 重复']);
    expect(issues.entries[entries[2].key]).toEqual(['id main 重复', '内容与片段必须二选一']);
    expect(issues.entries[entries[4].key]).toEqual(['动态条目不能设 depth']);
  });
});

describe('segments', () => {
  const seg = (kind: string, ref: Record<string, unknown>, range: [number, number] | null = null): PreviewSegment =>
    ({ kind, label: '', owner: '', ref, message_index: 0, range });

  it('maps segments back to draft entries', () => {
    const entries = draft();
    expect(segmentEntryKey(seg('preset_entry', { entry_id: 'main' }), entries)).toBe(entries[0].key);
    expect(segmentEntryKey(seg('fragment', { entry_id: 'persona', fragment: 'persona/cat' }), entries)).toBe(entries[2].key);
    expect(segmentEntryKey(seg('slot_section', { section: 'knowledge_static' }), entries)).toBe(entries[1].key);
    expect(segmentEntryKey(seg('history', {}), entries)).toBe(entries[3].key);
    expect(segmentEntryKey(seg('runtime', {}), entries)).toBe('');
  });

  it('colors by kind using only duties variables', () => {
    expect(segmentTone('fragment').color).toBe('--duties-success');
    expect(segmentTone('whatever').color.startsWith('--duties-')).toBe(true);
  });

  it('splits message text by ranges and keeps gaps', () => {
    const parts = splitMessageBySegments('AAA\nBBB', [seg('fragment', {}, [4, 7]), seg('preset_entry', {}, [0, 3])]);
    expect(parts.map((p) => [p.text, p.segment?.kind || null])).toEqual([['AAA', 'preset_entry'], ['\n', null], ['BBB', 'fragment']]);
  });
});

describe('plugin target (draw.planner)', () => {
  const target: PromptTargetSpec = {
    label: '绘图规划', ordered_slots: true, roles: ['system', 'user', 'assistant'], scopes: ['static'], implicit: [],
    preset_fields: [], sections: [], dynamic_sections: [],
    entry: { id_pattern: '^[A-Za-z0-9_-]{1,64}$', fields: [], rules: [] },
    slots: [
      { slot: 'draw.stage.setup', label: '角色与工具', required: true, max: 1, parts: [{ key: 'opening', label: '开场', default: 'novelai/top-system', optional: true }] },
      { slot: 'draw.stage.materials', label: '知识材料', required: true, max: 1, parts: [{ key: 'content', label: '内容模板', default: 'novelai/content', optional: false }] },
      { slot: 'draw.approval', label: '提交确认', required: true, max: 1, parts: [] },
    ],
  };
  const drawDraft = () => toDraftEntries({
    id: 'draw.novelai_planner', target: 'draw.planner',
    entries: [
      { slot: 'draw.stage.setup', fragments: { opening: 'novelai/top-system' } },
      { id: 'note', role: 'user', content: '提醒' },
      { slot: 'draw.stage.materials', fragments: { content: 'novelai/content' } },
      { slot: 'draw.approval' },
    ],
  });

  it('accepts the template and keeps fixed slots fixed', () => {
    const entries = drawDraft();
    expect(validateDraft(entries, target)).toEqual({ entries: {}, preset: [] });
    expect(canToggle(entries[0].data, target)).toBe(false);
    expect(canDelete(entries[0].data, target)).toBe(false);
    expect(canDelete(entries[1].data, target)).toBe(true);
    expect(moveEntry(entries, 2, 0, target)).toBe(entries);           // 槽位相对顺序固定
    expect(moveEntry(entries, 1, 3, target)).not.toBe(entries);       // 自定义消息可移到提交确认之后
  });

  it('flags parts, missing slots and history-only fields', () => {
    const entries = drawDraft();
    entries[0].data = { slot: 'draw.stage.setup', fragments: { opening: null, bogus: 'x' } };
    entries[1].data = { id: 'note', role: 'user', content: 'x', depth: 1 };
    entries[2].data = { slot: 'draw.stage.materials', fragments: { content: null } };
    const issues = validateDraft(entries.slice(0, 3), target);
    expect(issues.entries[entries[0].key]).toEqual(['没有片段位 bogus']);
    expect(issues.entries[entries[1].key]).toEqual(['这类预设没有会话历史，不能设 depth']);
    expect(issues.entries[entries[2].key]).toEqual(['内容模板 不能停用']);
    expect(issues.preset).toEqual(['缺少槽位「提交确认」']);
  });

  it('maps fragment segments to the slot that references them', () => {
    const entries = drawDraft();
    const seg: PreviewSegment = { kind: 'fragment', label: '', owner: 'draw', ref: { fragment: 'novelai/content' }, message_index: 3, range: null };
    expect(segmentEntryKey(seg, entries)).toBe(entries[2].key);
  });
});
