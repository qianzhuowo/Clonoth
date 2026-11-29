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
  afterEach(() => { vi.unstubAllGlobals(); });

  it('首帧发 last_seq:0，重组分片，stream_gap 不下发并在关闭时走重连回调', async () => {
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost' } });
    vi.stubGlobal('WebSocket', FakeWebSocket);
    const { connectGlobalWS } = await import('./supervisorClient');
    const events: unknown[] = [];
    const onDisconnect = vi.fn();
    connectGlobalWS((e) => events.push(e), undefined, onDisconnect);
    const ws = FakeWebSocket.last!;
    ws.readyState = 1;
    ws.onopen?.();
    expect(JSON.parse(ws.sent[0])).toEqual({ last_seq: 0 });

    const big = { seq: 3, session_id: 's', type: 'outbound_message', payload: { text: 'x'.repeat(70_000) } };
    for (const f of chunk(big)) ws.onmessage?.({ data: JSON.stringify(f) });
    ws.onmessage?.({ data: JSON.stringify({ type: 'stream_gap', reason: 'subscriber_overflow', latest_seq: 9 }) });
    expect(events).toEqual([big]);

    ws.close(); // 服务端发完 stream_gap 后以 4010 关闭
    expect(onDisconnect).toHaveBeenCalledTimes(1);
  });
});
