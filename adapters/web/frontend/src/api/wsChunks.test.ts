import { afterEach, describe, expect, it, vi } from 'vitest';

import { EventChunkAssembler, type EventChunkFrame } from './wsChunks';

function toBase64(bytes: Uint8Array): string {
  let binary = '';
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary);
}

/** 按服务端规则切片：UTF-8 字节每 32 KiB 一段。 */
function chunk(event: unknown, id = 'c1', size = 32 * 1024): EventChunkFrame[] {
  const bytes = new TextEncoder().encode(JSON.stringify(event));
  const count = Math.ceil(bytes.length / size);
  return Array.from({ length: count }, (_, index) => ({
    type: 'event_chunk' as const,
    id,
    index,
    count,
    bytes: bytes.length,
    data: toBase64(bytes.slice(index * size, (index + 1) * size)),
  }));
}

describe('EventChunkAssembler', () => {
  it('200 KiB 多字节事件分片后逐字节还原', () => {
    const event = { seq: 7, type: 'tool_call_end', payload: { result: '汉字🙂'.repeat(40_000) } };
    const frames = chunk(event);
    expect(frames.length).toBeGreaterThan(1);
    const assembler = new EventChunkAssembler();
    const results = frames.map((f) => assembler.add(f));
    expect(results.slice(0, -1).every((r) => r === null)).toBe(true);
    expect(results[results.length - 1]).toEqual(event);
  });

  it('乱序或中途换组时丢弃，下一组仍可重组', () => {
    const assembler = new EventChunkAssembler();
    const first = chunk({ seq: 1, pad: 'a'.repeat(100_000) }, 'a');
    const second = chunk({ seq: 2, pad: 'b'.repeat(100_000) }, 'b');
    expect(assembler.add(first[0])).toBeNull();
    expect(assembler.add(first[2])).toBeNull(); // 跳过 index 1
    expect(assembler.add(first[1])).toBeNull();
    let last: unknown = null;
    for (const f of second) last = assembler.add(f);
    expect(last).toEqual({ seq: 2, pad: 'b'.repeat(100_000) });
  });

  it('超过 8 MiB 的分片组被拒绝', () => {
    const assembler = new EventChunkAssembler();
    expect(assembler.add({ type: 'event_chunk', id: 'x', index: 0, count: 1, bytes: 9 * 1024 * 1024, data: '' })).toBeNull();
  });
});

class FakeWebSocket {
  static last: FakeWebSocket | null = null;
  readyState = 0;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) { FakeWebSocket.last = this; }
  send(data: string) { this.sent.push(data); }
  close() { this.readyState = 3; this.onclose?.(); }
}

describe('connectGlobalWS', () => {
  afterEach(async () => {
    const { disconnectGlobalWS } = await import('./supervisorClient');
    disconnectGlobalWS();
    vi.unstubAllGlobals();
  });

  async function open(onEvent: (e: unknown) => void, onResync: () => void) {
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
    vi.stubGlobal('WebSocket', FakeWebSocket);
    const { connectGlobalWS } = await import('./supervisorClient');
    connectGlobalWS(onEvent, undefined, undefined, onResync);
    const ws = FakeWebSocket.last!;
    ws.readyState = 1;
    ws.onopen?.();
    return ws;
  }

  it('重组分片；重连首帧带已收最大 seq，补发事件与实时事件走同一条 onEvent', async () => {
    const events: unknown[] = [];
    const onResync = vi.fn();
    let ws = await open((e) => events.push(e), onResync);
    expect(JSON.parse(ws.sent[0])).toEqual({ last_seq: 0 });

    const big = { seq: 3, session_id: 's', type: 'outbound_message', payload: { text: 'x'.repeat(70_000) } };
    for (const f of chunk(big)) ws.onmessage?.({ data: JSON.stringify(f) });
    expect(events).toEqual([big]);
    // 积压溢出：保留游标，重连后由补发找回，不重新拉取。
    ws.onmessage?.({ data: JSON.stringify({ type: 'stream_gap', reason: 'subscriber_overflow', latest_seq: 9 }) });
    ws.close();

    ws = await open((e) => events.push(e), onResync);
    expect(JSON.parse(ws.sent[0])).toEqual({ last_seq: 3 });
    const replayed = { seq: 4, session_id: 's', type: 'outbound_message', payload: {}, replayed: true };
    ws.onmessage?.({ data: JSON.stringify(replayed) });
    expect(events).toEqual([big, replayed]);
    expect(onResync).not.toHaveBeenCalled();
  });

  it('历史已过期：游标对齐服务端 seq，重连后重新拉取一次', async () => {
    const onResync = vi.fn();
    let ws = await open(() => {}, onResync);
    ws.onmessage?.({ data: JSON.stringify({ seq: 50, session_id: 's', type: 'x', payload: {} }) });
    ws.onmessage?.({ data: JSON.stringify({ type: 'stream_gap', reason: 'history_expired', earliest_seq: 9, latest_seq: 7 }) });
    ws.close();
    expect(onResync).not.toHaveBeenCalled();

    ws = await open(() => {}, onResync);
    expect(JSON.parse(ws.sent[0])).toEqual({ last_seq: 7 });
    expect(onResync).toHaveBeenCalledTimes(1);
    ws.close();
    ws = await open(() => {}, onResync);
    expect(onResync).toHaveBeenCalledTimes(1);
  });

  it('还没有游标就断线：重连后重新拉取', async () => {
    const onResync = vi.fn();
    let ws = await open(() => {}, onResync);
    ws.close();
    ws = await open(() => {}, onResync);
    expect(JSON.parse(ws.sent[0])).toEqual({ last_seq: 0 });
    expect(onResync).toHaveBeenCalledTimes(1);
  });

  it('event_too_large：不下发占位，游标前移并立即重新拉取', async () => {
    const events: unknown[] = [];
    const onResync = vi.fn();
    let ws = await open((e) => events.push(e), onResync);
    ws.onmessage?.({ data: JSON.stringify({ type: 'event_too_large', seq: 12, session_id: 's', event_type: 'tool_call_end', bytes: 9 << 20 }) });
    expect(events).toEqual([]);
    expect(onResync).toHaveBeenCalledTimes(1);
    expect(onResync).toHaveBeenCalledWith({ sessionId: 's' });
    ws.close();
    ws = await open(() => {}, onResync);
    expect(JSON.parse(ws.sent[0])).toEqual({ last_seq: 12 });
  });
});
