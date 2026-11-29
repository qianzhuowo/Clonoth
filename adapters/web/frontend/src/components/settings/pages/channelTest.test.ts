import { describe, expect, it } from 'vitest';

import type { ChannelTestResult } from '../../../api/supervisorClient';
import { describeChannelTest } from './channelTest';

const base: ChannelTestResult = {
  ok: true, channel: 'main', type: 'openai', model: 'm1', stream: false, elapsed_ms: 820, status_code: 200,
};

describe('describeChannelTest', () => {
  it('shows elapsed time and the reply on success', () => {
    expect(describeChannelTest({ ...base, reply: 'pong' })).toEqual({ ok: true, badge: '可用 · 820ms', detail: '回复：pong' });
    expect(describeChannelTest({ ...base, elapsed_ms: 2345 }).badge).toBe('可用 · 2.3s');
  });

  it('names the failure kind and status code', () => {
    const view = describeChannelTest({ ...base, ok: false, status_code: 401, failure_kind: 'auth', error: 'invalid key' });
    expect(view).toEqual({ ok: false, badge: '失败 · 鉴权失败（auth） · 401', detail: 'invalid key' });
  });

  it('keeps unknown kinds and omits a missing status', () => {
    const view = describeChannelTest({ ...base, ok: false, status_code: null, failure_kind: 'weird', error: 'x'.repeat(300) });
    expect(view.badge).toBe('失败 · weird');
    expect(view.detail).toHaveLength(200);
  });
});
