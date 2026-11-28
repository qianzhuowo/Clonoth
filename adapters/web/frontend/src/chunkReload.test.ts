import { describe, expect, it } from 'vitest';

import { CHUNK_RELOAD_KEY, CHUNK_RELOAD_WINDOW_MS, handleStaleChunk, shouldReloadForStaleChunk } from './chunkReload';

function memoryStorage(initial: Record<string, string> = {}) {
  const data = { ...initial };
  return {
    data,
    getItem: (key: string) => (key in data ? data[key] : null),
    setItem: (key: string, value: string) => { data[key] = value; },
  };
}

describe('shouldReloadForStaleChunk', () => {
  it('从未刷新过或记录无效时允许刷新', () => {
    expect(shouldReloadForStaleChunk(null, 1000)).toBe(true);
    expect(shouldReloadForStaleChunk('garbage', 1000)).toBe(true);
  });

  it('窗口期内不再刷新，过了窗口期允许', () => {
    expect(shouldReloadForStaleChunk('1000', 1000 + CHUNK_RELOAD_WINDOW_MS - 1)).toBe(false);
    expect(shouldReloadForStaleChunk('1000', 1000 + CHUNK_RELOAD_WINDOW_MS)).toBe(true);
  });

  it('时钟回拨不会永久卡住', () => {
    expect(shouldReloadForStaleChunk('5000', 1000)).toBe(true);
  });
});

describe('handleStaleChunk', () => {
  it('第一次失败刷新并记下时间，紧接着的第二次失败不再刷新', () => {
    const storage = memoryStorage();
    let reloads = 0;
    const env = { storage, now: () => 10_000, reload: () => { reloads += 1; } };
    expect(handleStaleChunk(env)).toBe(true);
    expect(storage.data[CHUNK_RELOAD_KEY]).toBe('10000');
    expect(handleStaleChunk(env)).toBe(false);
    expect(reloads).toBe(1);
  });

  it('存储写不进去时不自动刷新（无法防循环）', () => {
    let reloads = 0;
    const storage = { getItem: () => null, setItem: () => { throw new Error('quota'); } };
    expect(handleStaleChunk({ storage, now: () => 1, reload: () => { reloads += 1; } })).toBe(false);
    expect(reloads).toBe(0);
  });
});
