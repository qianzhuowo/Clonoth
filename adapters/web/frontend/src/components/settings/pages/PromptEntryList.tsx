// 提示词页右栏的条目列表：拖拽 / ▲▼ 排序、启停、展开编辑（名称、id、role、内容或引用片段）、
// 片段就地编辑（保存 / 恢复默认 / 删除）、槽位说明与槽位片段位、depth/scope 高级字段。
// 条目的规则判断都在 promptPresetDraft.ts（按预设 target 的词表）。
import { useEffect, useRef, useState } from 'react';

import {
  PromptApiError, deleteFragment, getFragment, saveFragment,
  type PresetEntryData, type PromptFragmentRow, type PromptRole, type PromptTargetSpec, type TargetSlotPart,
} from '../../../api/supervisor/prompts';
import { useUnsavedChanges } from '../../../hooks/useUnsavedChanges';
import { errorText, notify } from '../../../store/toastStore';
import { Button, Icon } from '../../common';
import {
  SLOT_HISTORY, canDelete, canMove, canToggle, isSlot, moveEntry, sectionOf, slotSpecOf, toggleEntry, type DraftEntry,
} from './promptPresetDraft';
import { FieldLabel, SelectInput, TextInput } from './settingsPagePrimitives';

const ROLE_LABELS: Record<PromptRole, string> = { system: 'system · 系统', user: 'user · 用户', assistant: 'assistant · 助手' };
const TEXTAREA_CLASS = 'w-full resize-y border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2 font-mono text-xs leading-5 text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)] disabled:opacity-70';
const BADGE_CLASS = 'border border-[var(--duties-border)] px-1.5 py-0.5 font-mono text-[0.6rem] text-[var(--duties-secondary)]';
const ICON_BUTTON_CLASS = 'inline-flex h-8 w-8 items-center justify-center border border-[var(--duties-border)] text-[var(--duties-secondary)] hover:border-[var(--duties-text)] hover:text-[var(--duties-text)] disabled:cursor-not-allowed disabled:opacity-40';

function slotTitle(entry: PresetEntryData, target: PromptTargetSpec | undefined): string {
  if (entry.slot === SLOT_HISTORY) return '会话历史';
  const section = sectionOf(entry);
  if (section) return `静态 section：${section}`;
  const spec = slotSpecOf(entry, target);
  return spec ? spec.label : `槽位 ${entry.slot}`;
}

function slotNote(entry: PresetEntryData, target: PromptTargetSpec | undefined): string {
  const spec = slotSpecOf(entry, target);
  if (entry.slot === SLOT_HISTORY) return `${spec?.label || '会话历史'}：必须且只能出现一次，不能停用；本轮输入与 dynamic 条目固定紧跟其后。`;
  if (sectionOf(entry)) return `${spec?.label || '静态 section'}：由插件/引擎在这里渲染内容（为空时不出现），只能放在会话历史之前，不能停用。`;
  const fixed = [spec?.required ? '必须出现' : '', spec?.can_disable ? '' : '不能停用', target?.ordered_slots ? '与其它槽位的先后顺序固定' : ''].filter(Boolean).join('、');
  return `${spec?.note || ''}${fixed ? `（${fixed}）` : ''}`;
}

interface EntryListProps {
  entries: DraftEntry[];
  onChange: (entries: DraftEntry[]) => void;
  readOnly: boolean;
  target: PromptTargetSpec | undefined;
  fragments: PromptFragmentRow[];
  issues: Record<string, string[]>;
  focusKey: string;
  onFragmentDraft: (name: string, content: string | undefined) => void;
  onFragmentSaved: () => void;
}

