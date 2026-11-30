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
  close() { this.readyState = 3; this.onclose?.(); }
  receive(frame: unknown) { this.onmessage?.({ data: JSON.stringify(frame) }); }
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

const session = (id: string, key: string, updatedAt: string) => ({
  session_id: id, conversation_key: key, channel: 'web', created_at: updatedAt, updated_at: updatedAt,
});

describe('eventPump', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  let serverSessions: unknown[];

  beforeEach(() => {
    vi.resetModules();
    serverSessions = [];
    vi.stubGlobal('localStorage', memoryStorage());
    vi.stubGlobal('window', { location: { protocol: 'http:', host: 'localhost', hash: '' }, history: { replaceState: () => {} } });
    vi.stubGlobal('WebSocket', FakeWebSocket);
    fetchMock = vi.fn(async (url: string) => {
      if (url.startsWith('/v1/sessions?')) return new Response(JSON.stringify(serverSessions), { status: 200 });
      if (url.endsWith('/events')) return new Response('{}', { status: 200 });
      return new Response('{}', { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(async () => {
    const { stopEventPump } = await import('./eventPump');
    stopEventPump();
    vi.unstubAllGlobals();
  });

  async function startPump() {
    // 与应用入口一致：先加载 pluginsStore（它与 pluginRuntime 互相引用）。
    await import('./pluginsStore');
    const { useChatStore } = await import('./chatStore');
    const { startEventPump } = await import('./eventPump');
    useChatStore.setState({
      conversations: [{ id: 'conv-1', sessionId: 's1', title: '我的标题', updatedAt: '2026-11-30T00:00:00Z' }],
      conversationIdsBySession: { s1: 'conv-1' },
      activeConversationId: 'conv-1',
    } as never);
    const open = () => {
      startEventPump(useChatStore.setState, useChatStore.getState);
      const ws = FakeWebSocket.last!;
      ws.readyState = 1;
      ws.onopen?.();
      return ws;
    };
    return { store: useChatStore, ws: open(), reconnect: open };
  }

  const calls = (part: string) => fetchMock.mock.calls.filter(([url]) => String(url).includes(part));

  it('出站不带 conversation_key（生产形态）：按路由到的 web 会话上报一次回执', async () => {
    const { ws } = await startPump();
    // 与生产 seq 7312 同形：payload 只有 source_inbound_seq / task_id / node_id，没有 conversation_key。
    const frame = { seq: 12, session_id: 's1', type: 'outbound_message', ts: '', component: 'shell',
      payload: { text: 'hi', source_inbound_seq: 11, node_id: 'n', task_id: 't1' } };
    ws.receive(frame);
    ws.receive({ ...frame, replayed: true });
    await vi.waitFor(() => expect(calls('/events')).toHaveLength(1));
    const [url, init] = calls('/events')[0];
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
    const { ws } = await startPump();
    ws.receive({ seq: 20, session_id: 'other', type: 'outbound_message', ts: '', component: 'shell',
      payload: { text: 'x', conversation_key: 'qq_group:1' } });
    await new Promise((r) => setTimeout(r, 0));
    expect(calls('/events')).toHaveLength(0);
  });

  it('history_expired 重连后刷新会话列表：新会话出现，已有标题与本地未发送会话保留', async () => {
    const { store, ws, reconnect } = await startPump();
    store.setState((s) => ({ conversations: [...s.conversations,
      { id: 'conv-local', sessionId: '', title: '新对话', updatedAt: '2026-11-29T00:00:00Z' }] }));
    serverSessions = [
      session('s1', 'web:conv-1', '2026-11-30T01:00:00Z'),
      session('s2', 'web:conv-2', '2026-11-30T02:00:00Z'),
    ];
    ws.receive({ seq: 50, session_id: 'other', type: 'x', payload: {} });
    ws.receive({ type: 'stream_gap', reason: 'history_expired', earliest_seq: 60, latest_seq: 70 });
    ws.close();
    reconnect();
    await vi.waitFor(() => expect(store.getState().conversations.map((c) => c.id).sort()).toEqual(['conv-1', 'conv-2', 'conv-local']));
    expect(store.getState().conversations.find((c) => c.id === 'conv-1')?.title).toBe('我的标题');
    expect(store.getState().conversationIdsBySession.s2).toBe('conv-2');
  });

  it('event_too_large 属于其他会话：只标记该会话，不重载当前会话；属于当前会话或归属不明：重载当前会话', async () => {
    const { store, ws } = await startPump();
    store.setState((s) => ({
      conversations: [...s.conversations, { id: 'conv-2', sessionId: 's2', title: 'b', updatedAt: '2026-11-29T00:00:00Z' }],
      conversationIdsBySession: { ...s.conversationIdsBySession, s2: 'conv-2' },
    }));
    const tooLarge = (seq: number, sessionId: string) =>
      ({ type: 'event_too_large', seq, session_id: sessionId, event_type: 'tool_call_end', bytes: 9 << 20 });

    ws.receive(tooLarge(30, 's2'));
    await new Promise((r) => setTimeout(r, 0));
    expect(store.getState().staleConversationIds).toEqual({ 'conv-2': true });
    expect(calls('/history')).toHaveLength(0);

    ws.receive(tooLarge(31, 's1'));
    await vi.waitFor(() => expect(calls('/sessions/s1/history')).toHaveLength(1));
    ws.receive(tooLarge(32, ''));
    await vi.waitFor(() => expect(calls('/sessions/s1/history')).toHaveLength(2));
    expect(calls('/v1/sessions?')).toHaveLength(0);  // 单事件补拉不刷新会话列表

    // 切换到被标记的会话：即使它在生成中且已有消息，也重新拉取历史。
    store.setState((s) => ({
      generatingBySession: { ...s.generatingBySession, s2: true },
      messageOrderByConversation: { ...s.messageOrderByConversation, 'conv-2': ['m1'] },
    }) as never);
    store.getState().selectConversation('conv-2');
    await vi.waitFor(() => expect(calls('/sessions/s2/history')).toHaveLength(1));
    expect(store.getState().staleConversationIds).toEqual({});
  });
});
