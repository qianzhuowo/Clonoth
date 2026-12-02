// 「提示词」页的导入酒馆（SillyTavern）预设对话框：上传 / 粘贴 JSON → 转换预览（条目 + 说明 / 警告）→ 保存为私有预设。
// 转换只在后端做一次（POST /prompts/import，engine/prompt_presets_st.py）；本组件不解析酒馆格式。
import { useEffect, useState } from 'react';

import {
  PromptApiError, previewStImport, saveStImport,
  type PresetEntryData, type PromptBinding, type PromptTargetSpec, type StImportPreview,
} from '../../../api/supervisor/prompts';
import { errorText, notify } from '../../../store/toastStore';
import { Button, Icon } from '../../common';
import { FieldLabel, SelectInput, TextInput } from './settingsPagePrimitives';

interface PromptImportDialogProps {
  open: boolean;
  onClose: () => void;
  targets: Record<string, PromptTargetSpec>;
  bindings: PromptBinding[];
  existingIds: string[];
  onImported: (id: string, target: string) => void;
}

const TEXTAREA = 'w-full resize-y border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2 font-mono text-xs leading-5 text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]';
const BADGE = 'border border-[var(--duties-border)] px-1.5 py-0.5 font-mono text-[0.6rem] text-[var(--duties-secondary)]';

const idFromFileName = (name: string) => {
  const stem = name.replace(/\.json$/i, '').replace(/[^A-Za-z0-9_.-]+/g, '_').replace(/^[._-]+|_+$/g, '');
  return stem ? `st_${stem}`.slice(0, 64) : 'st_import';
};

const entryLabel = (entry: PresetEntryData) => {
  if (entry.slot) return { title: entry.slot === 'history' ? '会话历史' : entry.slot, meta: `槽位 · ${entry.slot}` };
  const bits = [entry.role || 'system', entry.id || ''];
  if (typeof entry.depth === 'number') bits.push(`depth ${entry.depth}`);
  if (entry.enabled === false) bits.push('停用');
  return { title: entry.name || entry.id || '', meta: bits.join(' · ') };
};

const Section = ({ title, count, children, tone }: { title: string; count?: number; children: React.ReactNode; tone?: 'warning' }) => (
  <div className={`border p-2 ${tone === 'warning' ? 'border-[var(--duties-warning)]' : 'border-[var(--duties-border)]'}`}>
    <p className={`mb-1 text-xs font-semibold ${tone === 'warning' ? 'text-[var(--duties-warning)]' : 'text-[var(--duties-secondary)]'}`}>
      {title}{count !== undefined ? `（${count}）` : ''}
    </p>
    {children}
  </div>
);