export const PromptEntryList = ({ entries, onChange, readOnly, target, fragments, issues, focusKey, onFragmentDraft, onFragmentSaved }: EntryListProps) => {
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [dragFrom, setDragFrom] = useState<number | null>(null);
  const [dragOver, setDragOver] = useState<number | null>(null);
  const rowRefs = useRef(new Map<string, HTMLLIElement>());

  useEffect(() => {
    if (!focusKey) return;
    setExpanded((current) => new Set(current).add(focusKey));
    rowRefs.current.get(focusKey)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }, [focusKey]);

  const toggleExpanded = (key: string) => setExpanded((current) => {
    const next = new Set(current);
    if (next.has(key)) next.delete(key); else next.add(key);
    return next;
  });
  const patch = (key: string, data: PresetEntryData) => onChange(entries.map((entry) => (entry.key === key ? { ...entry, data } : entry)));
  const move = (from: number, to: number) => onChange(moveEntry(entries, from, to, target));
  const remove = (key: string) => onChange(entries.filter((entry) => entry.key !== key));

  return (
    <ol className="space-y-2" aria-label="预设条目">
      {entries.map((entry, index) => {
        const data = entry.data;
        const slot = isSlot(data);
        const open = expanded.has(entry.key);
        const enabled = data.enabled !== false;
        const entryIssues = issues[entry.key] || [];
        const parts = slot ? slotSpecOf(data, target)?.parts || [] : [];
        const meta = slot ? `槽位${parts.length ? ` · ${parts.map((part) => `${part.label} ${data.fragments?.[part.key] ?? '（停用）'}`).join(' · ')}` : ''}`
          : `${data.role || 'system'} · ${data.id || '（无 id）'}${data.fragment !== undefined ? ` · 片段 ${data.fragment || '（未选）'}` : ''}${data.scope === 'dynamic' ? ' · dynamic' : ''}${data.depth !== undefined ? ` · depth ${data.depth}` : ''}`;
        return (
          <li
            className={`border bg-[var(--duties-bg)] ${focusKey === entry.key ? 'border-[var(--duties-accent)]' : entryIssues.length ? 'border-[var(--duties-danger)]' : 'border-[var(--duties-border)]'} ${dragOver === index && dragFrom !== index ? 'outline outline-2 outline-[var(--duties-text)]' : ''} ${enabled ? '' : 'opacity-60'}`}
            data-entry-key={entry.key}
            key={entry.key}
            onDragOver={(event) => { if (dragFrom !== null) { event.preventDefault(); setDragOver(index); } }}
            onDrop={(event) => { event.preventDefault(); if (dragFrom !== null) move(dragFrom, index); setDragFrom(null); setDragOver(null); }}
            ref={(el) => { if (el) rowRefs.current.set(entry.key, el); else rowRefs.current.delete(entry.key); }}
          >
            <div className="flex flex-wrap items-center gap-2 p-2">
              <span
                aria-label="拖动排序"
                className={`select-none px-1 font-mono text-sm text-[var(--duties-tertiary)] ${readOnly ? '' : 'cursor-grab'}`}
                draggable={!readOnly}
                onDragEnd={() => { setDragFrom(null); setDragOver(null); }}
                onDragStart={(event) => { setDragFrom(index); event.dataTransfer.effectAllowed = 'move'; }}
                title={readOnly ? '' : '拖动排序'}
              >⋮⋮</span>
              <input
                aria-label={`启用 ${slot ? slotTitle(data, target) : data.name || data.id}`}
                checked={enabled}
                className="h-4 w-4 accent-[var(--duties-text)]"
                disabled={readOnly || !canToggle(data, target)}
                onChange={() => onChange(toggleEntry(entries, entry.key, target))}
                title={canToggle(data, target) ? '启用 / 停用' : '这个槽位不能停用'}
                type="checkbox"
              />
              <button className="min-w-0 flex-1 text-left" onClick={() => toggleExpanded(entry.key)} type="button">
                <span className="flex flex-wrap items-center gap-2">
                  {slot && <Icon className="text-[var(--duties-tertiary)]" name="bookmark" size={14} />}
                  <span className="font-mono text-xs font-semibold text-[var(--duties-text)]">{slot ? slotTitle(data, target) : data.name || data.id || '未命名条目'}</span>
                  {!slot && data.fragment !== undefined && <span className={BADGE_CLASS}>片段</span>}
                  {entryIssues.length > 0 && <Icon className="text-[var(--duties-danger)]" name="error" size={14} />}
                </span>
                <span className="mt-0.5 block truncate font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{meta}</span>
              </button>
              <div className="flex items-center gap-1">
                <button aria-label="上移" className={ICON_BUTTON_CLASS} disabled={readOnly || !canMove(entries, index, index - 1, target)} onClick={() => move(index, index - 1)} type="button">▲</button>
                <button aria-label="下移" className={ICON_BUTTON_CLASS} disabled={readOnly || !canMove(entries, index, index + 1, target)} onClick={() => move(index, index + 1)} type="button">▼</button>
                <button aria-label={open ? '收起' : '展开编辑'} className={ICON_BUTTON_CLASS} onClick={() => toggleExpanded(entry.key)} type="button">
                  <Icon name={slot && !parts.length ? 'info' : 'edit'} size={15} />
                </button>
                {canDelete(data, target) && !readOnly && (
                  <button aria-label="删除条目" className={`${ICON_BUTTON_CLASS} hover:text-[var(--duties-danger)]`} onClick={() => remove(entry.key)} type="button">
                    <Icon name="delete" size={15} />
                  </button>
                )}
              </div>
            </div>
            {entryIssues.length > 0 && (
              <ul className="px-3 pb-2 text-xs leading-5 text-[var(--duties-danger)]">{entryIssues.map((text) => <li key={text}>{text}</li>)}</ul>
            )}
            {open && (slot
              ? (
                <div className="space-y-3 border-t border-[var(--duties-border)] p-3">
                  <p className="text-xs leading-5 text-[var(--duties-secondary)]">{slotNote(data, target)}</p>
                  {parts.map((part) => (
                    <SlotPartEditor
                      fragments={fragments}
                      key={part.key}
                      onChange={(value) => patch(entry.key, { ...data, fragments: { ...(data.fragments || {}), [part.key]: value } })}
                      onFragmentDraft={onFragmentDraft}
                      onFragmentSaved={onFragmentSaved}
                      part={part}
                      readOnly={readOnly}
                      value={data.fragments?.[part.key]}
                    />
                  ))}
                </div>
              )
              : (
                <EntryEditor
                  data={data}
                  fragments={fragments}
                  onChange={(next) => patch(entry.key, next)}
                  onFragmentDraft={onFragmentDraft}
                  onFragmentSaved={onFragmentSaved}
                  readOnly={readOnly}
                  roles={target?.roles || ['system', 'user', 'assistant']}
                  rules={target?.entry.rules || []}
                />
              ))}
          </li>
        );
      })}
    </ol>
  );
};

