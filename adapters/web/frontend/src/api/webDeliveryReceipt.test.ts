import { describe, expect, it, vi } from 'vitest';

import { RETRY_DELAYS_MS, postWithRetry, type WebReceipt } from './webDeliveryReceipt';

const receipt: WebReceipt = { sessionId: 's1', payload: { event_seq: 1 } };
const noSleep = vi.fn(async () => {});

describe('postWithRetry', () => {
  it('临时性失败（5xx、网络错误）按间隔重试，成功一次即停', async () => {
    const post = vi.fn()
      .mockResolvedValueOnce(new Response('', { status: 503 }))
      .mockRejectedValueOnce(new TypeError('network'))
      .mockResolvedValueOnce(new Response('{}', { status: 200 }));
    expect(await postWithRetry(receipt, post, noSleep)).toBe(true);
    expect(post).toHaveBeenCalledTimes(3);
  });

  it('次数有上限；会话不存在等确定性失败不重试', async () => {
    const failing = vi.fn(async () => new Response('', { status: 502 }));
    expect(await postWithRetry(receipt, failing, noSleep)).toBe(false);
    expect(failing).toHaveBeenCalledTimes(RETRY_DELAYS_MS.length + 1);
    const missing = vi.fn(async () => new Response('', { status: 404 }));
    expect(await postWithRetry(receipt, missing, noSleep)).toBe(false);
    expect(missing).toHaveBeenCalledTimes(1);
  });
});
