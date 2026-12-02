// 提示词预览抽屉：用当前草稿（含未保存的片段修改）调用 /prompts/preview，
// 按来源段着色显示每条消息；点段跳到对应条目。工具定义不在预览里（由 engine 在请求时序列化）。
// 配色与结构编辑器同一套共享 token（styles/prompt-layout.css）：消息头的 role 徽标 = 条目的 role 着色（.ple-role），
// 段的淡底与下划线 = 来源 kind 着色（.ple-src[data-kind]，编辑器行上的来源徽标用同一组）。
import { useEffect, useState } from 'react';

import { listSessions, type SessionListItem } from '../../../api/supervisorClient';
import {
  PromptApiError, previewPrompt, type PreviewRequest, type PreviewResponse, type PromptBinding,
} from '../../../api/supervisor/prompts';
import { errorText } from '../../../store/toastStore';
import { Button, Icon } from '../../common';
import { segmentEntryKey, segmentLabel, splitMessageBySegments, type DraftEntry } from './promptPresetDraft';
import { FieldLabel, SelectInput } from './settingsPagePrimitives';

interface PreviewDrawerProps {
  open: boolean;
  onClose: () => void;
  presetId: string;
  /** 当前草稿：结构化或原文二选一。 */
  draft: Pick<PreviewRequest, 'preset' | 'raw'>;
  fragments: Record<string, string>;
  entries: DraftEntry[];
  bindings: PromptBinding[];
  /** 预设的 target：只列出要求这个 target 的节点；插件 target 只有示例输入（没有会话历史）。 */
  presetTarget: string;
  onJump: (entryKey: string) => void;
}

