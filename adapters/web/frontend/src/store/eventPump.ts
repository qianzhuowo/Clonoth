// ── Global WebSocket Event Pump ──────────────────────────────────────────────
// [AutoC 2026-06-16] Extracted from chatStore.ts.
// Why: chatStore.ts mixed the realtime connection loop with UI actions and history
// recovery. How: keep WebSocket connection, reconnect state, and event routing here,
// while delegating approval policy to approvalManager and receiving Zustand set/get
// as parameters. Purpose: this module owns realtime side effects without importing the store singleton or
// creating store dependency cycles.

import { connectGlobalWS, disconnectGlobalWS, getSessionChildren, reportWebDelivery } from '../api';
import { maybeAutoApproveApprovalRequest, resetApprovalState } from './approvalManager';
import type { SupervisorEvent } from '../types/chat';
export { autoApprovedApprovalIds } from './approvalManager';
import { dispatchPluginEvent } from './pluginRuntime';
import { reduceChatEvent } from './eventReducer';
import {
  appendAgentRouteEventLog,
  createReducerEventForChildSession,
  createReducerEventForConversation,
  getChildNodeSessionId,
  getEventPayload,
  isAgentEventRoutedToConversation,
  isConversationGenerating,
  isTerminalTaskEvent,
  maybeUpdateContextUsageFromEvent,
  resolveEventConversationId,
  seedConversationRouteForEvent,
  syncConversationsAfterEvent,
  updateChildNodesByEvent,
  updateGeneratingByEvent,
  updateTaskActivitiesByEvent,
} from './eventRouting';
import {
  _compactedSessionIds,
  getActiveConversation,
  getChildConversationId,
  getConversationKey,
  getStringValue,
  mergeChildNodesFromSessionChildren,
  selectOrderedMessagesFromState,
  sortConversationsByRecency,
} from './chatTypes';
import type { ChatStoreState, StoreGetter, StoreSetter } from './chatTypes';
import {
  loadContextUsageIntoStore,
  loadConversationListIntoStore,
  replayPendingApprovals,
  restoreGeneratingStateFromBackend,
} from './sessionRecovery';
import { loadSessionHistoryIntoStore } from './historyLoader';

let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

function clearReconnectTimer() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// [2026-09-13] /children 兜底轮询：事件驱动之外补齐子节点列表刷新。
// Why: 会话激活期间 /children 只在切换会话/启动/重连时拉取，子节点的创建与
// 终态在页面停留时只能依赖 WS 任务事件，事件丢失时侧边栏长期不同步。
// How: 每 30s 对当前活跃会话拉一次 /children 增量合并（幂等，按 sessionId
// 覆写）。Purpose: 子节点列表在事件遗漏时也能在半分钟内白愈。
let childrenPollTimer: ReturnType<typeof setInterval> | null = null;

function stopChildrenPolling(): void {
  if (childrenPollTimer) {
    clearInterval(childrenPollTimer);
    childrenPollTimer = null;
  }
}

function startChildrenPolling(set: StoreSetter, get: StoreGetter): void {
  stopChildrenPolling();
  childrenPollTimer = setInterval(() => {
    void (async () => {
      const state = get();
      const active = getActiveConversation(state);
      if (!active?.sessionId) return;
      try {
        const children = await getSessionChildren(active.sessionId);
        set((s) => ({
          childNodes: mergeChildNodesFromSessionChildren(s.childNodes, children, active.id),
        }));
      } catch {
        // 后端暂不可达时跳过本轮，下个周期重试
      }
    })();
  }, 30_000);
}

export function stopEventPump(): void {
  // [AutoC 2026-06-16] Stop the realtime connection from one exported function.
  // Why: resetState must close WebSocket without knowing eventPump internals. How:
  // clear the reconnect timer and delegate socket closure to the API client. Purpose:
  // chatStore reset remains small and deterministic.
  clearReconnectTimer();
  stopChildrenPolling();
  disconnectGlobalWS();
}

