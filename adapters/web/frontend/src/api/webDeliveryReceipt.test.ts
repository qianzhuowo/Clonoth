import { describe, expect, it } from 'vitest';

import type { SupervisorEvent } from '../types';
import { takeWebReceipt } from './webDeliveryReceipt';

const outbound = (seq: number, conversationKey: string): SupervisorEvent => ({
  seq, session_id: 's1', type: 'outbound_message', ts: '', component: 'shell',
  payload: { conversation_key: conversationKey, task_id: 't', source_inbound_seq: seq - 1, text: 'hi' },
} as unknown as SupervisorEvent);

describe('takeWebReceipt', () => {
  it('reports a web reply once per tab and ignores other platforms', () => {
    const receipt = takeWebReceipt(outbound(41, 'web:abc'));
    expect(receipt).toEqual({
      sessionId: 's1',
      payload: {
        event_seq: 41, task_id: 't', source_inbound_seq: 40, conversation_key: 'web:abc',
        outcome: 'sent', ambiguous: false, attempt: 1, replay_generation: 0,
      },
    });
    expect(takeWebReceipt(outbound(41, 'web:abc'))).toBeNull();
    expect(takeWebReceipt(outbound(42, 'qq_group:1'))).toBeNull();
  });
});
