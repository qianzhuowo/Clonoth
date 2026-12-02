// 设置「提示词」页的可视化结构编辑器：与绘图面板「提示词模板 · 请求结构」（plugins/draw/web/layout-editor.js）
// 同一套观感——共享样式 styles/prompt-layout.css（ple-*）。交互在这里用 React 实现：
// 分组（promptLayoutView.groupEntries）、按 role 着色、指针拖拽（含触屏）与键盘 ↑↓ 排序、启停、
// 就地编辑（条目字段、引用片段、槽位片段位）、多选批量、撤销、组折叠 / 整体折叠、未保存徽标。
// 规则判断都在纯逻辑模块（promptPresetDraft.ts 校验 / promptLayoutView.ts 分组与移动），这里只做呈现与事件。
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent, type ReactNode } from 'react';

import type { PresetEntryData, PromptFragmentRow, PromptRole, PromptTargetSpec, TargetSlotPart } from '../../../api/supervisor/prompts';
import { FragmentEditor } from './PromptFragmentEditor';
import {
  addToGroup, applyBatch, canPlace, entryKind, entryNotes, groupEntries, moveInView, moveWithinGroup, nodeGroupOf, placeSection, rangeKeys,
  type BatchAction, type ViewGroup,
} from './promptLayoutView';
import {
  SLOT_HISTORY, canDelete, canToggle, isNodeTarget, isSlot, sectionOf, slotSpecOf, toggleEntry, type DraftEntry,
} from './promptPresetDraft';

const ROLE_LABELS: Record<string, string> = { system: '系统', user: '用户', assistant: '助手', tool: '工具返回' };
const ROLE_OPTIONS: Record<PromptRole, string> = { system: 'system · 系统', user: 'user · 用户', assistant: 'assistant · 助手' };
const KIND_LABELS: Record<string, string> = { fragment: '片段', dynamic: '动态', slot_section: 'section', history: '槽位' };

const PencilIcon = () => (
  <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 20h9" /><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" /></svg>
);

const firstLine = (text: string | undefined) => (text || '').split('\n').map((line) => line.trim()).find(Boolean) || '';

function entryTitle(data: PresetEntryData, target?: PromptTargetSpec): string {
  if (data.slot === SLOT_HISTORY) return '会话历史';
  const section = sectionOf(data);
  if (section) return section;
  if (isSlot(data)) return slotSpecOf(data, target)?.label || `槽位 ${data.slot}`;
  return data.name || data.id || '未命名条目';
}

function slotNote(data: PresetEntryData, target?: PromptTargetSpec): string {
  const spec = slotSpecOf(data, target);
  if (data.slot === SLOT_HISTORY) return '必须且只能出现一次，不能停用；本轮输入固定紧跟其后。';
  if (sectionOf(data)) return `${spec?.label || '静态 section'}：由插件 / 引擎在这里渲染内容（为空时不出现），只能放在会话历史之前，不能停用。`;
  const fixed = [spec?.required ? '必须出现' : '', spec?.can_disable ? '' : '不能停用', target?.ordered_slots ? '与其它槽位的先后顺序固定' : ''].filter(Boolean).join('、');
  return `${spec?.note || ''}${fixed ? `（${fixed}）` : ''}`;
}

interface DropState { group: string; index: number; rowKey?: string; place?: 'before' | 'after'; ok: boolean }
interface UndoState { text: string; snapshot: DraftEntry[]; after: DraftEntry[] }

export interface PromptLayoutEditorProps {
  entries: DraftEntry[];
  onChange: (entries: DraftEntry[]) => void;
  readOnly: boolean;
  dirty: boolean;
  target: PromptTargetSpec | undefined;
  fragments: PromptFragmentRow[];
  /** validateDraft 的条目问题（条目 key → 文字）。 */
  issues: Record<string, string[]>;
  /** 预览抽屉点段跳过来的条目 key。 */
  focusKey: string;
  onFragmentDraft: (name: string, content: string | undefined) => void;
  onFragmentSaved: () => void;
}

