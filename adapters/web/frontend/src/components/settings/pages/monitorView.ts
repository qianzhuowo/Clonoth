// 监控页的纯展示映射（单测见 monitorView.test.ts）：状态 → 文案/样式、配置差异 → 一行文字。
import type { ConfigFileChange, ConfigKeyChange, DeliveryOutcome, FlowStatus, MonitorTimelineItem, ReceiptOutcome } from '../../../api/supervisorClient';

export type Tone = 'ok' | 'warn' | 'bad' | 'muted';

export const TONE_CLASS: Record<Tone, string> = {
  ok: 'border-[var(--duties-success)]/40 text-[var(--duties-success)]',
  warn: 'border-[var(--duties-warning)]/40 text-[var(--duties-warning)]',
  bad: 'border-[var(--duties-danger)]/50 text-[var(--duties-danger)]',
  muted: 'border-[var(--duties-border)] text-[var(--duties-secondary)]',
};

const FLOW_STATUS: Record<FlowStatus, { label: string; tone: Tone }> = {
  replied: { label: '已回复', tone: 'ok' },
  running: { label: '处理中', tone: 'warn' },
  failed: { label: '失败', tone: 'bad' },
  dead_letter: { label: '死信', tone: 'bad' },
  cancelled: { label: '已取消', tone: 'muted' },
  no_reply: { label: '无回复', tone: 'muted' },
};

const DELIVERY: Record<DeliveryOutcome, { label: string; tone: Tone }> = {
  sent: { label: '已投递', tone: 'ok' },
  failed: { label: '投递失败', tone: 'bad' },
  unknown: { label: '结果不明', tone: 'warn' },
  pending: { label: '等待回执', tone: 'muted' },
  not_applicable: { label: '不适用', tone: 'muted' },
};

const RECEIPT: Record<ReceiptOutcome, string> = { sent: '已投递', retry: '重试中', dead_letter: '死信' };

const TASK_STATUS: Record<string, Tone> = { completed: 'ok', failed: 'bad', cancelled: 'muted' };

/** complete=false：未读到链路的全部后续事件，不把阶段性的“处理中/无回复”当成结论显示。 */
export function flowStatusView(status: string, complete = true): { label: string; tone: Tone } {
  if (!complete) return { label: '状态未完整', tone: 'warn' };
  return FLOW_STATUS[status as FlowStatus] ?? { label: status, tone: 'muted' };
}

export function receiptLabel(outcome: string | null | undefined): string {
  return outcome ? RECEIPT[outcome as ReceiptOutcome] ?? outcome : '';
}

export function deliveryView(outcome: string | null): { label: string; tone: Tone } | null {
  if (!outcome) return null;
  return DELIVERY[outcome as DeliveryOutcome] ?? { label: outcome, tone: 'muted' };
}

export function taskTone(status: string): Tone {
  return TASK_STATUS[status] ?? 'warn';
}

/** 列表底部：还有更早历史时给“加载更多/继续向前查找”，读到最早的轮转文件才说到头。 */
export function pagerView(count: number, next: number | null): { more: boolean; label: string } {
  if (next === null) return { more: false, label: count ? '已到最早记录' : '暂无记录' };
  return { more: true, label: count ? '加载更多' : `本次未找到，继续向前查找（#${next} 之前）` };
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.floor(ms / 60_000)}m${Math.round((ms % 60_000) / 1000)}s`;
}

export function formatTime(ts: string | null | undefined): string {
  if (!ts) return '—';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

const TIMELINE_LABEL: Record<MonitorTimelineItem['kind'], string> = {
  inbound: '入站',
  task: '任务',
  llm: 'LLM 调用',
  llm_retry: 'LLM 重试',
  outbound: '出站',
  receipt: '投递回执',
};

export function timelineLabel(item: MonitorTimelineItem): string {
  const base = TIMELINE_LABEL[item.kind] ?? item.kind;
  if (item.kind === 'task') return `${base} ${item.task_id ?? ''} · ${item.status ?? ''}`.trim();
  if (item.kind === 'receipt') return `${base} · ${receiptLabel(item.outcome)}`;
  if (item.kind === 'inbound' || item.kind === 'outbound') return `${base} #${item.seq}`;
  return item.llm_request_id ? `${base} ${item.llm_request_id}` : base;
}

function show(value: unknown): string {
  if (value === undefined) return '∅';
  return typeof value === 'string' ? value : JSON.stringify(value);
}

export function describeKeyChange(change: ConfigKeyChange): string {
  if (change.secret) return `${change.key}：已修改`;
  if (change.op === 'add') return `${change.key}：+ ${show(change.new)}`;
  if (change.op === 'remove') return `${change.key}：- ${show(change.old)}`;
  return `${change.key}：${show(change.old)} → ${show(change.new)}`;
}

const FILE_OP: Record<ConfigFileChange['op'], string> = { create: '新建', update: '修改', delete: '删除' };

export function describeFileChange(file: ConfigFileChange): string {
  const op = FILE_OP[file.op] ?? file.op;
  if (file.changes) {
    const more = (file.changed_keys ?? file.changes.length) - file.changes.length;
    return `${op} ${file.file}（${file.changed_keys ?? file.changes.length} 项${more > 0 ? `，仅列前 ${file.changes.length}` : ''}）`;
  }
  const lines = file.op === 'delete' ? '' : ` +${file.lines_added ?? 0}/-${file.lines_removed ?? 0} 行`;
  return `${op} ${file.file}${lines}${file.sha12 ? ` · ${file.sha12}` : ''}`;
}