export const PromptImportDialog = ({ open, onClose, targets, bindings, existingIds, onImported }: PromptImportDialogProps) => {
  const [text, setText] = useState('');
  const [fileName, setFileName] = useState('');
  const [presetId, setPresetId] = useState('st_import');
  const [name, setName] = useState('');
  const [target, setTarget] = useState('node');
  const [bindNode, setBindNode] = useState('');
  const [result, setResult] = useState<StImportPreview | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return undefined;
    const handler = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [open, onClose]);

  // 输入一变，旧的转换结果就不再对应，必须重新预览才能保存。
  useEffect(() => { setResult(null); setError(''); }, [text, presetId, name, target]);

  if (!open) return null;
  const nodes = bindings.filter((row) => row.editable && !row.error && (row.target || 'node') === target);
  const idTaken = existingIds.includes(presetId.trim());

  const pickFile = async (file: File | undefined) => {
    if (!file) return;
    setText(await file.text());
    setFileName(file.name);
    setPresetId(idFromFileName(file.name));
    setName(file.name.replace(/\.json$/i, ''));
  };

  const body = () => ({ source: text, preset_id: presetId.trim(), name: name.trim(), target });

  const run = async () => {
    setBusy(true); setError('');
    try {
      setResult(await previewStImport(body()));
    } catch (err) {
      setResult(null);
      setError(err instanceof PromptApiError ? err.message : errorText(err, '转换失败'));
    } finally {
      setBusy(false);
    }
  };

  const save = async () => {
    const row = bindings.find((b) => b.node_id === bindNode);
    setBusy(true); setError('');
    try {
      const saved = await saveStImport({ ...body(), bind: row ? { node_id: row.node_id, revision: row.revision } : undefined });
      notify.success(saved.bound ? `已导入预设 ${saved.id}，${saved.bound.node_id} 已改用它` : `已导入预设 ${saved.id}`);
      onImported(saved.id, target);
      setText(''); setFileName(''); setResult(null); setBindNode('');
    } catch (err) {
      if (err instanceof PromptApiError && err.status === 409) setError(`${err.message}（预设 id 冲突或节点已被其他地方修改）`);
      else setError(err instanceof PromptApiError ? err.message : errorText(err, '保存失败'));
    } finally {
      setBusy(false);
    }
  };

  const report = result?.report;
  const entries = (result?.preset.entries || []) as PresetEntryData[];

  return (
    <div className="fixed inset-0 z-50 flex items-stretch justify-center bg-[var(--duties-overlay)] sm:items-center sm:p-4" onMouseDown={onClose}>
      <section
        aria-label="导入酒馆预设"
        aria-modal="true"
        className="flex max-h-full w-full max-w-[64rem] flex-col border border-[var(--duties-border)] bg-[var(--duties-panel)] shadow-xl"
        onMouseDown={(event) => event.stopPropagation()}
        role="dialog"
      >
        <div className="flex items-center justify-between border-b border-[var(--duties-border)] px-3 py-2">
          <div>
            <p className="font-mono text-[0.55rem] uppercase tracking-[0.18em] text-[var(--duties-tertiary)]">SillyTavern → 预设</p>
            <h2 className="font-mono text-sm font-semibold tracking-[-0.03em]">导入酒馆预设</h2>
          </div>
          <button aria-label="关闭导入" className="p-1 text-[var(--duties-tertiary)] hover:bg-[var(--duties-muted)] hover:text-[var(--duties-text)]" onClick={onClose} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        <div className="grid min-h-0 flex-1 gap-3 overflow-y-auto p-3 lg:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]">
          <div className="space-y-3">
            <p className="text-xs leading-5 text-[var(--duties-secondary)]">
              一次性把酒馆的 Chat Completion 预设（或 Prompt Manager 导出文件）转换成本系统的预设，保存为私有文件；之后与其他预设一样编辑。
              世界书、角色卡等标记位不转换，采样参数不导入，详见右侧说明。
            </p>
            <div>
              <FieldLabel>预设 JSON</FieldLabel>
              <label className="mb-1 flex cursor-pointer items-center gap-2 border border-dashed border-[var(--duties-border)] p-2 text-xs text-[var(--duties-secondary)] hover:border-[var(--duties-text)]">
                <Icon name="upload_file" size={16} />
                <span className="min-w-0 flex-1 truncate">{fileName || '选择 .json 文件…'}</span>
                <input accept=".json,application/json" aria-label="选择酒馆预设文件" className="sr-only" onChange={(e) => void pickFile(e.target.files?.[0])} type="file" />
              </label>
              <textarea aria-label="粘贴酒馆预设 JSON" className={TEXTAREA} onChange={(e) => setText(e.target.value)} placeholder="或在这里粘贴 JSON" rows={7} spellCheck={false} value={text} />
            </div>
            <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-1 xl:grid-cols-2">
              <div>
                <FieldLabel>新预设 id</FieldLabel>
                <TextInput aria-label="导入预设 id" onChange={(e) => setPresetId(e.target.value)} value={presetId} />
                {idTaken && <p className="mt-1 text-[0.65rem] text-[var(--duties-danger)]">已有同 id 的预设，请换一个</p>}
              </div>
              <div>
                <FieldLabel>名称</FieldLabel>
                <TextInput aria-label="导入预设名称" onChange={(e) => setName(e.target.value)} placeholder="默认 = id" value={name} />
              </div>
              <div>
                <FieldLabel>类型（target）</FieldLabel>
                <SelectInput aria-label="导入预设 target" onChange={(e) => { setTarget(e.target.value); setBindNode(''); }} value={target}>
                  {Object.entries(targets).map(([key, spec]) => <option key={key} value={key}>{spec.label ? `${spec.label}（${key}）` : key}</option>)}
                </SelectInput>
              </div>
              <div>
                <FieldLabel>保存后绑定节点（可选）</FieldLabel>
                <SelectInput aria-label="导入后绑定节点" onChange={(e) => setBindNode(e.target.value)} value={bindNode}>
                  <option value="">不绑定</option>
                  {nodes.map((row) => <option key={row.node_id} value={row.node_id}>{row.node_id}（现为 {row.preset}）</option>)}
                </SelectInput>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Button disabled={busy || !text.trim() || !presetId.trim()} onClick={() => void run()} variant={result ? undefined : 'primary'}>
                {busy && !result ? '转换中…' : '转换预览'}
              </Button>
              <Button disabled={busy || !result?.ok} onClick={() => void save()} variant={result?.ok ? 'primary' : undefined}>
                {busy && result ? '保存中…' : bindNode ? `保存并绑定 ${bindNode}` : '保存为私有预设'}
              </Button>
            </div>
            {error && <p className="border border-[var(--duties-danger)] p-2 text-xs leading-5 text-[var(--duties-danger)]" role="alert">{error}</p>}
          </div>

          <div className="min-w-0 space-y-2" aria-label="转换结果">
            {!result ? (
              <p className="border border-dashed border-[var(--duties-border)] p-4 text-xs leading-5 text-[var(--duties-tertiary)]">
                转换预览会列出得到的条目、未转换的标记位、宏映射与被忽略的字段；不写任何文件。
              </p>
            ) : (
              <>
                {result.error && <p className="border border-[var(--duties-danger)] p-2 text-xs leading-5 text-[var(--duties-danger)]" role="alert">未通过预设校验：{result.error}</p>}
                {result.exists && <p className="border border-[var(--duties-danger)] p-2 text-xs text-[var(--duties-danger)]">预设 {presetId} 已存在，保存会被拒绝（409）。</p>}
                {report && (
                  <>
                    <Section title="条目" count={entries.length}>
                      <ol className="space-y-1">
                        {entries.map((entry, index) => {
                          const label = entryLabel(entry);
                          return (
                            <li className={`flex items-start gap-2 border px-2 py-1 ${entry.slot ? 'border-dashed border-[var(--duties-border)]' : 'border-[var(--duties-border)] bg-[var(--duties-bg)]'} ${entry.enabled === false ? 'opacity-60' : ''}`} key={`${index}-${entry.id || entry.slot}`}>
                              <span className="w-5 shrink-0 text-right font-mono text-[0.6rem] text-[var(--duties-tertiary)]">{index + 1}</span>
                              {entry.slot && <Icon className="mt-0.5 text-[var(--duties-tertiary)]" name="lock" size={12} />}
                              <span className="min-w-0 flex-1">
                                <span className="block truncate text-xs font-semibold">{label.title}</span>
                                <span className="block truncate font-mono text-[0.6rem] text-[var(--duties-tertiary)]">{label.meta}</span>
                                {typeof entry.content === 'string' && entry.content.trim() && (
                                  <span className="mt-0.5 block truncate font-mono text-[0.6rem] text-[var(--duties-secondary)]">{entry.content.trim().slice(0, 160)}</span>
                                )}
                              </span>
                            </li>
                          );
                        })}
                      </ol>
                    </Section>
                    <Section title="顺序与合并">
                      <p className="text-[0.7rem] leading-5 text-[var(--duties-secondary)]">{report.order_source}</p>
                      <p className="mt-1 text-[0.7rem] leading-5 text-[var(--duties-secondary)]">{report.merge_note}</p>
                    </Section>
                    {report.warnings.length > 0 && (
                      <Section count={report.warnings.length} title="警告" tone="warning">
                        <ul className="list-disc space-y-0.5 pl-4 text-[0.7rem] leading-5">{report.warnings.map((w) => <li key={w}>{w}</li>)}</ul>
                      </Section>
                    )}
                    {report.skipped_markers.length > 0 && (
                      <Section count={report.skipped_markers.length} title="未转换的标记位（本系统没有对应内容）">
                        <ul className="flex flex-wrap gap-1">
                          {report.skipped_markers.map((m) => (
                            <li className={BADGE} key={m.identifier} title={m.name}>{m.identifier} · {m.meaning}{m.enabled ? '' : '（停用）'}</li>
                          ))}
                        </ul>
                      </Section>
                    )}
                    {(report.macros_unmapped.length > 0 || report.macros_mapped.length > 0) && (
                      <Section title="宏">
                        {report.macros_unmapped.length > 0 && (
                          <>
                            <p className="text-[0.7rem] text-[var(--duties-warning)]">无法映射，原样保留（会按原文发给模型）：</p>
                            <ul className="mb-1 space-y-0.5 font-mono text-[0.65rem]">
                              {report.macros_unmapped.map((m) => <li key={`${m.entry_id}${m.macro}`}>{m.entry_id}：{m.macro}{m.count > 1 ? ` ×${m.count}` : ''}</li>)}
                            </ul>
                          </>
                        )}
                        {report.macros_mapped.length > 0 && (
                          <ul className="space-y-0.5 font-mono text-[0.65rem] text-[var(--duties-secondary)]">
                            {report.macros_mapped.map((m) => <li key={`${m.entry_id}${m.macro}`}>{m.entry_id}：{m.macro} → {m.to}{m.count > 1 ? ` ×${m.count}` : ''}</li>)}
                          </ul>
                        )}
                      </Section>
                    )}
                    {report.notes.length > 0 && (
                      <Section count={report.notes.length} title="说明">
                        <ul className="list-disc space-y-0.5 pl-4 text-[0.7rem] leading-5 text-[var(--duties-secondary)]">{report.notes.map((n) => <li key={n}>{n}</li>)}</ul>
                      </Section>
                    )}
                    {report.ignored_fields.length > 0 && (
                      <details className="border border-[var(--duties-border)] p-2">
                        <summary className="cursor-pointer text-xs font-semibold text-[var(--duties-secondary)]">未导入的预设字段（{report.ignored_fields.length}，采样参数、模型与接口设置等）</summary>
                        <p className="mt-1 break-words font-mono text-[0.6rem] leading-5 text-[var(--duties-tertiary)]">{report.ignored_fields.join(', ')}</p>
                      </details>
                    )}
                  </>
                )}
              </>
            )}
          </div>
        </div>
      </section>
    </div>
  );
};
