// Web 渠道的投递回执：浏览器经实时 WS 收到 outbound_message、并由 store 路由进某个 web 会话后，
// 上报一条 delivery_receipt（与 SDK 平台适配器同一个接口 POST /v1/sessions/{id}/events），监控页
// 据此显示“已投递”。收到即视为送达：回复已进入页面状态；没有在线的浏览器就没有回执。
// outbound_message 本身不带 conversation_key：与 SDK 适配器按自己的 session→会话映射认领出站
// 一样，这里以 store 路由到的会话为准（会话的 session_id 必须就是事件的 session_id）。
import type { SupervisorEvent } from '../types';

export interface WebReceipt {
  sessionId: string;
  payload: Record<string, unknown>;
}

/** The web conversation the store routed ``event`` into. */
export interface RoutedConversation {
  sessionId?: string;
  conversationKey: string;
}

const MAX_REMEMBERED = 500;
const reported = new Set<number>();

/** The receipt to report for ``event``, or null (not a web reply, or this tab already reported it). */
export function takeWebReceipt(event: SupervisorEvent, conversation: RoutedConversation): WebReceipt | null {
  if (event.type !== 'outbound_message') return null;
  const key = conversation.conversationKey;
  const seq = Number(event.seq || 0);
  if (!key.startsWith('web:') || !seq || !event.session_id || conversation.sessionId !== event.session_id) return null;
  if (reported.has(seq)) return null;
  reported.add(seq);
  if (reported.size > MAX_REMEMBERED) reported.delete(reported.values().next().value as number);
  const payload = (event.payload || {}) as Record<string, unknown>;
  return {
    sessionId: event.session_id,
    payload: {
      event_seq: seq,
      task_id: payload.task_id ?? '',
      source_inbound_seq: Number(payload.source_inbound_seq || 0),
      conversation_key: key,
      outcome: 'sent',
      ambiguous: false,
      attempt: 1,
      replay_generation: 0,
    },
  };
}
