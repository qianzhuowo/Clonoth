// Channel + model reference editor for node_models.<node_id>.
// Empty channel = the main model; empty model = the channel's own model.
import { useEffect, useState } from 'react';

import type { ChannelPublic, ChannelRef } from '../../../api/supervisorClient';
import { useUnsavedChanges } from '../../../hooks/useUnsavedChanges';
import { useSettingsStore } from '../../../store/settingsStore';
import { errorText, notify } from '../../../store/toastStore';
import { Button } from '../../common';
import { ChannelTestButton } from './ChannelTestButton';

const inputCls =
  'w-full border border-[var(--duties-border)] bg-transparent px-3 py-2 font-mono text-sm text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]';

interface Props {
  title: string;
  description: string;
  channels: ChannelPublic[];
  value: ChannelRef | undefined;
  /** Text for the empty-channel option; defaults to the main model. */
  emptyLabel?: string;
  onSave: (ref: ChannelRef) => Promise<void>;
}

export const NodeModelCard = ({ title, description, channels, value, emptyLabel, onSave }: Props) => {
  const [edit, setEdit] = useState<ChannelRef>({ channel: '', model: '' });
  const [saving, setSaving] = useState(false);
  const adminToken = useSettingsStore(s => s.adminToken);

  useEffect(() => {
    setEdit({ channel: value?.channel || '', model: value?.model || '' });
  }, [value?.channel, value?.model]);

  const main = channels.find(c => c.id === 'main');
  const picked = channels.find(c => c.id === (edit.channel || 'main'));
  const dirty = edit.channel !== (value?.channel || '') || edit.model !== (value?.model || '');
  useUnsavedChanges(dirty);

  const save = async () => {
    setSaving(true);
    try {
      await onSave({ channel: edit.channel, model: edit.model.trim() });
      notify.success(`${title}已保存`);
    } catch (err) {
      notify.error(`${title}：${errorText(err, '保存失败')}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="border border-[var(--duties-border)] bg-[var(--duties-panel)] p-4">
      <p className="mb-1 font-mono text-[0.6rem] uppercase tracking-[0.2em] text-[var(--duties-tertiary)]">{title}</p>
      <p className="mb-3 text-xs text-[var(--duties-secondary)]">{description}</p>
      <div className="grid gap-2 sm:grid-cols-2">
        <div>
          <label className="mb-1 block text-xs text-[var(--duties-secondary)]">渠道</label>
          <select className={inputCls} onChange={e => setEdit(v => ({ ...v, channel: e.target.value }))} value={edit.channel}>
            <option value="">{emptyLabel || `主模型（${main?.model || '未设置'}）`}</option>
            {channels.map(c => (
              <option key={c.id} value={c.id}>{c.name}（{c.model || c.type}）</option>
            ))}
            {edit.channel && !channels.some(c => c.id === edit.channel) && (
              <option value={edit.channel}>{edit.channel}（不存在）</option>
            )}
          </select>
        </div>
        <div>
          <label className="mb-1 block text-xs text-[var(--duties-secondary)]">模型</label>
          <input
            className={inputCls}
            onChange={e => setEdit(v => ({ ...v, model: e.target.value }))}
            placeholder={picked?.model ? `留空使用 ${picked.model}` : '留空使用渠道的模型'}
            value={edit.model}
          />
        </div>
      </div>
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <Button disabled={saving || !dirty} onClick={save} variant="primary">
          {saving ? '保存中...' : '保存'}
        </Button>
        {adminToken && (
          <ChannelTestButton
            blockedReason={dirty ? '有未保存的修改，请先保存再测试' : undefined}
            channelId={value?.channel || 'main'}
            model={value?.model || ''}
            token={adminToken}
          />
        )}
        {dirty && <span className="text-xs text-[var(--duties-tertiary)]">有未保存的修改</span>}
      </div>
    </div>
  );
};
