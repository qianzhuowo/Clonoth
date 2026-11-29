// Small "测试" button for a saved channel (optionally a node's model): one tiny real
// request through POST /config/channels/{id}/test, result shown as a badge. It has its
// own busy state, so editing and saving the card stay usable while a test runs.
import { useEffect, useState } from 'react';

import { testChannel } from '../../../api/supervisorClient';
import { errorText, notify } from '../../../store/toastStore';
import { type ChannelTestView, describeChannelTest } from './channelTest';

interface Props {
  token: string;
  channelId: string;
  /** Empty = the channel's own model. */
  model?: string;
  /** Why testing would not test what is on screen (unsaved edits); the click only explains it. */
  blockedReason?: string;
}

export const ChannelTestButton = ({ token, channelId, model = '', blockedReason }: Props) => {
  const [running, setRunning] = useState(false);
  const [view, setView] = useState<ChannelTestView | null>(null);

  // A result belongs to the channel/model it was run on.
  useEffect(() => { setView(null); }, [channelId, model]);

  const run = async () => {
    if (blockedReason) { notify.info(blockedReason); return; }
    setRunning(true);
    setView(null);
    try {
      setView(describeChannelTest(await testChannel(token, channelId, model)));
    } catch (err) {
      setView({ ok: false, badge: '失败 · 请求出错', detail: errorText(err, '测试请求失败') });
    } finally {
      setRunning(false);
    }
  };

  return (
    <span className="inline-flex min-w-0 max-w-full items-center gap-2">
      <button
        className="h-7 flex-shrink-0 border border-[var(--duties-border)] px-2 font-mono text-[0.65rem] tracking-[0.1em] text-[var(--duties-secondary)] hover:border-[var(--duties-text)] hover:text-[var(--duties-text)] disabled:cursor-not-allowed disabled:opacity-50"
        disabled={running}
        onClick={run}
        title={blockedReason || '用已保存的设置发一次极小的请求，看现在能不能用'}
        type="button"
      >
        {running ? '测试中...' : '测试'}
      </button>
      {view && (
        <span
          className={`min-w-0 truncate border px-1.5 py-0.5 font-mono text-[0.65rem] ${view.ok
            ? 'border-[var(--duties-success)]/50 text-[var(--duties-success)]'
            : 'border-[var(--duties-danger)]/50 text-[var(--duties-danger)]'}`}
          title={view.detail || view.badge}
        >
          {view.badge}{view.detail && <span className="ml-1 text-[var(--duties-tertiary)]">{view.detail}</span>}
        </span>
      )}
    </span>
  );
};
