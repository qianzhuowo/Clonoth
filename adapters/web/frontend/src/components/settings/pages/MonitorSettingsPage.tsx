// 监控页：消息全链路（入站 → 任务树 → LLM → 出站 → 投递回执）与配置变更记录。
// 数据都由后端从事件日志 / 用量库 / LLM 审计文件按需投影（supervisor/monitor.py），本页只展示。
import { useCallback, useEffect, useState } from 'react';

import * as supervisorClient from '../../../api/supervisorClient';
import type { MonitorFlow, MonitorPage } from '../../../api/supervisorClient';
import { useSettingsStore } from '../../../store/settingsStore';
import { errorText, notify } from '../../../store/toastStore';
import { Modal } from '../../common/Modal';
import {
  TONE_CLASS, deliveryView, describeFileChange, describeKeyChange, flowStatusView, formatDuration, formatTime,
  pagerView, receiptLabel, taskTone, timelineLabel, type Tone,
} from './monitorView';
import { AuthRequired, Card, PageHeader } from './settingsPagePrimitives';

const buttonClass = 'border border-[var(--duties-border)] px-3 py-2 font-mono text-xs transition-colors hover:bg-[var(--duties-muted)] disabled:cursor-wait disabled:opacity-50';
const AUTO_REFRESH_MS = 10_000;

function Badge({ label, tone }: { label: string; tone: Tone }) {
  return <span className={`inline-block border px-1.5 py-0.5 font-mono text-[0.65rem] ${TONE_CLASS[tone]}`}>{label}</span>;
}

/** 一次点击最多连续请求几页：每页后端只扫有限字节，没找到记录时自动接着往前扫。 */
const AUTO_SCAN_ROUNDS = 8;

