import { describe, expect, it } from 'vitest';

import type { SupervisorEvent } from '../types/chat';
import { createInitialChatState, replaySupervisorEvents } from './eventReducer';
import { describeAbortReason } from './eventReducerState';

let seq = 0;
function ev(type: string, payload: Record<string, unknown>): SupervisorEvent {
  seq += 1;
  return {
    seq,
    event_id: `e${seq}`,
    ts: new Date(1_700_000_000_000 + seq * 1000).toISOString(),
    session_id: 's1',
    type,
    payload: { conversation_key: 'web:c1', task_id: 't1', node_id: 'main', ...payload },
  };
}

function assistantCards(events: SupervisorEvent[]) {
  const state = replaySupervisorEvents(events, createInitialChatState());
  return Object.values(state.messagesById).filter((m) => m.role === 'assistant');
}

describe('llm_request_aborted', () => {
  it('把同一 llm_request_id 的卡片标为作废，重试的新请求生成正常卡片', () => {
    const cards = assistantCards([
      ev('stream_delta', { llm_request_id: 'r1', type: 'text', content: '半截' }),
      ev('stream_end', { llm_request_id: 'r1', has_text: true }),
      ev('llm_request_aborted', { llm_request_id: 'r1', reason: 'stall' }),
      ev('stream_delta', { llm_request_id: 'r2', type: 'text', content: '完整回复' }),
    ]);
    const aborted = cards.find((m) => m.source.llmRequestId === 'r1');
    const retried = cards.find((m) => m.source.llmRequestId === 'r2');
    expect(aborted?.aborted).toEqual({ reason: 'stall' });
    expect(retried).toBeDefined();
    expect(retried?.aborted).toBeUndefined();
    expect(retried?.id).not.toBe(aborted?.id);
  });

  it('中止前没有任何输出时不凭空生成卡片', () => {
    const cards = assistantCards([
      ev('llm_request_aborted', { llm_request_id: 'r9', reason: 'first_output' }),
    ]);
    expect(cards).toHaveLength(0);
  });

  it('收尾流式标记，避免作废卡片里的思考块一直转圈', () => {
    const [card] = assistantCards([
      ev('stream_delta', { llm_request_id: 'r1', type: 'thinking', content: '想到一半' }),
      ev('llm_request_aborted', { llm_request_id: 'r1', reason: 'total' }),
    ]);
    expect(card.aborted?.reason).toBe('total');
    expect(card.roundComplete).toBe(true);
    expect(card.blocks.length).toBeGreaterThan(0);
    expect(card.blocks.some((b) => 'streaming' in b && (b as { streaming?: boolean }).streaming)).toBe(false);
  });
});

describe('作废原因', () => {
  it('响应被替换时显示替换原因，未知原因不再误称超时', () => {
    const cards = assistantCards([
      ev('stream_delta', { llm_request_id: 'r1', type: 'text', content: '不合格' }),
      ev('llm_request_aborted', { llm_request_id: 'r1', reason: 'reply_quality' }),
    ]);
    expect(describeAbortReason(cards[0].aborted!.reason)).toBe('回复未通过检查，已重新生成');
    expect(describeAbortReason('fallback')).toBe('原渠道失败，已改用备用渠道');
    expect(describeAbortReason('something_new')).not.toContain('超时');
  });
});
