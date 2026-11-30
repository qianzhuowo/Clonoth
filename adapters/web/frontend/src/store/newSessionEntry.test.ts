import { afterEach, describe, expect, it, vi } from 'vitest';

class FakeWebSocket {
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) {}
  send() {}
  close() { this.readyState = 3; }
}

function memoryStorage(initial: Record<string, string> = {}) {
  const data = new Map<string, string>(Object.entries(initial));
  return {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => { data.set(k, String(v)); },
    removeItem: (k: string) => { data.delete(k); },
    clear: () => data.clear(),
  };
}

// 与生产拓扑同形：cmd_reviewer 是 shell_orchestrator 的委派子节点，按字母序排第一。
const NODES = [
  { id: 'bootstrap.cmd_reviewer', type: 'ai' },
  { id: 'bootstrap.shell_orchestrator', type: 'ai', delegate_targets: ['bootstrap.cmd_reviewer'] },
  { id: 'qq.orchestrator', type: 'ai', delegate_targets: ['bootstrap.cmd_reviewer'] },
];

describe('新会话的入口节点', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  async function setup(stored: Record<string, string> = {}) {
    vi.resetModules();
    vi.stubGlobal('localStorage', memoryStorage(stored));
    vi.stubGlobal('window', { innerWidth: 1280, location: { protocol: 'http:', host: 'localhost', hash: '' }, history: { replaceState: () => {} } });
    vi.stubGlobal('WebSocket', FakeWebSocket);
    let nextSession = 0;
    fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/inbound')) {
        nextSession += 1;
        return new Response(JSON.stringify({ session_id: `s-${nextSession}`, inbound_seq: nextSession, accepted: true }), { status: 200 });
      }
      if (String(url).includes('/v1/sessions?')) return new Response('[]', { status: 200 });
      return new Response('{}', { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);
    await import('./pluginsStore');
    const { useSettingsStore } = await import('./settingsStore');
    const { useChatStore } = await import('./chatStore');
    useSettingsStore.getState().setAvailableNodes(NODES as never);
    return { settings: useSettingsStore, chat: useChatStore };
  }

  const inboundBodies = () => fetchMock.mock.calls
    .filter(([url]) => String(url).endsWith('/inbound'))
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)));

  afterEach(async () => {
    const { stopEventPump } = await import('./eventPump');
    stopEventPump();
    vi.unstubAllGlobals();
  });

  it('看过委派子会话、本地还存着子节点旧值时，新会话不以子节点为入口', async () => {
    const { settings, chat } = await setup({ clonoth_entry_node: 'bootstrap.cmd_reviewer' });
    // 查看子会话：Header 把该子会话的节点写进 store。
    chat.setState({ viewingChildSessionId: 'child-1', viewingChildConversationKey: 'child-1' } as never);
    settings.getState().setSessionNode('child-1', 'bootstrap.cmd_reviewer', false, 'bootstrap.shell_orchestrator');
    // 离开子会话，新建对话并发消息。
    chat.getState().exitChildSession();
    chat.getState().createConversation();
    await chat.getState().sendMessage('just test');

    const [body] = inboundBodies();
    expect(body.text).toBe('just test');
    expect(body.session_id).toBeUndefined();
    expect(body.entry_node_id).toBeUndefined();
  });

  it('欢迎页选的入口只用于建会话的那一条；之后发往该会话不再指定入口', async () => {
    const { settings, chat } = await setup({ clonoth_entry_node: 'bootstrap.shell_orchestrator' });
    chat.getState().createConversation();
    settings.getState().setPendingEntryNodeId('qq.orchestrator');
    await chat.getState().sendMessage('first');
    expect(settings.getState().pendingEntryNodeId).toBe('');
    await vi.waitFor(() => expect(chat.getState().conversations[0]?.sessionId).toBe('s-1'));
    await chat.getState().sendMessage('second');

    const bodies = inboundBodies();
    expect(bodies.map((b) => b.entry_node_id)).toEqual(['qq.orchestrator', undefined]);
  });
});
