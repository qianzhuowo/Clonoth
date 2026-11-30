// QQ 交互行为设置页：读写 data/config.yaml 的 qq: 段（GET/PUT /v1/config/qq-behavior）。
// 字段含义与取值范围以 clonoth_qq_behavior.py 为准；后端严格校验，不合法时 422 不写盘。
// OneBot 每条消息读取一次配置，保存后下一条消息生效，无需重启。
import { useEffect, useState, type ReactNode } from 'react';

import { getQQBehavior, updateQQBehavior, type QQBehavior } from '../../../api/supervisorClient';
import { useUnsavedChanges } from '../../../hooks/useUnsavedChanges';
import { useSettingsStore } from '../../../store/settingsStore';
import { errorText, notify } from '../../../store/toastStore';
import { Button } from '../../common';
import { QQFacePicker } from './QQFacePicker';
import { AuthRequired, Card, FieldLabel, PageHeader, PageShell, SelectInput, TextInput } from './settingsPagePrimitives';

type Section = 'debounce' | 'pacing' | 'forward' | 'receipt' | 'voice_reply' | 'notices';

const Row = ({ children }: { children: ReactNode }) => <div className="grid gap-3 sm:grid-cols-2">{children}</div>;

const Hint = ({ children }: { children: ReactNode }) => (
  <p className="mt-1 text-[0.7rem] leading-5 text-[var(--duties-tertiary)]">{children}</p>
);

const Check = ({ label, checked, onChange, hint }: { label: string; checked: boolean; onChange: (v: boolean) => void; hint?: string }) => (
  <label className="flex items-start gap-2 text-sm text-[var(--duties-text)]">
    <input type="checkbox" className="mt-1" checked={checked} onChange={(e) => onChange(e.target.checked)} />
    <span>{label}{hint && <Hint>{hint}</Hint>}</span>
  </label>
);

