import { describe, expect, it } from 'vitest';

import type { PreviewSegment } from '../../../api/supervisor/prompts';
import {
  canToggle, moveEntry, segmentEntryKey, segmentTone, splitMessageBySegments, toDraftEntries, toggleEntry, validateDraft,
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
