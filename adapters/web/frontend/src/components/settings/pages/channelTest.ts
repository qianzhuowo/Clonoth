// Wording for the channel "测试" result (pure, unit-tested in channelTest.test.ts).
import type { ChannelTestResult } from '../../../api/supervisorClient';

/** providers/failure.py kinds, in words. Unknown kinds are shown as they are. */
const FAILURE_LABELS: Record<string, string> = {
  auth: '鉴权失败',
  invalid_request: '请求被拒',
  not_found: '模型或地址不存在',
  timeout: '超时',
  deadline: '超时',
  connection: '连不上',
  rate_limit: '限流',
  daily_quota: '日配额用尽',
  billing: '余额不足',
  upstream: '上游出错',
  content_policy: '内容拦截',
  bad_response: '回复异常',
  too_long: '超出长度',
  empty: '空回复',
  cooldown: '冷却中',
};

export interface ChannelTestView {
  ok: boolean;
  /** Short badge text. */
  badge: string;
  /** Reply snippet or error summary (badge tooltip / second line). */
  detail: string;
}

const seconds = (ms: number) => (ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms`);

export function describeChannelTest(r: ChannelTestResult): ChannelTestView {
  if (r.ok) {
    return { ok: true, badge: `可用 · ${seconds(r.elapsed_ms)}`, detail: r.reply ? `回复：${r.reply}` : '' };
  }
  const kind = r.failure_kind || '';
  const parts = ['失败', FAILURE_LABELS[kind] ? `${FAILURE_LABELS[kind]}（${kind}）` : kind || '未知原因'];
  if (r.status_code) parts.push(String(r.status_code));
  return { ok: false, badge: parts.join(' · '), detail: (r.error || '').slice(0, 200) };
}