interface SlotPartProps {
  part: TargetSlotPart;
  value: string | null | undefined;
  onChange: (value: string | null) => void;
  readOnly: boolean;
  fragments: PromptFragmentRow[];
  onFragmentDraft: (name: string, content: string | undefined) => void;
  onFragmentSaved: () => void;
}

/** 槽位的一个片段位：选/填片段名，可选位可停用（写 null），就地编辑引用的片段。 */
const SlotPartEditor = ({ part, value, onChange, readOnly, fragments, onFragmentDraft, onFragmentSaved }: SlotPartProps) => {
  const name = typeof value === 'string' ? value : '';
  const disabled = value === null;
  const known = fragments.some((row) => row.name === name);
  return (
    <div className="space-y-2 border border-[var(--duties-border)] p-2">
      <div className="flex flex-wrap items-center gap-3">
        <span className="text-xs font-semibold text-[var(--duties-text)]">{part.label}</span>
        {part.optional && (
          <label className="flex items-center gap-1 text-xs text-[var(--duties-secondary)]">
            <input checked={!disabled} className="accent-[var(--duties-text)]" disabled={readOnly} onChange={(e) => onChange(e.target.checked ? part.default : null)} type="checkbox" />
            启用
          </label>
        )}
        {part.placeholders?.length ? <span className="font-mono text-[0.65rem] text-[var(--duties-tertiary)]">必须包含 {part.placeholders.join('、')}</span> : null}
      </div>
      {!disabled && (
        <>
          <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
            <SelectInput aria-label={`${part.label} 引用的片段`} disabled={readOnly} onChange={(e) => onChange(e.target.value)} value={known ? name : ''}>
              {!known && <option value="">{name ? `${name}（新片段）` : '请选择片段'}</option>}
              {fragments.map((row) => <option key={row.name} value={row.name}>{row.name}{row.source === 'missing' ? '（缺失）' : ''}</option>)}
            </SelectInput>
            <TextInput aria-label={`${part.label} 片段名`} disabled={readOnly} onChange={(e) => onChange(e.target.value.trim())} value={name} />
          </div>
          {name && <FragmentEditor name={name} onDraft={onFragmentDraft} onSaved={onFragmentSaved} />}
        </>
      )}
    </div>
  );
};