export const PromptLayoutEditor = ({
  entries, onChange, readOnly, dirty, target, fragments, issues, focusKey, onFragmentDraft, onFragmentSaved,
}: PromptLayoutEditorProps) => {
  const node = isNodeTarget(target);
  const groups = useMemo(() => groupEntries(entries, target), [entries, target]);
  const notes = useMemo(() => entryNotes(entries, target), [entries, target]);
  const byKey = useMemo(() => new Map(entries.map((entry) => [entry.key, entry])), [entries]);
  const visual = useMemo(() => groups.flatMap((group) => group.keys), [groups]);
  const groupOfKey = useMemo(() => new Map(groups.flatMap((group) => group.keys.map((key) => [key, group.key] as const))), [groups]);

  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [folded, setFolded] = useState<Set<string>>(new Set());
  const [collapsed, setCollapsed] = useState(false);
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [lastPicked, setLastPicked] = useState('');
  const [undo, setUndo] = useState<UndoState | null>(null);
  const [status, setStatus] = useState('');
  const [flash, setFlash] = useState('');
  const [drag, setDrag] = useState<{ key: string; drop: DropState | null } | null>(null);
  const [pendingFocus, setPendingFocus] = useState('');
  const rowRefs = useRef(new Map<string, HTMLDivElement>());
  const handleRefs = useRef(new Map<string, HTMLButtonElement>());

  // 选中项随条目删除而失效。
  useEffect(() => {
    setSelected((current) => {
      const next = new Set([...current].filter((key) => byKey.has(key)));
      return next.size === current.size ? current : next;
    });
  }, [byKey]);

  useEffect(() => {
    if (!pendingFocus) return;
    handleRefs.current.get(pendingFocus)?.focus();
    setPendingFocus('');
  }, [entries, pendingFocus]);

  useEffect(() => {
    if (!drag) return undefined;
    const onKey = (event: globalThis.KeyboardEvent) => { if (event.key === 'Escape') { document.body.classList.remove('ple-dragging'); setDrag(null); } };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [!!drag]);

  useEffect(() => {
    if (!focusKey) return undefined;
    setCollapsed(false);
    setExpanded((current) => new Set(current).add(focusKey));
    const group = groups.find((item) => item.keys.includes(focusKey) || item.anchor === focusKey);
    if (group) setFolded((current) => { const next = new Set(current); next.delete(group.key); return next; });
    setFlash(focusKey);
    const timer = window.setTimeout(() => {
      rowRefs.current.get(focusKey)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }, 0);
    const clear = window.setTimeout(() => setFlash(''), 1800);
    return () => { window.clearTimeout(timer); window.clearTimeout(clear); };
  }, [focusKey]);

  const toggleSet = (setter: typeof setExpanded, key: string) => setter((current) => {
    const next = new Set(current);
    if (next.has(key)) next.delete(key); else next.add(key);
    return next;
  });

  const commit = (next: DraftEntry[], undoText = '') => {
    if (next === entries) return;
    setUndo(undoText ? { text: undoText, snapshot: entries, after: next } : null);
    setStatus('');
    onChange(next);
  };
  const patch = (key: string, data: PresetEntryData) => commit(entries.map((entry) => (entry.key === key ? { ...entry, data } : entry)));

  const removeOne = (key: string) => {
    const entry = byKey.get(key);
    if (!entry) return;
    commit(entries.filter((item) => item.key !== key), `已删除「${entryTitle(entry.data, target)}」`);
  };

  const batch = (action: BatchAction) => {
    const { entries: next, skipped } = applyBatch(entries, selected, action, target);
    const verb = { enable: '启用', disable: '停用', duplicate: '复制', delete: '删除' }[action];
    commit(next, `已${verb} ${selected.size - skipped} 条${skipped ? `（${skipped} 条不适用，已跳过）` : ''}`);
    if (action === 'delete') setSelected(new Set());
  };

  const add = (group: ViewGroup) => {
    const result = addToGroup(entries, group.key, target);
    commit(result.entries);
    setExpanded((current) => new Set(current).add(result.key));
    setFolded((current) => { const next = new Set(current); next.delete(group.key); return next; });
    setStatus(`已在「${group.label}」末尾新增一条条目`);
  };

  // ---- 选择 ----
  const pick = (key: string, event: MouseEvent) => {
    if (event.shiftKey && lastPicked) {
      setSelected(new Set([...selected, ...rangeKeys(visual, lastPicked, key)]));
    } else {
      setSelected((current) => { const next = new Set(current); if (next.has(key)) next.delete(key); else next.add(key); return next; });
      setLastPicked(key);
    }
    setSelectMode(true);
  };
  const onMainClick = (key: string, event: MouseEvent) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey) { event.preventDefault(); pick(key, event); return; }
    toggleSet(setExpanded, key);
  };

  // ---- 拖拽（指针事件：鼠标与触屏同一条路径） ----
  const computeDrop = (key: string, x: number, y: number): DropState | null => {
    const el = document.elementFromPoint(x, y) as HTMLElement | null;
    const groupEl = el?.closest<HTMLElement>('[data-ple-group]');
    const group = groupEl && groups.find((item) => item.key === groupEl.dataset.pleGroup);
    const entry = byKey.get(key);
    if (!group || !entry) return null;
    const from = groupOfKey.get(key) || '';
    const keys = group.keys.filter((item) => item !== key);
    const rowEl = el?.closest<HTMLElement>('[data-ple-key]');
    const rowKey = rowEl?.dataset.pleKey;
    if (rowKey === key) return null; // 落在自己身上 = 不移动
    let drop: DropState = { group: group.key, index: keys.length, ok: canPlace(entry.data, group.key, from, target) };
    if (rowKey && rowKey !== key && keys.includes(rowKey)) {
      const rect = rowEl!.getBoundingClientRect();
      const place = y < rect.top + rect.height / 2 ? 'before' : 'after';
      const at = keys.indexOf(rowKey);
      drop = { ...drop, rowKey, place, index: place === 'before' ? at : at + 1 };
    } else if (rowKey && rowKey === group.anchor) drop = { ...drop, index: 0 };
    return drop;
  };
  const onHandleDown = (key: string, event: PointerEvent<HTMLButtonElement>) => {
    if (readOnly || event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    document.body.classList.add('ple-dragging');
    setDrag({ key, drop: null });
  };
  const onHandleMove = (key: string, event: PointerEvent<HTMLButtonElement>) => {
    if (!drag || drag.key !== key) return;
    const drop = computeDrop(key, event.clientX, event.clientY);
    setDrag((current) => (current ? { ...current, drop } : current));
  };
  const endDrag = (commitDrop: boolean) => {
    document.body.classList.remove('ple-dragging');
    if (commitDrop && drag?.drop) {
      const result = moveInView(entries, drag.key, drag.drop.group, drag.drop.index, target);
      if (result.blocked) setStatus(result.blocked);
      else commit(result.entries);
    }
    setDrag(null);
  };
  const onHandleKey = (key: string, event: KeyboardEvent<HTMLButtonElement>) => {
    if (readOnly) return;
    if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      event.preventDefault();
      const next = moveWithinGroup(entries, key, event.key === 'ArrowUp' ? -1 : 1, target);
      if (next === entries) setStatus('已在本组的边界；跨组移动请拖动，或在条目里改「位置」');
      else { commit(next); setPendingFocus(key); }
    } else if (event.key === 'Escape' && drag) endDrag(false);
  };

  const total = entries.length;
  const enabledCount = entries.filter((entry) => entry.data.enabled !== false).length;
  const issueTotal = Object.values(issues).reduce((sum, list) => sum + list.length, 0);
  const placed = new Set(entries.map((entry) => sectionOf(entry.data)).filter(Boolean));
  const unplaced = (target?.sections || []).filter((section) => !placed.has(section.name));
  const turn = target?.implicit.find((item) => item.slot === 'turn');

  // ---- 行 ----
  const fixedRow = (key: string, label: string, summary: string, badge: { kind: string; text: string }, action?: ReactNode) => (
    <div className="ple-row ple-fixed ple-builtin" key={key}>
      <div className="ple-line">
        <span aria-hidden="true" className="ple-handle locked">⋮⋮</span>
        <span className="ple-badge ple-src" data-kind={badge.kind}>{badge.text}</span>
        <span className="ple-label muted">{label}</span>
        <span className="ple-summary" title={summary}>{summary}</span>
        {action}
      </div>
    </div>
  );

  const renderRow = (entry: DraftEntry, anchor = false) => {
    const data = entry.data;
    const key = entry.key;
    const slot = isSlot(data);
    const open = expanded.has(key);
    const enabled = data.enabled !== false;
    const kind = entryKind(data);
    const rowIssues = issues[key] || [];
    const rowNotes = notes[key] || [];
    const parts = slot ? slotSpecOf(data, target)?.parts || [] : [];
    const expandable = !(slot && data.slot === SLOT_HISTORY);
    const usesFragment = !slot && data.fragment !== undefined;
    const isDragging = drag?.key === key;
    const drop = drag?.drop?.rowKey === key ? drag.drop : null;
    const summary = slot
      ? (parts.length ? parts.map((part) => `${part.label} ${data.fragments?.[part.key] ?? '（停用）'}`).join(' · ') : slotNote(data, target))
      : usesFragment ? `片段 ${data.fragment || '（未选）'}` : firstLine(data.content) || '（空）';
    const className = [
      'ple-row',
      slot || usesFragment ? 'ple-builtin' : '',
      usesFragment || parts.length ? 'ple-editable' : '',
      open ? 'expanded' : '',
      enabled ? '' : 'off',
      selected.has(key) ? 'selected' : '',
      rowIssues.length ? 'invalid' : '',
      flash === key ? 'focused' : '',
      isDragging ? 'dragging' : '',
      drop ? (drop.ok ? `drop-${drop.place}` : '') : '',
    ].filter(Boolean).join(' ');
    return (
      <div
        className={className}
        data-entry-key={key}
        data-ple-key={key}
        key={key}
        ref={(el) => { if (el) rowRefs.current.set(key, el); else rowRefs.current.delete(key); }}
      >
        <div className="ple-line">
          <button
            aria-label={anchor ? '固定结构' : `拖动排序：${entryTitle(data, target)}（↑↓ 键在组内移动）`}
            className={`ple-handle${anchor || readOnly ? ' locked' : ''}`}
            disabled={anchor || readOnly}
            onKeyDown={(event) => onHandleKey(key, event)}
            onLostPointerCapture={() => { if (drag?.key === key) endDrag(false); }}
            onPointerCancel={() => endDrag(false)}
            onPointerDown={(event) => onHandleDown(key, event)}
            onPointerMove={(event) => onHandleMove(key, event)}
            onPointerUp={() => { if (drag?.key === key) endDrag(true); }}
            ref={(el) => { if (el) handleRefs.current.set(key, el); else handleRefs.current.delete(key); }}
            title={anchor ? '' : '拖动排序'}
            type="button"
          >⋮⋮</button>
          {!anchor && (
            <label className="ple-select-box" title="选择">
              <input aria-label={`选择 ${entryTitle(data, target)}`} checked={selected.has(key)} onChange={() => undefined} onClick={(event) => pick(key, event)} type="checkbox" />
            </label>
          )}
          <label className="ple-toggle" title={canToggle(data, target) ? '启用 / 停用' : '这个槽位不能停用'}>
            <input
              aria-label={`启用 ${entryTitle(data, target)}`}
              checked={enabled}
              disabled={readOnly || !canToggle(data, target)}
              onChange={() => commit(toggleEntry(entries, key, target))}
              type="checkbox"
            />
          </label>
          {slot
            ? <span className="ple-badge ple-src" data-kind={kind}>{KIND_LABELS[kind] || '槽位'}</span>
            : <span className={`ple-role ${data.role || 'system'}`}>{ROLE_LABELS[data.role || 'system'] || data.role}</span>}
          <button aria-expanded={expandable ? open : undefined} className="ple-main ple-label" disabled={!expandable} onClick={(event) => onMainClick(key, event)} type="button">
            <span className="ple-label">{entryTitle(data, target)}</span>
          </button>
          {!slot && kind !== 'preset_entry' && <span className="ple-badge ple-src" data-kind={kind}>{KIND_LABELS[kind]}</span>}
          {!slot && data.depth !== undefined && <span className={`ple-badge${rowNotes.length ? ' warn' : ''}`}>depth {data.depth}</span>}
          <span className="ple-summary" title={summary}>{summary}</span>
          {(usesFragment || parts.length > 0) && (
            <span className="ple-slot">
              <button aria-label={`就地编辑 ${entryTitle(data, target)}`} className="ple-icon-btn" onClick={() => toggleSet(setExpanded, key)} title="就地编辑" type="button"><PencilIcon /></button>
            </span>
          )}
          {!slot && !usesFragment && <span className="ple-count">{(data.content || '').length} 字</span>}
          {expandable && <span aria-hidden="true" className="ple-chevron">{open ? '▾' : '▸'}</span>}
        </div>
        {(rowIssues.length > 0 || rowNotes.length > 0) && (
          <ul className="ple-issues">
            {rowIssues.map((text) => <li key={text}>{text}</li>)}
            {rowNotes.map((text) => <li className="text-[var(--duties-warning)]" key={text}>{text}</li>)}
          </ul>
        )}
        {open && expandable && (
          <div className="ple-body">
            {slot ? (
              <>
                <p className="ple-hint">{slotNote(data, target)}</p>
                {parts.map((part) => (
                  <SlotPartEditor
                    fragments={fragments}
                    key={part.key}
                    onChange={(value) => patch(key, { ...data, fragments: { ...(data.fragments || {}), [part.key]: value } })}
                    onFragmentDraft={onFragmentDraft}
                    onFragmentSaved={onFragmentSaved}
                    part={part}
                    readOnly={readOnly}
                    value={data.fragments?.[part.key]}
                  />
                ))}
              </>
            ) : (
              <EntryEditor
                data={data}
                fragments={fragments}
                group={node ? nodeGroupOf(entries, entries.indexOf(entry)) : ''}
                onChange={(next) => patch(key, next)}
                onFragmentDraft={onFragmentDraft}
                onFragmentSaved={onFragmentSaved}
                onMove={(group) => {
                  const result = moveInView(entries, key, group, Number.MAX_SAFE_INTEGER, target);
                  if (result.blocked) setStatus(result.blocked); else commit(result.entries);
                }}
                readOnly={readOnly}
                roles={target?.roles || ['system', 'user', 'assistant']}
                rules={target?.entry.rules || []}
                showAdvanced={node}
              />
            )}
            {!readOnly && canDelete(data, target) && (
              <div className="ple-body-actions">
                <button className="ple-btn ple-btn-small ple-btn-danger" onClick={() => removeOne(key)} type="button">删除此条目</button>
              </div>
            )}
          </div>
        )}
      </div>
    );
  };

  return (
    <div aria-label="预设条目" className={`ple${collapsed ? ' collapsed' : ''}${selectMode ? ' select-mode' : ''}`} role="region">
      <div className="ple-head">
        <div className="ple-headline">
          <button aria-expanded={!collapsed} aria-label={collapsed ? '展开条目结构' : '折叠条目结构'} className={`ple-collapse${collapsed ? ' collapsed' : ''}`} onClick={() => setCollapsed(!collapsed)} type="button">
            <span className="ple-collapse-icon">▾</span>
          </button>
          <span className="ple-title">条目结构</span>
          <span className="ple-dirty" hidden={!dirty}>未保存</span>
          <span className="ple-collapsed-count" hidden={!collapsed}>共 {total} 条</span>
        </div>
        {!readOnly && (
          <div className="ple-actions">
            <button aria-pressed={selectMode} className="ple-btn" onClick={() => { setSelectMode(!selectMode); if (selectMode) setSelected(new Set()); }} type="button">多选</button>
            <button className="ple-btn" onClick={() => setFolded(folded.size ? new Set() : new Set(groups.map((group) => group.key)))} type="button">{folded.size ? '展开全部组' : '折叠全部组'}</button>
          </div>
        )}
      </div>
      <p className="ple-hint">
        {node
          ? '左侧色条是发送位置：前置区 → 会话历史（depth 倒插）→ 本轮输入 → 动态区 → 后置区。拖动 ⋮⋮ 排序（聚焦后 ↑↓ 键组内移动）；组由条目属性决定，改 scope / depth 会换组。Ctrl / Shift 点击标题可多选。'
          : '左侧色条是插件固定的阶段，阶段之间可插入自定义消息；拖动 ⋮⋮ 排序（聚焦后 ↑↓ 键组内移动），Ctrl / Shift 点击标题可多选。'}
      </p>
      <div className="ple-selection-bar" hidden={!selectMode}>
        <span className="ple-selection-count">已选 {selected.size} 条</span>
        <button className="ple-btn ple-btn-small" disabled={!selected.size} onClick={() => batch('enable')} type="button">启用</button>
        <button className="ple-btn ple-btn-small" disabled={!selected.size} onClick={() => batch('disable')} type="button">停用</button>
        <button className="ple-btn ple-btn-small" disabled={!selected.size} onClick={() => batch('duplicate')} type="button">复制</button>
        <button className="ple-btn ple-btn-small ple-btn-danger" disabled={!selected.size} onClick={() => batch('delete')} type="button">删除</button>
        <button className="ple-btn ple-btn-small" onClick={() => setSelected(new Set(visual))} type="button">全选</button>
        <button className="ple-btn ple-btn-small" onClick={() => { setSelected(new Set()); setSelectMode(false); }} type="button">完成</button>
        <span className="ple-selection-note">不适用的条目（不能停用 / 删除的槽位）会跳过</span>
      </div>
      <div className="ple-undo-bar" hidden={!undo || undo.after !== entries}>
        <span className="ple-undo-text">{undo?.text}</span>
        <button className="ple-btn ple-btn-small" onClick={() => { if (undo) { onChange(undo.snapshot); setUndo(null); setStatus('已撤销'); } }} type="button">撤销</button>
        <button aria-label="关闭撤销提示" className="ple-btn ple-btn-small" onClick={() => setUndo(null)} type="button">×</button>
      </div>
      <div className="ple-list">
        {groups.map((group, index) => {
          const anchor = group.anchor ? byKey.get(group.anchor) : undefined;
          const dropHere = drag?.drop?.group === group.key ? drag.drop : null;
          const groupClass = [
            'ple-stage ple-group',
            index % 2 ? 'alt' : '',
            folded.has(group.key) ? 'collapsed' : '',
            dropHere ? (dropHere.ok ? (dropHere.rowKey ? '' : 'drop-into') : 'drop-blocked') : '',
          ].filter(Boolean).join(' ');
          const count = group.keys.length + (anchor ? 1 : 0);
          return (
            <section aria-label={group.label} className={groupClass} data-ple-group={group.key} key={group.key}>
              <button aria-expanded={!folded.has(group.key)} className="ple-group-label" onClick={() => toggleSet(setFolded, group.key)} title={`${group.label}：点击折叠 / 展开`} type="button">
                {group.label}
              </button>
              <div className="ple-group-rows">
                <div className="ple-group-folded">已折叠 {count} 条</div>
                {anchor && renderRow(anchor, true)}
                {node && group.key === 'before' && unplaced.map((section) => fixedRow(
                  `unplaced:${section.name}`, section.name, '未放置：按 order 自动排在会话历史之前；放置后可调整位置',
                  { kind: 'slot_section', text: 'section' },
                  readOnly ? undefined : <button className="ple-btn ple-btn-small" onClick={() => commit(placeSection(entries, section.name, target))} type="button">放置</button>,
                ))}
                {group.keys.map((key) => renderRow(byKey.get(key)!))}
                {node && group.key === 'history' && fixedRow('turn', turn?.label || '本轮输入', turn?.note || '固定紧跟会话历史，不存入文件', { kind: 'turn_input', text: '本轮' })}
                {node && group.key === 'dynamic' && (target?.dynamic_sections || []).length > 0 && fixedRow(
                  'dynamic-sections', '插件 dynamic section', (target?.dynamic_sections || []).map((section) => section.name).join('、'), { kind: 'dynamic_section', text: '插件' },
                )}
                {group.keys.length === 0 && !anchor && <div className="ple-group-note">（本组暂无条目{readOnly ? '' : '，可拖入或新增'}）</div>}
                <div className="ple-group-add">
                  {!readOnly && group.canAdd && <button className="ple-btn ple-btn-small" onClick={() => add(group)} type="button">+ 添加到{group.label}</button>}
                  <span className="ple-hint">{group.note}</span>
                </div>
              </div>
            </section>
          );
        })}
      </div>
      <div className="ple-status" role="status">
        {status || `共 ${total} 条 · 启用 ${enabledCount} 条${issueTotal ? ` · ${issueTotal} 处待修正` : ''}`}
      </div>
    </div>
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

/** 槽位的一个片段位：选 / 填片段名，可选位可停用（写 null），就地编辑引用的片段。 */
const SlotPartEditor = ({ part, value, onChange, readOnly, fragments, onFragmentDraft, onFragmentSaved }: SlotPartProps) => {
  const name = typeof value === 'string' ? value : '';
  const disabled = value === null;
  const known = fragments.some((row) => row.name === name);
  return (
    <div className="ple-fields">
      <div className="ple-radio-row">
        <strong>{part.label}</strong>
        {part.optional && (
          <label><input checked={!disabled} disabled={readOnly} onChange={(e) => onChange(e.target.checked ? part.default : null)} type="checkbox" />启用</label>
        )}
        {part.placeholders?.length ? <span>必须包含 {part.placeholders.join('、')}</span> : null}
      </div>
      {!disabled && (
        <>
          <label className="ple-field ple-field-grow">
            <span>引用的片段</span>
            <select aria-label={`${part.label} 引用的片段`} className="ple-select" disabled={readOnly} onChange={(e) => onChange(e.target.value)} value={known ? name : ''}>
              {!known && <option value="">{name ? `${name}（新片段）` : '请选择片段'}</option>}
              {fragments.map((row) => <option key={row.name} value={row.name}>{row.name}{row.source === 'missing' ? '（缺失）' : ''}</option>)}
            </select>
          </label>
          <label className="ple-field ple-field-grow">
            <span>或填写片段名</span>
            <input aria-label={`${part.label} 片段名`} className="ple-input" disabled={readOnly} onChange={(e) => onChange(e.target.value.trim())} value={name} />
          </label>
          {name && <div className="w-full"><FragmentEditor name={name} onDraft={onFragmentDraft} onSaved={onFragmentSaved} readOnly={readOnly} /></div>}
        </>
      )}
    </div>
  );
};

interface EntryEditorProps {
  data: PresetEntryData;
  onChange: (data: PresetEntryData) => void;
  /** 引擎节点：条目所在组；前置 / 后置可直接切换。插件 target 为空。 */
  group: string;
  onMove: (group: string) => void;
  readOnly: boolean;
  roles: PromptRole[];
  rules: string[];
  showAdvanced: boolean;
  fragments: PromptFragmentRow[];
  onFragmentDraft: (name: string, content: string | undefined) => void;
  onFragmentSaved: () => void;
}

const EntryEditor = ({ data, onChange, group, onMove, readOnly, roles, rules, showAdvanced, fragments, onFragmentDraft, onFragmentSaved }: EntryEditorProps) => {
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
  const movable = group === 'before' || group === 'after';

  return (
    <>
      <div className="ple-fields">
        <label className="ple-field ple-field-grow">
          <span>名称</span>
          <input className="ple-input" disabled={readOnly} onChange={(e) => set({ name: e.target.value })} placeholder="名称（可选，仅用于区分）" value={data.name || ''} />
        </label>
        <label className="ple-field ple-field-grow">
          <span>id</span>
          <input className="ple-input" disabled={readOnly} onChange={(e) => set({ id: e.target.value })} value={data.id || ''} />
        </label>
        <label className="ple-field">
          <span>role</span>
          <select aria-label="role" className="ple-select" disabled={readOnly} onChange={(e) => set({ role: e.target.value as PromptRole })} value={data.role || 'system'}>
            {roles.map((role) => <option key={role} value={role}>{ROLE_OPTIONS[role] || role}</option>)}
          </select>
        </label>
        {movable && (
          <label className="ple-field">
            <span>位置</span>
            <select aria-label="位置" className="ple-select" disabled={readOnly} onChange={(e) => onMove(e.target.value)} value={group}>
              <option value="before">前置区（会话历史之前）</option>
              <option value="after">后置区（本轮输入之后）</option>
            </select>
          </label>
        )}
      </div>
      <div className="ple-radio-row">
        <span>内容来源</span>
        <label><input checked={!usesFragment} disabled={readOnly} onChange={() => switchSource(false)} type="radio" />直接填写</label>
        <label><input checked={usesFragment} disabled={readOnly} onChange={() => switchSource(true)} type="radio" />引用片段</label>
      </div>
      {usesFragment ? (
        <>
          <div className="ple-fields">
            <label className="ple-field ple-field-grow">
              <span>引用的片段</span>
              <select aria-label="引用的片段" className="ple-select" disabled={readOnly} onChange={(e) => set({ fragment: e.target.value })} value={knownFragment ? data.fragment : ''}>
                {!knownFragment && <option value="">{data.fragment ? `${data.fragment}（新片段）` : '请选择片段'}</option>}
                {fragments.map((row) => <option key={row.name} value={row.name}>{row.name}{row.source === 'missing' ? '（缺失）' : ''}</option>)}
              </select>
            </label>
            <label className="ple-field ple-field-grow">
              <span>或填写片段名（可分级，如 persona/cat）</span>
              <input className="ple-input" disabled={readOnly} onChange={(e) => set({ fragment: e.target.value.trim() })} value={data.fragment || ''} />
            </label>
          </div>
          {data.fragment && <FragmentEditor name={data.fragment} onDraft={onFragmentDraft} onSaved={onFragmentSaved} readOnly={readOnly} />}
        </>
      ) : (
        <label className="ple-field">
          <span>内容</span>
          <textarea aria-label="条目内容" className="ple-textarea" disabled={readOnly} onChange={(e) => set({ content: e.target.value })} placeholder="消息内容" rows={8} spellCheck={false} value={data.content || ''} />
        </label>
      )}
      {showAdvanced && (
        <details>
          <summary className="ple-hint cursor-pointer">高级：scope / depth（决定条目所在的组）</summary>
          <div className="ple-fields">
            <label className="ple-field ple-field-grow">
              <span>scope</span>
              <select className="ple-select" disabled={readOnly} onChange={(e) => set({ scope: e.target.value === 'dynamic' ? 'dynamic' : undefined })} value={data.scope || 'static'}>
                <option value="static">static · 静态（可缓存）</option>
                <option value="dynamic">dynamic · 每轮动态区</option>
              </select>
            </label>
            <label className="ple-field ple-field-grow">
              <span>depth（留空 = 不倒插）</span>
              <input
                className="ple-input"
                disabled={readOnly}
                inputMode="numeric"
                onChange={(e) => { const text = e.target.value.trim(); set({ depth: text === '' ? undefined : Number(text) }); }}
                value={data.depth === undefined ? '' : String(data.depth)}
              />
            </label>
          </div>
          {rules.length > 0 && <ul className="ple-hint list-disc pl-5">{rules.map((rule) => <li key={rule}>{rule}</li>)}</ul>}
        </details>
      )}
    </>
  );
};