export const PromptPreviewDrawer = ({ open, onClose, presetId, presetTarget, draft, fragments, entries, bindings, onJump }: PreviewDrawerProps) => {
  const nodes = bindings.filter((row) => !row.error && (row.target || 'node') === presetTarget);
  const isNode = presetTarget === 'node';
  const boundHere = nodes.filter((row) => row.preset === presetId);
  const [nodeId, setNodeId] = useState('');
  const [source, setSource] = useState<'sample' | 'session'>('sample');
  const [sample, setSample] = useState('你好，介绍一下你自己。');
  const [sessions, setSessions] = useState<SessionListItem[]>([]);
  const [sessionId, setSessionId] = useState('');
  const [result, setResult] = useState<PreviewResponse | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!open) return;
    setNodeId((current) => (nodes.some((row) => row.node_id === current) ? current : boundHere[0]?.node_id || nodes[0]?.node_id || ''));
    if (isNode) void listSessions('', 50).then(setSessions);
    else setSource('sample');
  }, [open, presetId, presetTarget]);

  useEffect(() => {
    if (!open) return undefined;
    const handler = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [open, onClose]);

  const run = async () => {
    if (!nodeId) return;
    setLoading(true); setError('');
    try {
      setResult(await previewPrompt({
        node_id: nodeId, preset_id: presetId, ...draft,
        fragments: Object.keys(fragments).length ? fragments : undefined,
        session_id: source === 'session' ? sessionId || undefined : undefined,
        sample_input: source === 'sample' ? sample : '',
      }));
    } catch (err) {
      setResult(null);
      setError(err instanceof PromptApiError ? `${err.status === 422 ? '校验失败：' : ''}${err.message}` : errorText(err, '预览失败'));
    } finally {
      setLoading(false);
    }
  };

  if (!open) return null;
  const kinds = result ? [...new Set(result.segments.map((segment) => segment.kind))] : [];

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-[var(--duties-overlay)]" onMouseDown={onClose}>
      <aside
        aria-label="提示词预览"
        aria-modal="true"
        className="flex h-full w-full max-w-[40rem] flex-col border-l border-[var(--duties-border)] bg-[var(--duties-panel)] shadow-xl"
        onMouseDown={(event) => event.stopPropagation()}
        role="dialog"
      >
        <div className="flex items-center justify-between border-b border-[var(--duties-border)] px-3 py-2">
          <div>
            <p className="font-mono text-[0.55rem] uppercase tracking-[0.18em] text-[var(--duties-tertiary)]">预览 · {presetId}</p>
            <h2 className="font-mono text-sm font-semibold tracking-[-0.03em]">拼装结果</h2>
          </div>
          <button aria-label="关闭预览" className="p-1 text-[var(--duties-tertiary)] hover:bg-[var(--duties-muted)] hover:text-[var(--duties-text)]" onClick={onClose} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>
        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <FieldLabel>按哪个节点拼装</FieldLabel>
              <SelectInput aria-label="预览节点" onChange={(e) => setNodeId(e.target.value)} value={nodeId}>
                {!nodes.length && <option value="">没有使用这类预设的节点</option>}
                {nodes.map((row) => (
                  <option key={row.node_id} value={row.node_id}>{row.node_id}{row.preset === presetId ? '（绑定本预设）' : ''}</option>
                ))}
              </SelectInput>
            </div>
            <div>
              <FieldLabel>上下文</FieldLabel>
              <SelectInput aria-label="预览上下文" disabled={!isNode} onChange={(e) => setSource(e.target.value === 'session' ? 'session' : 'sample')} value={source}>
                <option value="sample">{isNode ? '示例输入' : '示例绘图请求'}</option>
                {isNode && <option value="session">真实会话（只读历史）</option>}
              </SelectInput>
            </div>
          </div>
          {source === 'sample' ? (
            <div>
              <FieldLabel>{isNode ? '示例输入（本轮用户消息）' : '示例绘图请求（按同一规则匹配已录入角色）'}</FieldLabel>
              <textarea
                aria-label="示例输入"
                className="w-full resize-y border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2 font-mono text-xs leading-5 text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]"
                onChange={(e) => setSample(e.target.value)}
                rows={3}
                value={sample}
              />
            </div>
          ) : (
            <div>
              <FieldLabel>会话</FieldLabel>
              <SelectInput aria-label="预览会话" onChange={(e) => setSessionId(e.target.value)} value={sessionId}>
                <option value="">请选择会话</option>
                {sessions.map((row) => (
                  <option key={row.session_id} value={row.session_id}>{row.channel} · {row.conversation_key || row.session_id} · {row.updated_at.slice(0, 16).replace('T', ' ')}</option>
                ))}
              </SelectInput>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-2">
            <Button disabled={loading || !nodeId || (source === 'session' && !sessionId)} onClick={() => void run()} variant="primary">{loading ? '生成中…' : '生成预览'}</Button>
            <span className="text-[0.65rem] leading-5 text-[var(--duties-tertiary)]">使用本页未保存的草稿；不调用模型、不写入会话。</span>
          </div>
          {error && <p className="border border-[var(--duties-danger)] p-2 text-xs leading-5 text-[var(--duties-danger)]" role="alert">{error}</p>}
          {result && (
            <>
              <div className="border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2 text-xs leading-5 text-[var(--duties-secondary)]">
                <p>共 {result.summary.messages} 条消息 · 约 {result.summary.tokens_est} tokens · 合并相邻同角色条目：{result.preset.merge_adjacent_roles ? '开' : '关'}</p>
                <p className="text-[var(--duties-tertiary)]">不含工具定义：{result.tools.note || '工具定义由 engine 在请求时序列化，预览未包含'}</p>
                {result.warnings.map((text) => <p className="text-[var(--duties-warning)]" key={text}>{text}</p>)}
              </div>
              <div className="flex flex-wrap gap-2" aria-label="来源图例">
                {kinds.map((kind) => (
                  <span className="ple-badge ple-src" data-kind={kind} key={kind}>{segmentLabel(kind)}</span>
                ))}
              </div>
              <ol className="space-y-2">
                {result.messages.map((message) => {
                  const segments = result.segments.filter((segment) => segment.message_index === message.index);
                  return (
                    <li className="border border-[var(--duties-border)] bg-[var(--duties-bg)]" key={message.index}>
                      <div className="flex flex-wrap items-center gap-2 border-b border-[var(--duties-border)] px-2 py-1 font-mono text-[0.65rem] text-[var(--duties-tertiary)]">
                        <span className="font-semibold text-[var(--duties-text)]">#{message.index}</span>
                        <span className={`ple-role ${message.role}`}>{message.role}</span>
                        <span>{message.chars} 字 · ~{message.tokens_est} tokens</span>
                        {message.dynamic && <span>动态区</span>}
                        {message.multimodal && <span>含图片</span>}
                      </div>
                      <pre className="max-h-[28rem] overflow-auto whitespace-pre-wrap break-words p-2 font-mono text-xs leading-5 text-[var(--duties-text)]">
                        {splitMessageBySegments(message.content, segments).map((part, index) => {
                          const target = part.segment ? segmentEntryKey(part.segment, entries) : '';
                          if (!part.segment) return <span key={index}>{part.text}</span>;
                          const title = `${segmentLabel(part.segment.kind)}${part.segment.label ? `：${part.segment.label}` : ''}${target ? '（点击跳到条目）' : ''}`;
                          return target
                            ? (
                              <span
                                className="ple-seg ple-src"
                                data-kind={part.segment.kind}
                                key={index}
                                onClick={() => onJump(target)}
                                onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onJump(target); } }}
                                role="button"
                                tabIndex={0}
                                title={title}
                              >{part.text}</span>
                            )
                            : <span className="ple-seg ple-src" data-kind={part.segment.kind} key={index} title={title}>{part.text}</span>;
                        })}
                      </pre>
                    </li>
                  );
                })}
              </ol>
            </>
          )}
        </div>
      </aside>
    </div>
  );
};