export const QQSettingsPage = () => {
  const { adminToken, isAuthenticated } = useSettingsStore();
  const [value, setValue] = useState<QQBehavior | null>(null);
  const [saved, setSaved] = useState<QQBehavior | null>(null);
  const [saving, setSaving] = useState(false);
  useUnsavedChanges(value !== null && JSON.stringify(value) !== JSON.stringify(saved));

  useEffect(() => {
    if (!adminToken || !isAuthenticated) return;
    getQQBehavior(adminToken)
      .then((cfg) => { setValue(cfg); setSaved(cfg); })
      .catch((error) => notify.error(errorText(error, 'QQ 设置加载失败')));
  }, [adminToken, isAuthenticated]);

  if (!isAuthenticated || !adminToken) return <PageShell><AuthRequired /></PageShell>;
  if (!value) return <PageShell><PageHeader title="QQ" description="加载中…" /></PageShell>;

  const set = <K extends keyof QQBehavior>(key: K, v: QQBehavior[K]) => setValue({ ...value, [key]: v });
  const setIn = <S extends Section>(section: S, patch: Partial<QQBehavior[S]>) =>
    setValue({ ...value, [section]: { ...value[section], ...patch } });
  const num = (raw: string) => (raw.trim() === '' ? 0 : Number(raw));

  const save = async () => {
    setSaving(true);
    try {
      const next = await updateQQBehavior(adminToken, value);
      setValue(next);
      setSaved(next);
      notify.success('已保存，下一条消息生效');
    } catch (error) {
      notify.error(errorText(error, '保存失败'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <PageShell>
      <PageHeader
        title="QQ"
        description="QQ 机器人的交互行为（data/config.yaml 的 qq 段）。保存后下一条消息生效，无需重启。"
      />

      <Card title="入站" description="群聊触发方式、私聊连发合并与抢占。">
        <Row>
          <div>
            <FieldLabel htmlFor="qq-trigger">群聊触发</FieldLabel>
            <SelectInput id="qq-trigger" value={value.group_trigger} onChange={(e) => set('group_trigger', e.target.value as QQBehavior['group_trigger'])}>
              <option value="mention_only">只响应 @机器人</option>
              <option value="prefix">@机器人 或 前缀</option>
              <option value="all">所有消息</option>
            </SelectInput>
          </div>
          <div>
            <FieldLabel htmlFor="qq-prefixes">触发前缀（逗号分隔）</FieldLabel>
            <TextInput
              id="qq-prefixes"
              value={value.trigger_prefixes.join(',')}
              onChange={(e) => set('trigger_prefixes', e.target.value.split(',').filter(Boolean))}
            />
          </div>
          <div>
            <FieldLabel htmlFor="qq-debounce">私聊防抖（秒）</FieldLabel>
            <TextInput id="qq-debounce" type="number" min={0} max={30} step={0.5} value={value.debounce.private_seconds}
              onChange={(e) => setIn('debounce', { private_seconds: num(e.target.value) })} />
            <Hint>首条消息前的等待：窗口内的连续消息合并成一次提交；0 表示不等，上限 30。已在处理时新消息不等窗口，直接并入。</Hint>
          </div>
          <div>
            <FieldLabel htmlFor="qq-like">自动点赞次数</FieldLabel>
            <TextInput id="qq-like" type="number" min={0} max={20} value={value.auto_like_times}
              onChange={(e) => set('auto_like_times', num(e.target.value))} />
            <Hint>每位用户每天一次；0 表示关闭。</Hint>
          </div>
        </Row>
        <div className="mt-3 space-y-2">
          <Check label="群聊：同一成员的新消息并入其还没回复的任务" checked={value.preempt} onChange={(v) => set('preempt', v)}
            hint="私聊始终并入：上一条还没回复时，新消息并入同一任务，只回复一次。" />
          <Check label="首条回复引用触发消息（群聊同时 @ 发送者）" checked={value.quote_trigger} onChange={(v) => set('quote_trigger', v)} />
        </div>
      </Card>

      <Card title="分段与节奏" description="一条回复拆成几条 QQ 消息、相邻两条之间等多久。[SPLIT] 标记始终生效。">
        <Row>
          <div>
            <FieldLabel htmlFor="qq-split">分段方式</FieldLabel>
            <SelectInput id="qq-split" value={value.split} onChange={(e) => set('split', e.target.value as QQBehavior['split'])}>
              <option value="model">只按模型的 [SPLIT]</option>
              <option value="paragraph">另按空行分段</option>
              <option value="sentence">无格式长句按句分组</option>
            </SelectInput>
          </div>
          <div>
            <FieldLabel htmlFor="qq-chunk">单条字数上限</FieldLabel>
            <TextInput id="qq-chunk" type="number" min={500} max={4500} value={value.chunk_chars}
              onChange={(e) => set('chunk_chars', num(e.target.value))} />
            <Hint>超出时按空行、换行、句末切块，不截断。</Hint>
          </div>
          <div>
            <FieldLabel htmlFor="qq-cps">模拟打字速度（字/秒）</FieldLabel>
            <TextInput id="qq-cps" type="number" min={0} step={1} value={value.pacing.chars_per_second}
              onChange={(e) => setIn('pacing', { chars_per_second: num(e.target.value) })} />
            <Hint>0 表示固定间隔（最短间隔）。</Hint>
          </div>
          <div>
            <FieldLabel htmlFor="qq-total">单条回复累计等待上限（秒）</FieldLabel>
            <TextInput id="qq-total" type="number" min={0} step={1} value={value.pacing.max_total_seconds}
              onChange={(e) => setIn('pacing', { max_total_seconds: num(e.target.value) })} />
          </div>
          <div>
            <FieldLabel htmlFor="qq-min">最短间隔（秒）</FieldLabel>
            <TextInput id="qq-min" type="number" min={0} step={0.1} value={value.pacing.min_gap_seconds}
              onChange={(e) => setIn('pacing', { min_gap_seconds: num(e.target.value) })} />
          </div>
          <div>
            <FieldLabel htmlFor="qq-max">最长间隔（秒）</FieldLabel>
            <TextInput id="qq-max" type="number" min={0} step={0.1} value={value.pacing.max_gap_seconds}
              onChange={(e) => setIn('pacing', { max_gap_seconds: num(e.target.value) })} />
          </div>
        </Row>
        <div className="mt-3 space-y-2">
          <Check label="去掉 *斜体* / **粗体** 的星号" checked={value.strip_markdown_asterisk} onChange={(v) => set('strip_markdown_asterisk', v)} />
          <Check label="把下划线也当 Markdown 去掉" checked={value.strip_markdown_underscore} onChange={(v) => set('strip_markdown_underscore', v)}
            hint="默认关闭，避免误伤 user_id 之类的原文。" />
        </div>
      </Card>

      <Card title="合并转发" description="长回复整条以一条合并转发发出；多图也可合并。">
        <Check label="长回复使用合并转发" checked={value.forward.enabled} onChange={(v) => setIn('forward', { enabled: v })} />
        <div className="mt-3">
          <Row>
            <div>
              <FieldLabel htmlFor="qq-fchars">可见字数超过</FieldLabel>
              <TextInput id="qq-fchars" type="number" min={1} value={value.forward.char_threshold}
                onChange={(e) => setIn('forward', { char_threshold: num(e.target.value) })} />
            </div>
            <div>
              <FieldLabel htmlFor="qq-fsegs">分段条数超过</FieldLabel>
              <TextInput id="qq-fsegs" type="number" min={1} value={value.forward.segment_threshold}
                onChange={(e) => setIn('forward', { segment_threshold: num(e.target.value) })} />
            </div>
            <div>
              <FieldLabel htmlFor="qq-fimgs">图片达到张数时合并</FieldLabel>
              <TextInput id="qq-fimgs" type="number" min={0} value={value.forward.image_threshold}
                onChange={(e) => setIn('forward', { image_threshold: num(e.target.value) })} />
              <Hint>0 表示逐张发送；否则至少为 2。</Hint>
            </div>
            <div>
              <FieldLabel htmlFor="qq-fnick">转发显示昵称</FieldLabel>
              <TextInput id="qq-fnick" value={value.forward.nickname} placeholder="留空用机器人昵称"
                onChange={(e) => setIn('forward', { nickname: e.target.value })} />
            </div>
          </Row>
        </div>
      </Card>

      <Card title="语音回复" description="需要先在“语音”页配好 TTS 后端。关闭时不提示模型写 <tts>，也不发语音。">
        <div className="space-y-2">
          <Check label="允许语音回复" checked={value.voice_reply.enabled} onChange={(v) => setIn('voice_reply', { enabled: v })} />
          <Check label="用户发语音时回复语音" checked={value.voice_reply.on_voice_input} onChange={(v) => setIn('voice_reply', { on_voice_input: v })} />
          <Check label="用户发文字时允许模型标出语音段" checked={value.voice_reply.auto_on_text} onChange={(v) => setIn('voice_reply', { auto_on_text: v })} />
          <Check label="私聊" checked={value.voice_reply.private} onChange={(v) => setIn('voice_reply', { private: v })} />
          <Check label="群聊" checked={value.voice_reply.group} onChange={(v) => setIn('voice_reply', { group: v })} />
        </div>
      </Card>

      <Card title="回执与提示" description="群聊触发消息上的三态表情（填 QQ 表情 id，留空表示该状态不贴表情，只撤销上一个）与提示文案。">
        <Check label="启用表情回执（也控制模型的 [REACT:] 表情）" checked={value.receipt.reactions} onChange={(v) => setIn('receipt', { reactions: v })} />
        <div className="mt-3">
          <Row>
            <div>
              <FieldLabel htmlFor="qq-rproc">处理中</FieldLabel>
              <QQFacePicker id="qq-rproc" value={value.receipt.processing_emoji} placeholder="留空：不贴" onChange={(v) => setIn('receipt', { processing_emoji: v })} />
            </div>
            <div>
              <FieldLabel htmlFor="qq-rdone">完成</FieldLabel>
              <QQFacePicker id="qq-rdone" value={value.receipt.done_emoji} placeholder="留空：只撤销处理中" onChange={(v) => setIn('receipt', { done_emoji: v })} />
            </div>
            <div>
              <FieldLabel htmlFor="qq-rfail">失败</FieldLabel>
              <QQFacePicker id="qq-rfail" value={value.receipt.failed_emoji} placeholder="留空：只撤销并发文字提示" onChange={(v) => setIn('receipt', { failed_emoji: v })} />
            </div>
          </Row>
        </div>
        <div className="mt-3 space-y-3">
          {([
            ['task_failed', '任务失败提示'],
            ['dead_letter', '投递未确认提示'],
            ['search_first', '联网搜索开始提示'],
            ['search_still', '联网搜索仍在进行提示'],
          ] as const).map(([key, label]) => (
            <div key={key}>
              <FieldLabel htmlFor={`qq-n-${key}`}>{label}</FieldLabel>
              <TextInput id={`qq-n-${key}`} value={value.notices[key]} onChange={(e) => setIn('notices', { [key]: e.target.value })} />
            </div>
          ))}
          <Row>
            <div>
              <FieldLabel htmlFor="qq-sint">搜索提示间隔（秒）</FieldLabel>
              <TextInput id="qq-sint" type="number" min={1} value={value.notices.search_interval_seconds}
                onChange={(e) => setIn('notices', { search_interval_seconds: num(e.target.value) })} />
            </div>
            <div>
              <FieldLabel htmlFor="qq-smax">“仍在搜索”最多条数</FieldLabel>
              <TextInput id="qq-smax" type="number" min={0} value={value.notices.search_max}
                onChange={(e) => setIn('notices', { search_max: num(e.target.value) })} />
            </div>
          </Row>
        </div>
      </Card>

      <div className="flex justify-end gap-2">
        <Button onClick={() => saved && setValue(saved)} disabled={saving}>撤销修改</Button>
        <Button variant="primary" onClick={save} disabled={saving}>{saving ? '保存中…' : '保存'}</Button>
      </div>
    </PageShell>
  );
};
