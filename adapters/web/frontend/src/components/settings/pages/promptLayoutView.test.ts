import { describe, expect, it } from 'vitest';

import type { PromptTargetSpec } from '../../../api/supervisor/prompts';
import { addToGroup, applyBatch, entryNotes, groupEntries, moveInView, moveWithinGroup, placeSection, rangeKeys } from './promptLayoutView';
import { toDraftEntries, validateDraft, type DraftEntry } from './promptPresetDraft';

const nodeDraft = () => toDraftEntries({
  id: 'p',
  entries: [
    { id: 'main', role: 'system', content: '你是助手' },
    { id: 'now', role: 'system', content: '时间', scope: 'dynamic' },
    { slot: 'section:knowledge_static' },
    { id: 'persona', fragment: 'persona/cat' },
    { slot: 'history' },
    { id: 'remind', role: 'system', content: '提醒', depth: 2 },
    { id: 'jb', role: 'system', content: '尾巴' },
  ],
});

const ids = (entries: DraftEntry[]) => entries.map((e) => e.data.id || e.data.slot);
const keyOf = (entries: DraftEntry[], id: string) => entries.find((e) => (e.data.id || e.data.slot) === id)!.key;
const groupIds = (entries: DraftEntry[]) => Object.fromEntries(groupEntries(entries).map((g) => [g.key, g.keys.map((k) => ids(entries.filter((e) => e.key === k))[0])]));

describe('node groups', () => {
  it('groups by send position: before / history(depth) / dynamic / after', () => {
    const entries = nodeDraft();
    expect(groupIds(entries)).toEqual({
      before: ['main', 'section:knowledge_static', 'persona'],
      history: ['remind'],
      dynamic: ['now'],
      after: ['jb'],
    });
    expect(groupEntries(entries).find((g) => g.key === 'history')!.anchor).toBe(keyOf(entries, 'history'));
  });

  it('moves between before and after, and writes back in group order', () => {
    const entries = nodeDraft();
    const result = moveInView(entries, keyOf(entries, 'jb'), 'before', 0);
    expect(result.blocked).toBe('');
    expect(ids(result.entries)).toEqual(['jb', 'main', 'section:knowledge_static', 'persona', 'history', 'remind', 'now']);
    expect(validateDraft(result.entries)).toEqual({ entries: {}, preset: [] });
  });

  it('keeps group membership tied to entry properties', () => {
    const entries = nodeDraft();
    expect(moveInView(entries, keyOf(entries, 'section:knowledge_static'), 'after', 0).blocked).toMatch('section');
    expect(moveInView(entries, keyOf(entries, 'now'), 'before', 0).blocked).toMatch('动态');
    expect(moveInView(entries, keyOf(entries, 'main'), 'dynamic', 0).blocked).toMatch('动态');
    expect(moveInView(entries, keyOf(entries, 'main'), 'history', 0).blocked).toMatch('depth');
    expect(moveInView(entries, keyOf(entries, 'remind'), 'after', 0).blocked).toMatch('会话历史');
    expect(moveInView(entries, keyOf(entries, 'history'), 'before', 0).blocked).toMatch('固定');
  });

  it('lets a misplaced section be dragged back before history', () => {
    const entries = toDraftEntries({ entries: [{ slot: 'history' }, { slot: 'section:x' }] });
    expect(validateDraft(entries).entries[entries[1].key]).toContain('section 槽位只能放在会话历史之前');
    const result = moveInView(entries, entries[1].key, 'before', 0);
    expect(ids(result.entries)).toEqual(['section:x', 'history']);
  });

  it('keyboard moves stay within the group', () => {
    const entries = nodeDraft();
    const down = moveWithinGroup(entries, keyOf(entries, 'main'), 1);
    expect(groupIds(down).before).toEqual(['section:knowledge_static', 'main', 'persona']);
    expect(moveWithinGroup(entries, keyOf(entries, 'persona'), 1)).toBe(entries);
    expect(moveWithinGroup(entries, keyOf(entries, 'jb'), -1)).toBe(entries);
  });

  it('adds entries shaped by the group', () => {
    const entries = nodeDraft();
    const dyn = addToGroup(entries, 'dynamic');
    expect(dyn.entries.find((e) => e.key === dyn.key)!.data).toMatchObject({ scope: 'dynamic', role: 'system' });
    const hist = addToGroup(entries, 'history');
    expect(groupIds(hist.entries).history).toHaveLength(2);
    const before = addToGroup(entries, 'before');
    expect(ids(before.entries).indexOf(before.entries.find((e) => e.key === before.key)!.data.id)).toBe(3);
    expect(validateDraft(before.entries)).toEqual({ entries: {}, preset: [] });
  });

  it('places an unplaced section at the end of the before group', () => {
    const placed = placeSection(nodeDraft(), 'skills');
    expect(groupIds(placed).before).toEqual(['main', 'section:knowledge_static', 'persona', 'section:skills']);
  });

  it('notes depth that has no effect before history', () => {
    const entries = toDraftEntries({ entries: [{ id: 'a', content: 'x', depth: 1 }, { slot: 'history' }] });
    expect(entryNotes(entries)[entries[0].key]).toHaveLength(1);
  });
});