interface EntryEditorProps {
  data: PresetEntryData;
  onChange: (data: PresetEntryData) => void;
  readOnly: boolean;
  roles: PromptRole[];
  rules: string[];
  fragments: PromptFragmentRow[];
  onFragmentDraft: (name: string, content: string | undefined) => void;
  onFragmentSaved: () => void;
}

const EntryEditor = ({ data, onChange, readOnly, roles, rules, fragments, onFragmentDraft, onFragmentSaved }: EntryEditorProps) => {
  const usesFragment = data.fragment !== undefined;
  const set = (patch: Partial<PresetEntryData>) => {
    const next: PresetEntryData = { ...data, ...patch };
    for (const key of Object.keys(patch) as Array<keyof PresetEntryData>) if (patch[key] === undefined) delete next[key];
    onChange(next);
  };
  const switchSource = (fragment: boolean) => {
    if (fragment === usesFragment) return;
    set(fragment ? { content: undefined, fragment: fragments[0]?.name || '' } : { fragment: undefined, content: '' });
  };
  const knownFragment = fragments.some((row) => row.name === data.fragment);

  return (
    <div className="space-y-3 border-t border-[var(--duties-border)] p-3">
      <div className="grid gap-3 sm:grid-cols-3">
        <div>
          <FieldLabel>名称</FieldLabel>
          <TextInput disabled={readOnly} onChange={(e) => set({ name: e.target.value })} value={data.name || ''} />
        </div>
        <div>
          <FieldLabel>id</FieldLabel>
          <TextInput disabled={readOnly} onChange={(e) => set({ id: e.target.value })} value={data.id || ''} />
        </div>
        <div>
          <FieldLabel>role</FieldLabel>
          <SelectInput aria-label="role" disabled={readOnly} onChange={(e) => set({ role: e.target.value as PromptRole })} value={data.role || 'system'}>
            {roles.map((role) => <option key={role} value={role}>{ROLE_LABELS[role] || role}</option>)}
          </SelectInput>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-4 text-xs text-[var(--duties-secondary)]">
        <span>内容来源</span>
        <label className="flex items-center gap-1"><input checked={!usesFragment} className="accent-[var(--duties-text)]" disabled={readOnly} onChange={() => switchSource(false)} type="radio" />直接填写</label>
        <label className="flex items-center gap-1"><input checked={usesFragment} className="accent-[var(--duties-text)]" disabled={readOnly} onChange={() => switchSource(true)} type="radio" />引用片段</label>
      </div>
      {usesFragment ? (
        <div className="space-y-2">
          <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
            <div>
              <FieldLabel>引用的片段</FieldLabel>
              <SelectInput aria-label="引用的片段" disabled={readOnly} onChange={(e) => set({ fragment: e.target.value })} value={knownFragment ? data.fragment : ''}>
                {!knownFragment && <option value="">{data.fragment ? `${data.fragment}（新片段）` : '请选择片段'}</option>}
                {fragments.map((row) => <option key={row.name} value={row.name}>{row.name}{row.source === 'missing' ? '（缺失）' : ''}</option>)}
              </SelectInput>
            </div>
            <div>
              <FieldLabel>或填写片段名（可分级，如 persona/cat）</FieldLabel>
              <TextInput disabled={readOnly} onChange={(e) => set({ fragment: e.target.value.trim() })} value={data.fragment || ''} />
            </div>
          </div>
          {data.fragment && <FragmentEditor name={data.fragment} onDraft={onFragmentDraft} onSaved={onFragmentSaved} />}
        </div>
      ) : (
        <div>
          <FieldLabel>内容</FieldLabel>
          <textarea aria-label="条目内容" className={TEXTAREA_CLASS} disabled={readOnly} onChange={(e) => set({ content: e.target.value })} rows={8} value={data.content || ''} />
        </div>
      )}
      <details className="border border-[var(--duties-border)] p-2">
        <summary className="cursor-pointer text-xs text-[var(--duties-secondary)]">高级：scope / depth</summary>
        <div className="mt-2 grid gap-3 sm:grid-cols-2">
          <div>
            <FieldLabel>scope</FieldLabel>
            <SelectInput disabled={readOnly} onChange={(e) => set({ scope: e.target.value === 'dynamic' ? 'dynamic' : undefined })} value={data.scope || 'static'}>
              <option value="static">static · 静态（可缓存）</option>
              <option value="dynamic">dynamic · 每轮动态区</option>
            </SelectInput>
          </div>
          <div>
            <FieldLabel>depth（留空 = 不倒插）</FieldLabel>
            <TextInput
              disabled={readOnly}
              inputMode="numeric"
              onChange={(e) => { const text = e.target.value.trim(); set({ depth: text === '' ? undefined : Number(text) }); }}
              value={data.depth === undefined ? '' : String(data.depth)}
            />
          </div>
        </div>
        {rules.length > 0 && <ul className="mt-2 list-disc pl-5 text-[0.65rem] leading-5 text-[var(--duties-tertiary)]">{rules.map((rule) => <li key={rule}>{rule}</li>)}</ul>}
      </details>
    </div>
  );
};

