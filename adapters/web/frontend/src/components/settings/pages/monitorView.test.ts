import { describe, expect, it } from 'vitest';

import { deliveryView, describeFileChange, describeKeyChange, flowStatusView, formatDuration, pagerView, timelineLabel } from './monitorView';

describe('monitorView', () => {
  it('maps flow and delivery states to label and tone', () => {
    expect(flowStatusView('dead_letter')).toEqual({ label: '死信', tone: 'bad' });
    expect(flowStatusView('replied').tone).toBe('ok');
    expect(flowStatusView('weird')).toEqual({ label: 'weird', tone: 'muted' });
    expect(flowStatusView('running', false)).toEqual({ label: '状态未完整', tone: 'warn' });
    expect(deliveryView(null)).toBeNull();
    expect(deliveryView('pending')?.label).toBe('等待回执');
    expect(deliveryView('unknown')?.label).toBe('结果不明');
    expect(deliveryView('failed')?.tone).toBe('bad');
    expect(deliveryView('not_applicable')?.label).toBe('不适用');
  });

  it('never shows a secret value and keeps add/remove/update distinct', () => {
    expect(describeKeyChange({ key: 'channels.a.api_key', secret: true })).toBe('channels.a.api_key：已修改');
    expect(describeKeyChange({ key: 'engine.x', op: 'add', new: 1 })).toBe('engine.x：+ 1');
    expect(describeKeyChange({ key: 'engine.y', op: 'remove', old: 'a' })).toBe('engine.y：- a');
    expect(describeKeyChange({ key: 'engine.z', old: 1, new: 2 })).toBe('engine.z：1 → 2');
  });

  it('summarizes text files by line counts and fingerprint', () => {
    expect(describeFileChange({ file: 'tools/a.py', op: 'update', lines_added: 3, lines_removed: 1, sha12: 'abc' }))
      .toBe('修改 tools/a.py +3/-1 行 · abc');
    expect(describeFileChange({ file: 'config/runtime.yaml', op: 'update', changes: [{ key: 'a', old: 1, new: 2 }], changed_keys: 41 }))
      .toBe('修改 config/runtime.yaml（41 项，仅列前 1）');
  });

  it('only says the list ended when the oldest history was reached', () => {
    expect(pagerView(3, null)).toEqual({ more: false, label: '已到最早记录' });
    expect(pagerView(0, 812).more).toBe(true);
    expect(pagerView(5, 812)).toEqual({ more: true, label: '加载更多' });
  });

  it('formats durations and timeline labels', () => {
    expect(formatDuration(null)).toBe('—');
    expect(formatDuration(450)).toBe('450ms');
    expect(formatDuration(4500)).toBe('4.5s');
    expect(timelineLabel({ ts: null, kind: 'receipt', seq: 3, outcome: 'dead_letter' })).toBe('投递回执 · 死信');
  });
});