export function resetEventPumpState(): void {
  // [AutoC 2026-06-16] Reset event-pump-owned and approval-owned state.
  // Why: approval automation moved to approvalManager while reconnect timers remain
  // here. How: clear this module's timer and delegate approval cleanup. Purpose:
  // tests and user logout flows return to the same clean state as before.
  clearReconnectTimer();
  stopChildrenPolling();
  resetApprovalState();
}

export function startEventPump(set: StoreSetter, get: StoreGetter): void {
  // [AutoC 2026-06-16] Start the global WebSocket event pump through injected store
  // accessors. Why: importing the store singleton here would create a cycle. How: all
  // store reads and writes go through set/get supplied by chatStore. Purpose: realtime
  // routing, reconnect recovery, and history reconciliation stay behavior-compatible.
  clearReconnectTimer();
  const currentConnectionStatus = get().connectionStatus;
  if (currentConnectionStatus !== 'open' && currentConnectionStatus !== 'reconnecting') {
    set({ connectionStatus: 'connecting' });
  }
  startChildrenPolling(set, get);

  connectGlobalWS(
    (event) => {
      // [AutoC 2026-08-22] Plugin event tap: every incoming event reaches plugin
      // subscribers before the store reducer runs, regardless of whether the
      // reducer routes it to a conversation. Slot plugins get reactivity without
      // the host re-rendering for them.
      dispatchPluginEvent(event.type, event.payload);

      let shouldReconcileTerminalTask = false;
      let shouldRefreshContextUsage = false;
      // 路由进的顶层会话（代理子节点路由不算）：Web 回执以它为准。
      let deliveredConversationId = '';

      maybeUpdateContextUsageFromEvent(event, get);

      set((state) => {
        const taskActivities = updateTaskActivitiesByEvent(state.taskActivities, event);
        const stateWithTaskActivity = { ...state, taskActivities };
        const conversationId = resolveEventConversationId(stateWithTaskActivity, event);

        if (!conversationId) {
          return { connectionStatus: 'open', taskActivities };
        }

        const payload = getEventPayload(event);
        const isAgentChildRoute = isAgentEventRoutedToConversation(stateWithTaskActivity, payload, conversationId);
        const reducerEvent = createReducerEventForConversation(event, payload, conversationId, isAgentChildRoute);
        const routedState = seedConversationRouteForEvent(stateWithTaskActivity, event, conversationId);
        const childNodes = updateChildNodesByEvent(routedState, event, conversationId);

        if (isAgentChildRoute) {
          const childSessionId = getChildNodeSessionId(event, payload);
          let nextState = appendAgentRouteEventLog({ ...routedState, childNodes }, event, conversationId);
          const viewChild = state.viewingChildSessionId;
          const childMatch = viewChild && (
            childSessionId === viewChild
            || event.session_id === viewChild
            || getStringValue(payload.parent_session_id) === viewChild
          );
          const effectiveChildId = childSessionId || viewChild;
          if (effectiveChildId && childMatch) {
            const childConversationId = getChildConversationId(effectiveChildId);
            const childEvent = createReducerEventForChildSession(event, payload, effectiveChildId);
            const reducedChildState = reduceChatEvent(nextState, childEvent);
            nextState = {
              ...(reducedChildState as ChatStoreState),
              conversationIdsBySession: nextState.conversationIdsBySession,
              childSessionMessages: {
                ...nextState.childSessionMessages,
                [effectiveChildId]: selectOrderedMessagesFromState(reducedChildState, childConversationId),
              },
            };
          }
          return {
            ...nextState,
            taskActivities,
            connectionStatus: 'open' as const,
          };
        }

        if (event.type === 'task_completed') {
          const completedNodeId = getStringValue((event.payload as Record<string, unknown>)?.node_id);
          if (completedNodeId === 'system.compactor') {
            _compactedSessionIds.add(event.session_id);
            shouldRefreshContextUsage = true;
          }
        }

        const reducedState = reduceChatEvent(routedState, reducerEvent);
        deliveredConversationId = conversationId;
        const conversations = syncConversationsAfterEvent(state.conversations, reducedState, reducerEvent, conversationId);
        const { generatingBySession, activeTaskBySession } = updateGeneratingByEvent({ ...state, conversations }, reducerEvent, conversationId);
        const isGenerating = isConversationGenerating(
          conversations,
          state.activeConversationId,
          generatingBySession,
          state.isGenerating,
          state.viewingChildSessionId,
        );

        if (isTerminalTaskEvent(event)) {
          shouldReconcileTerminalTask = true;
        }

        let childSessionMessages = state.childSessionMessages;
        const viewingChild = state.viewingChildSessionId;
        if (viewingChild && conversationId === getChildConversationId(viewingChild)) {
          childSessionMessages = {
            ...childSessionMessages,
            [viewingChild]: selectOrderedMessagesFromState(reducedState, conversationId),
          };
        }

        return {
          ...reducedState,
          conversations,
          generatingBySession,
          activeTaskBySession,
          childNodes,
          childSessionMessages,
          taskActivities,
          connectionStatus: 'open',
          isGenerating,
        };
      });

      maybeAutoApproveApprovalRequest(event, get);

      if (deliveredConversationId && event.type === 'outbound_message') {
        const conversation = get().conversations.find((item) => item.id === deliveredConversationId);
        if (conversation) {
          reportWebDelivery(event, { sessionId: conversation.sessionId, conversationKey: getConversationKey(conversation) });
        }
      }

      if (shouldReconcileTerminalTask) {
        set((state) => ({ conversations: sortConversationsByRecency(state.conversations) }));
        const activeAfterTerminal = getActiveConversation(get());
        if (activeAfterTerminal?.sessionId) {
          void loadContextUsageIntoStore(activeAfterTerminal.sessionId, set, get);
        }
      }

      if (shouldRefreshContextUsage) {
        void loadContextUsageIntoStore(event.session_id, set, get);
      }
    },
    () => {
      set({ connectionStatus: 'open' });
    },
    () => {
      set({ connectionStatus: 'reconnecting' });
      reconnectTimer = setTimeout(() => startEventPump(set, get), 2000);
    },
    (tooLarge) => {
      // 断线期间的事件由服务端按 last_seq 补发、走上面同一条 onEvent。补不了时（历史已过期、
      // 还没有游标）重新拉取会话列表与当前会话；单个事件超过分片上限时，它属于其他会话就只把
      // 那个会话标为需刷新（切换过去时重新拉取），属于当前会话或无法判断归属时重载当前会话。
      if (tooLarge) {
        const state = get();
        const owner = tooLarge.sessionId
          ? resolveEventConversationId(state, { session_id: tooLarge.sessionId, type: 'event_too_large', payload: {} } as SupervisorEvent)
          : '';
        if (owner && owner !== state.activeConversationId && state.conversations.some((c) => c.id === owner)) {
          set((s) => ({ staleConversationIds: { ...s.staleConversationIds, [owner]: true } }));
          return;
        }
      } else {
        void loadConversationListIntoStore(set, get).catch(() => undefined);
      }
      const state = get();
      const active = state.conversations.find((conversation) => conversation.id === state.activeConversationId);
      if (!active?.sessionId) return;
      void (async () => {
        // [AutoC 2026-06-18] Rebuild history first, then restore running flags without
        // another history reload, then replay pending approvals, so approval prompts
        // land on the recovered tool cards.
        await loadSessionHistoryIntoStore(active.id, active.sessionId, set, get);
        await restoreGeneratingStateFromBackend(active.id, active.sessionId, set, get, { reloadHistory: false });
        await replayPendingApprovals(active.sessionId, set, get);
      })();
    },
  );
}