/** 就地编辑片段文件（独立保存，带 revision；改动同时作为预览草稿）。 */
const FragmentEditor = ({ name, onDraft, onSaved }: { name: string; onDraft: (name: string, content: string | undefined) => void; onSaved: () => void }) => {
  const [content, setContent] = useState('');
  const [saved, setSaved] = useState('');
  const [revision, setRevision] = useState('');
  const [meta, setMeta] = useState('');
  const [files, setFiles] = useState({ hasPrivate: false, hasTemplate: false, users: 0 });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [conflict, setConflict] = useState('');
  const [error, setError] = useState('');
  const dirty = !loading && content !== saved;
  useUnsavedChanges(dirty);

  const load = async () => {
    setLoading(true); setConflict(''); setError('');
    try {
      const row = await getFragment(name);
      setContent(row.content || ''); setSaved(row.content || ''); setRevision(row.revision);
      setFiles({ hasPrivate: row.has_private, hasTemplate: row.has_template, users: row.referenced_by.length });
      setMeta(`${row.source === 'private' ? '私有' : row.source === 'template' ? '模板' : row.source}${row.referenced_by.length ? ` · 被 ${row.referenced_by.join('、')} 引用` : ''}`);
    } catch (err) {
      if (err instanceof PromptApiError && err.status === 404) {
        setContent(''); setSaved(''); setRevision(''); setMeta('新片段：保存后创建私有文件');
        setFiles({ hasPrivate: false, hasTemplate: false, users: 0 });
      } else setError(errorText(err, '加载片段失败'));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void load(); }, [name]);
  useEffect(() => { onDraft(name, dirty ? content : undefined); }, [name, dirty, content]);
  useEffect(() => () => onDraft(name, undefined), [name]);

  const save = async (rev = revision) => {
    setSaving(true); setConflict(''); setError('');
    try {
      const result = await saveFragment(name, rev, content);
      setSaved(content); setRevision(result.revision);
      notify.success(`片段 ${name} 已保存`);
      onSaved();
    } catch (err) {
      if (err instanceof PromptApiError && err.status === 409) setConflict(String(err.detail.revision ?? ''));
      else setError(errorText(err, '保存片段失败'));
    } finally {
      setSaving(false);
    }
  };

  // 有模板：删私有文件 = 恢复默认；没有模板：只有没被任何预设引用时才能删（后端同样拒绝）。
  const removable = files.hasPrivate && (files.hasTemplate || files.users === 0);
  const remove = async () => {
    const restore = files.hasTemplate;
    if (dirty && !window.confirm('片段有未保存的修改，继续会丢弃它们。')) return;
    if (!window.confirm(restore ? `恢复片段 ${name} 的默认内容？将删除私有文件 ${name}.md，回到模板。` : `删除片段 ${name}？将删除文件 ${name}.md。`)) return;
    setError('');
    try {
      await deleteFragment(name, revision);
      notify.success(restore ? `片段 ${name} 已恢复默认` : `片段 ${name} 已删除`);
      onSaved();
      await load();
    } catch (err) {
      if (err instanceof PromptApiError && err.status === 409) { notify.error(`片段 ${name} 已被其他地方修改，已重新加载`); await load(); }
      else setError(errorText(err, '操作失败'));
    }
  };

  return (
    <div className="space-y-2 border border-dashed border-[var(--duties-border)] p-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-mono text-[0.65rem] text-[var(--duties-tertiary)]">片段 {name}.md{meta ? ` · ${meta}` : ''}{dirty ? ' · 未保存' : ''}</span>
        <span className="flex gap-1">
          {removable && <Button className="h-8" disabled={saving} onClick={() => void remove()} variant="danger">{files.hasTemplate ? '恢复默认' : '删除片段'}</Button>}
          <Button className="h-8" disabled={!dirty || saving} onClick={() => void save()}>{saving ? '保存中…' : '保存片段'}</Button>
        </span>
      </div>
      {conflict !== '' && <ConflictNotice onOverwrite={() => void save(conflict)} onReload={() => void load()} subject={`片段 ${name}`} />}
      {error && <p className="text-xs text-[var(--duties-danger)]">{error}</p>}
      <textarea aria-label={`片段 ${name} 内容`} className={TEXTAREA_CLASS} disabled={loading} onChange={(e) => setContent(e.target.value)} rows={8} value={loading ? '加载中…' : content} />
      <p className="text-[0.65rem] leading-5 text-[var(--duties-tertiary)]">片段被多个预设共用时，这里的修改对它们同时生效；未保存的修改会用于预览。</p>
    </div>
  );
};

export const ConflictNotice = ({ subject, onReload, onOverwrite }: { subject: string; onReload: () => void; onOverwrite: () => void }) => (
  <div className="flex flex-wrap items-center gap-2 border border-[var(--duties-warning)] bg-[var(--duties-bg)] p-2 text-xs text-[var(--duties-text)]" role="alert">
    <Icon className="text-[var(--duties-warning)]" name="warning" size={16} />
    <span className="min-w-0 flex-1">{subject} 已被其他地方修改。重新加载会丢弃本页的修改；覆盖会用本页内容替换磁盘上的新版本。</span>
    <Button className="h-8" onClick={onReload}>重新加载</Button>
    <Button className="h-8" onClick={onOverwrite} variant="danger">覆盖</Button>
  </div>
);
