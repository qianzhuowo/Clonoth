// One role's fallback chain (fallbacks.<role> in data/config.yaml): ordered channel
// cards with move / delete, plus a draft card that creates a channel and appends it.
// The chat chain (main) and the two image chains share this component.
import { useState } from 'react';

import {
  type ChannelPublic,
  type ChannelsResponse,
  deleteChannel,
  updateFallbacks,
} from '../../../api/supervisorClient';
import { errorText, notify } from '../../../store/toastStore';
import { Button } from '../../common';
import { RoleChannelCard } from './RoleChannelCard';

export interface FallbackChainProps {
  token: string;
  role: string;
  title: string;
  hint: string;
  data: ChannelsResponse;
  onChanged: (resp: ChannelsResponse) => void;
  /** Format for a new fallback channel; defaults to the main model's. */
  defaultType?: string;
  testable?: boolean;
  showVision?: boolean;
  /** Non-empty when the chain is not used (its role channel is off); the chain is greyed out with this note. */
  inactive?: string;
}

export const FallbackChain = ({
  token, role, title, hint, data, onChanged, defaultType, testable = true, showVision = false, inactive,
}: FallbackChainProps) => {
  const [pending, setPending] = useState('');
  const byId: Record<string, ChannelPublic> = Object.fromEntries(data.channels.map(c => [c.id, c]));
  const ids = data.fallbacks[role] || [];
  const chain = ids.map(id => byId[id]).filter(Boolean);
  const main = byId.main;
  const registered = data.registered || [];

  const run = async (fn: () => Promise<ChannelsResponse>) => {
    try {
      onChanged(await fn());
    } catch (err) {
      notify.error(errorText(err, '操作失败'));
    }
  };

  const move = (i: number, dir: -1 | 1) => {
    const next = [...ids];
    [next[i], next[i + dir]] = [next[i + dir], next[i]];
    void run(() => updateFallbacks(token, role, next));
  };

  const remove = (c: ChannelPublic) => {
    if (!window.confirm(`删除「${c.name}」（${c.id}）？`)) return;
    void run(() => deleteChannel(token, c.id));
  };

  const add = () => {
    let n = 1;
    while (byId[`${role}-fallback-${n}`]) n += 1;
    setPending(`${role}-fallback-${n}`);
  };

  return (
    <div className="space-y-3">
      <div className="mb-2">
        <h3 className="font-mono text-sm font-semibold tracking-[-0.02em]">{title}</h3>
        <p className="mt-0.5 text-xs text-[var(--duties-secondary)]">{hint}</p>
        {inactive && <p className="mt-0.5 text-xs text-[var(--duties-warning)]">{inactive}</p>}
      </div>
      <div className={`space-y-3 ${inactive ? 'opacity-60' : ''}`}>
        {chain.length === 0 && !pending && (
          <p className="text-xs text-[var(--duties-tertiary)]">还没有备用链路。</p>
        )}
        {chain.map((c, i) => (
          <RoleChannelCard
            actions={(
              <>
                <Button className="h-8" disabled={i === 0} onClick={() => move(i, -1)}>上移</Button>
                <Button className="h-8" disabled={i === chain.length - 1} onClick={() => move(i, 1)}>下移</Button>
                <Button className="h-8" onClick={() => remove(c)}>删除</Button>
              </>
            )}
            channel={c}
            description={`第 ${i + 1} 条备用`}
            id={c.id}
            key={c.id}
            main={main}
            nameEditable
            onChanged={onChanged}
            registered={registered}
            showVision={showVision}
            testable={testable}
            title={c.name}
            token={token}
          />
        ))}
        {pending && (
          <RoleChannelCard
            actions={<Button className="h-8" onClick={() => setPending('')}>取消</Button>}
            afterCreate={() => updateFallbacks(token, role, [...ids, pending])}
            defaultType={defaultType}
            description="新的备用链路，保存后加到链路末尾。"
            id={pending}
            key={pending}
            main={main}
            nameEditable
            onChanged={resp => { onChanged(resp); setPending(''); }}
            registered={registered}
            testable={testable}
            title={`备用 ${ids.length + 1}`}
            token={token}
          />
        )}
        {!pending && <Button onClick={add}>添加备用链路</Button>}
      </div>
    </div>
  );
};