/** 分页列表：首屏 + 续读游标 next_before_seq（跨轮转文件），刷新时从最新重读。 */
function usePaged<T>(load: (beforeSeq?: number) => Promise<MonitorPage<T>>, enabled: boolean) {
  const [items, setItems] = useState<T[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const fetchPage = useCallback(async (more: boolean) => {
    setLoading(true);
    setError('');
    try {
      let cursor = more ? next ?? undefined : undefined;
      const found: T[] = [];
      for (let round = 0; round < AUTO_SCAN_ROUNDS; round += 1) {
        const page = await load(cursor);
        found.push(...page.items);
        cursor = page.next_before_seq ?? undefined;
        if (found.length > 0 || cursor === undefined) break;
      }
      setItems(current => (more ? [...current, ...found] : found));
      setNext(cursor ?? null);
    } catch (cause) {
      setError(errorText(cause, '未知错误'));
    } finally {
      setLoading(false);
    }
  }, [next, load]);
  useEffect(() => { if (enabled) void fetchPage(false); }, [enabled]); // eslint-disable-line react-hooks/exhaustive-deps
  return { items, next, loading, error, fetchPage };
}

function PagerFooter({ paged }: { paged: { items: unknown[]; next: number | null; loading: boolean; fetchPage: (more: boolean) => Promise<void> } }) {
  if (paged.loading && paged.items.length === 0) return null;
  const view = pagerView(paged.items.length, paged.next);
  if (!view.more) return <p className="mt-3 font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{view.label}</p>;
  return <button type="button" className={`${buttonClass} mt-3`} disabled={paged.loading} onClick={() => void paged.fetchPage(true)}>{paged.loading ? '查找中…' : view.label}</button>;
}
const loadFlows = (beforeSeq?: number) => supervisorClient.getMonitorFlows(beforeSeq);
const loadChanges = (beforeSeq?: number) => supervisorClient.getConfigChanges(beforeSeq);

function FlowDetail({ flow, onAudit }: { flow: MonitorFlow; onAudit: (requestId: string) => void }) {
  const status = flowStatusView(flow.status, flow.complete);
  return <div className="space-y-4">
    <div>
      <div className="flex flex-wrap items-center gap-2"><Badge {...status} /><span className="font-mono text-xs text-[var(--duties-secondary)]">#{flow.inbound.seq} · {flow.inbound.channel || '—'} · {formatDuration(flow.duration_ms)}</span></div>
      {!flow.complete && <p className="mt-1 font-mono text-[0.65rem] text-[var(--duties-warning)]">链路后续事件超过单次读取上限，以下只含已读到的部分（当前阶段：{flowStatusView(flow.status).label}）</p>}
      <p className="mt-2 whitespace-pre-wrap break-words text-sm">{flow.inbound.text || '（无文本）'}</p>
      {flow.inbound.context_text && <details className="mt-2 text-xs">
        <summary className="cursor-pointer font-mono text-[var(--duties-secondary)]">模型收到的完整文本（含适配器上下文）</summary>
        <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-words font-mono text-[0.65rem] text-[var(--duties-secondary)]">{flow.inbound.context_text}</pre>
      </details>}
      <p className="mt-1 font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{flow.inbound.session_id}{flow.inbound.conversation_key ? ` · ${flow.inbound.conversation_key}` : ''}</p>
    </div>

    <section>
      <h3 className="mb-2 font-mono text-xs font-semibold">任务树</h3>
      {flow.tasks.length === 0 ? <p className="text-xs text-[var(--duties-tertiary)]">尚无任务</p> : <ul className="space-y-1">
        {flow.tasks.map(task => <li key={task.task_id} className="font-mono text-xs" style={{ paddingLeft: `${task.depth * 1.25}rem` }}>
          <Badge label={task.status} tone={taskTone(task.status)} /> <span>{task.node_id || task.kind}</span>
          <span className="ml-2 text-[var(--duties-tertiary)]">{task.task_id} · {formatDuration(task.duration_ms)}</span>
          {task.error && <p className="mt-1 break-words text-[var(--duties-danger)]">{task.error}</p>}
        </li>)}
      </ul>}
    </section>

    <section>
      <h3 className="mb-2 font-mono text-xs font-semibold">LLM 调用</h3>
      {flow.llm_calls.length === 0 ? <p className="text-xs text-[var(--duties-tertiary)]">无记录</p> : <ul className="space-y-1">
        {flow.llm_calls.map((call, index) => <li key={`${call.llm_request_id}-${index}`} className="font-mono text-xs">
          {call.ok
            ? <><Badge label="成功" tone="ok" /> {call.model || '—'} <span className="text-[var(--duties-tertiary)]">In {call.prompt_tokens} / Out {call.completion_tokens} · {formatDuration(call.elapsed_ms)}</span></>
            : <><Badge label={`重试 #${call.attempt ?? '?'}`} tone="warn" /> <span className="text-[var(--duties-secondary)]">{call.failure_kind || ''} {call.status_code ?? ''}</span> <span className="break-words text-[var(--duties-danger)]">{call.error}</span></>}
          {call.audit && call.llm_request_id && <button type="button" className="ml-2 underline" onClick={() => onAudit(call.llm_request_id as string)}>审计记录</button>}
        </li>)}
      </ul>}
    </section>

    <section>
      <h3 className="mb-2 font-mono text-xs font-semibold">出站与投递</h3>
      {flow.outbounds.length === 0 ? <p className="text-xs text-[var(--duties-tertiary)]">尚无出站</p> : <ul className="space-y-2">
        {flow.outbounds.map(out => {
          const delivery = deliveryView(out.delivery);
          return <li key={out.seq} className="text-xs">
            <div className="flex flex-wrap items-center gap-2 font-mono">{delivery && <Badge {...delivery} />}<span className="text-[var(--duties-tertiary)]">#{out.seq} · {formatTime(out.ts)}</span></div>
            <p className="mt-1 whitespace-pre-wrap break-words">{out.text || (out.attachments ? `（${out.attachments} 个附件）` : '（空）')}</p>
            {out.receipts.map(receipt => <p key={receipt.seq} className="mt-1 font-mono text-[0.65rem] text-[var(--duties-secondary)]">
              {formatTime(receipt.ts)} · {receiptLabel(receipt.outcome)}{receipt.ambiguous ? '（可能已送达）' : ''}{receipt.attempt ? ` · 第 ${receipt.attempt} 次` : ''}{receipt.error ? ` · ${receipt.error}` : ''}
            </p>)}
          </li>;
        })}
      </ul>}
    </section>

    <section>
      <h3 className="mb-2 font-mono text-xs font-semibold">时间线</h3>
      <ol className="space-y-0.5 font-mono text-[0.65rem] text-[var(--duties-secondary)]">
        {flow.timeline.map((item, index) => <li key={index}>{formatTime(item.ts)} · {timelineLabel(item)}</li>)}
      </ol>
    </section>
  </div>;
}

function FlowsView({ adminToken }: { adminToken: string }) {
  const flows = usePaged(loadFlows, Boolean(adminToken));
  const [selected, setSelected] = useState<number | null>(null);
  const [flow, setFlow] = useState<MonitorFlow | null>(null);
  const [detailError, setDetailError] = useState('');
  const [auto, setAuto] = useState(false);
  const [audit, setAudit] = useState<{ id: string; body: string } | null>(null);

  const openFlow = useCallback(async (seq: number) => {
    setSelected(seq);
    setDetailError('');
    try {
      setFlow(await supervisorClient.getMonitorFlow(seq));
    } catch (cause) {
      setFlow(null);
      setDetailError(errorText(cause, '未知错误'));
    }
  }, []);

  const refresh = useCallback(async () => {
    await flows.fetchPage(false);
    if (selected !== null) await openFlow(selected);
  }, [flows, selected, openFlow]);

  useEffect(() => {
    if (!auto) return undefined;
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void refresh(); }, AUTO_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [auto, refresh]);

  const openAudit = async (requestId: string) => {
    try {
      setAudit({ id: requestId, body: JSON.stringify(await supervisorClient.getLlmAudit(requestId), null, 2) });
    } catch (cause) {
      notify.error(`审计记录读取失败：${errorText(cause, '未知错误')}`);
    }
  };

  return <>
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" className={buttonClass} disabled={flows.loading} onClick={() => void refresh()}>{flows.loading ? '刷新中…' : '刷新'}</button>
      <label className="flex items-center gap-1 font-mono text-xs text-[var(--duties-secondary)]"><input type="checkbox" checked={auto} onChange={event => setAuto(event.target.checked)} />每 10 秒自动刷新</label>
    </div>
    {flows.error && <p role="alert" className="border border-[var(--duties-danger)]/40 p-3 text-sm text-[var(--duties-danger)]">链路加载失败：{flows.error}</p>}
    <div className="grid gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <Card title="最近入站" description="每条入站一行；内部派发不单列。状态取自任务快照与投递回执。">
        {flows.items.length === 0 && !flows.loading ? <p className="text-xs text-[var(--duties-tertiary)]">暂无记录</p> : <ul className="divide-y divide-[var(--duties-border)]">
          {flows.items.map(item => {
            const status = flowStatusView(item.status, item.complete);
            const delivery = item.complete ? deliveryView(item.delivery) : null;
            return <li key={item.inbound_seq}>
              <button type="button" className={`w-full px-2 py-2 text-left hover:bg-[var(--duties-muted)] ${selected === item.inbound_seq ? 'bg-[var(--duties-muted)]' : ''}`} onClick={() => void openFlow(item.inbound_seq)}>
                <div className="flex flex-wrap items-center gap-1.5"><Badge {...status} />{delivery && item.status !== 'dead_letter' && <Badge {...delivery} />}<span className="font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{formatTime(item.ts)} · {item.channel || '—'} · {formatDuration(item.duration_ms)}</span></div>
                <p className="mt-1 truncate text-xs">{item.text || '（无文本）'}</p>
                {item.reply && <p className="mt-0.5 truncate text-xs text-[var(--duties-secondary)]">↳ {item.reply}</p>}
              </button>
            </li>;
          })}
        </ul>}
        <PagerFooter paged={flows} />
      </Card>
      <Card title="链路详情">
        {detailError ? <p className="text-sm text-[var(--duties-danger)]">{detailError}</p>
          : flow ? <FlowDetail flow={flow} onAudit={requestId => void openAudit(requestId)} />
            : <p className="text-xs text-[var(--duties-tertiary)]">选择左侧一条入站查看</p>}
      </Card>
    </div>
    <Modal open={audit !== null} onClose={() => setAudit(null)} title="LLM 审计记录" subtitle={audit?.id} maxWidth="max-w-4xl">
      <pre className="max-h-[70vh] overflow-auto whitespace-pre-wrap break-words font-mono text-[0.7rem]">{audit?.body}</pre>
    </Modal>
  </>;
}

function ChangesView({ adminToken }: { adminToken: string }) {
  const changes = usePaged(loadChanges, Boolean(adminToken));
  return <Card title="配置变更" description="每次成功的配置写入一条：谁、哪个接口、改了哪些键。密钥只记“已修改”，代码与文档类文件只记行数与指纹。">
    <div className="mb-3"><button type="button" className={buttonClass} disabled={changes.loading} onClick={() => void changes.fetchPage(false)}>{changes.loading ? '刷新中…' : '刷新'}</button></div>
    {changes.error && <p role="alert" className="mb-3 border border-[var(--duties-danger)]/40 p-3 text-sm text-[var(--duties-danger)]">变更加载失败：{changes.error}</p>}
    {changes.items.length === 0 && !changes.loading ? <p className="text-xs text-[var(--duties-tertiary)]">暂无记录</p> : <ul className="divide-y divide-[var(--duties-border)]">
      {changes.items.map(change => <li key={change.seq} className="py-2">
        <p className="font-mono text-xs"><span className="text-[var(--duties-tertiary)]">{formatTime(change.ts)}</span> · {change.actor} · {change.method} {change.path}</p>
        {change.files.map(file => <div key={file.file} className="mt-1 pl-3">
          <p className="font-mono text-xs">{describeFileChange(file)}</p>
          {file.changes?.map(key => <p key={key.key} className="break-words pl-3 font-mono text-[0.65rem] text-[var(--duties-secondary)]">{describeKeyChange(key)}</p>)}
        </div>)}
      </li>)}
    </ul>}
    <PagerFooter paged={changes} />
  </Card>;
}

export function MonitorSettingsPage() {
  const adminToken = useSettingsStore(state => state.adminToken);
  const [view, setView] = useState<'flows' | 'changes'>('flows');
  return <section className="h-full min-h-0 overflow-y-auto p-4 sm:p-6"><div className="mx-auto max-w-6xl space-y-5">
    <div className="flex flex-wrap items-end justify-between gap-4">
      <PageHeader eyebrow="MONITOR" title="监控" description="消息全链路：入站 → 任务树 → LLM 调用 → 出站 → 投递回执；以及配置变更记录。数据来自事件日志、用量库与 LLM 审计文件，只覆盖事件日志可扫描的近期范围。" />
      <div className="flex" role="group" aria-label="监控视图">
        {([['flows', '消息链路'], ['changes', '配置变更']] as const).map(([value, label]) => <button type="button" key={value} aria-pressed={view === value} className={`${buttonClass} ${view === value ? 'bg-[var(--duties-muted)] font-semibold' : 'text-[var(--duties-secondary)]'}`} onClick={() => setView(value)}>{label}</button>)}
      </div>
    </div>
    {!adminToken ? <AuthRequired /> : view === 'flows' ? <FlowsView adminToken={adminToken} /> : <ChangesView adminToken={adminToken} />}
  </div></section>;
}