describe('selection and batch', () => {
  it('range-selects in visual order', () => {
    expect(rangeKeys(['a', 'b', 'c', 'd'], 'c', 'a')).toEqual(['a', 'b', 'c']);
  });

  it('skips slots that cannot be disabled or deleted', () => {
    const entries = nodeDraft();
    const keys = new Set([keyOf(entries, 'main'), keyOf(entries, 'history'), keyOf(entries, 'section:knowledge_static')]);
    const off = applyBatch(entries, keys, 'disable');
    expect(off.skipped).toBe(2);
    expect(off.entries.find((e) => e.data.id === 'main')!.data.enabled).toBe(false);
    const del = applyBatch(entries, keys, 'delete');
    expect(ids(del.entries)).not.toContain('main');
    expect(ids(del.entries)).toContain('history');
    expect(ids(del.entries)).not.toContain('section:knowledge_static');
    const dup = applyBatch(entries, new Set([keyOf(entries, 'main')]), 'duplicate');
    expect(ids(dup.entries).slice(0, 2)).toEqual(['main', 'main_1']);
    expect(validateDraft(dup.entries)).toEqual({ entries: {}, preset: [] });
  });
});

describe('plugin target groups', () => {
  const target: PromptTargetSpec = {
    label: '绘图规划', ordered_slots: true, roles: ['system', 'user', 'assistant'], scopes: ['static'], implicit: [],
    preset_fields: [], sections: [], dynamic_sections: [],
    entry: { id_pattern: '^[A-Za-z0-9_-]{1,64}$', fields: [], rules: [] },
    slots: [
      { slot: 'draw.stage.setup', label: '角色与工具', required: true, max: 1, parts: [] },
      { slot: 'draw.approval', label: '提交确认', required: true, max: 1, parts: [] },
    ],
  };
  const draft = () => toDraftEntries({
    target: 'draw.planner',
    entries: [{ slot: 'draw.stage.setup' }, { id: 'note', role: 'user', content: '提醒' }, { slot: 'draw.approval' }],
  });

  it('splits at slots; custom messages move across stages, slots stay put', () => {
    const entries = draft();
    const groups = groupEntries(entries, target);
    expect(groups.map((g) => g.label)).toEqual(['开头', '角色与工具', '提交确认']);
    const moved = moveInView(entries, entries[1].key, groups[2].key, 0, target);
    expect(ids(moved.entries)).toEqual(['draw.stage.setup', 'draw.approval', 'note']);
    expect(validateDraft(moved.entries, target).preset).toEqual([]);
    expect(moveInView(entries, entries[2].key, groups[0].key, 0, target).blocked).not.toBe('');
  });
});
