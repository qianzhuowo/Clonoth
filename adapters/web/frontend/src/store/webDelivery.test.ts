import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

class FakeWebSocket {
  static last: FakeWebSocket | null = null;
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) { FakeWebSocket.last = this; }
  send() {}
  close() { this.readyState = 3; }
}

function memoryStorage() {
  const data = new Map<string, string>();
  return {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => { data.set(k, String(v)); },
    removeItem: (k: string) => { data.delete(k); },
    clear: () => data.clear(),
  };
}

describe('Web 投递回执（经 store 路由）', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.resetModules();
    vi.stubGlobal('localStorage', memoryStorage());
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost', hash: '' } });
    vi.stubGlobal('WebSocket', FakeWebSocket);
    fetchMock = vi.fn(async () => new Response('{}', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  async function pumpWithConversation() {
    // 与应用入口一致：先加载 pluginsStore（它与 pluginRuntime 互相引用）。
    await import('./pluginsStore');
    const { useChatStore } = await import('./chatStore');
    const { startEventPump } = await import('./eventPump');
    useChatStore.setState({
      conversations: [{ id: 'conv-1', sessionId: 's1', title: 't', updatedAt: new Date().toISOString() }],
      conversationIdsBySession: { s1: 'conv-1' },
      activeConversationId: 'conv-1',
    } as never);
    startEventPump(useChatStore.setState, useChatStore.getState);
    const ws = FakeWebSocket.last!;
    ws.readyState = 1;
    ws.onopen?.();
    return ws;
  }

  const receiptCalls = () => fetchMock.mock.calls.filter(([url]) => String(url).includes('/events'));

  it('出站不带 conversation_key（生产形态）：按路由到的 web 会话上报一次', async () => {
    const ws = await pumpWithConversation();
    // 与生产 seq 7312 同形：payload 只有 source_inbound_seq / task_id / node_id，没有 conversation_key。
    const frame = { seq: 12, session_id: 's1', type: 'outbound_message', ts: '', component: 'shell',
      payload: { text: 'hi', source_inbound_seq: 11, node_id: 'n', task_id: 't1' } };
    ws.onmessage?.({ data: JSON.stringify(frame) });
    ws.onmessage?.({ data: JSON.stringify({ ...frame, replayed: true }) });
    await vi.waitFor(() => expect(receiptCalls()).toHaveLength(1));
    const [url, init] = receiptCalls()[0];
    expect(String(url)).toBe('/v1/sessions/s1/events');
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({
      type: 'delivery_receipt',
      payload: {
        event_seq: 12, task_id: 't1', source_inbound_seq: 11, conversation_key: 'web:conv-1',
        outcome: 'sent', ambiguous: false, attempt: 1, replay_generation: 0,
      },
    });
  });

  it('不属于任何 web 会话的出站不上报', async () => {
    const ws = await pumpWithConversation();
    ws.onmessage?.({ data: JSON.stringify({ seq: 20, session_id: 'other', type: 'outbound_message', ts: '',
      component: 'shell', payload: { text: 'x', conversation_key: 'qq_group:1' } }) });
    await new Promise((r) => setTimeout(r, 0));
    expect(receiptCalls()).toHaveLength(0);
  });
});
