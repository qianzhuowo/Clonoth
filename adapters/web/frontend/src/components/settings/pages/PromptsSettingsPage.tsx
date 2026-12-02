// 设置 ·「提示词」页：节点绑定、预设列表、条目编辑（结构化 / 原文 YAML）、预览抽屉。
// 编辑器按预设的 target 词表工作：node（引擎节点）或插件注册的 target（如 draw.planner 绘图规划）。
// 数据全部来自 /v1/admin/config/prompts*（supervisor/routes/prompts.py）；保存带 revision，
// 409 = 已被其他地方修改，422 = 校验失败（就地显示）。未保存修改走全局 useUnsavedChanges，
// 切预设、切页签、离开页面都经同一个 confirmDiscardUnsaved。
import yaml from 'js-yaml';
import { useCallback, useEffect, useMemo, useState } from 'react';

import {
  PromptApiError, copyPreset, deletePreset, getPreset, getPromptTargets, listFragments, listPrompts, savePreset, setNodePreset,
  type PresetData, type PromptBinding, type PromptFragmentRow, type PromptPresetDetail, type PromptPresetRow, type PromptTargetSpec,
} from '../../../api/supervisor/prompts';
import { confirmDiscardUnsaved, useUnsavedChanges } from '../../../hooks/useUnsavedChanges';
import { useSettingsStore } from '../../../store/settingsStore';
import { errorText, notify } from '../../../store/toastStore';
import { Button, Icon, YamlEditor } from '../../common';
import { ConflictNotice, PromptEntryList } from './PromptEntryList';
import { PromptImportDialog } from './PromptImportDialog';
import { PromptPreviewDrawer } from './PromptPreviewDrawer';
import {
  SECTION_PREFIX, SLOT_HISTORY, isSlot, issueCount, newEntryKey, nextEntryId, presetFingerprint, sectionOf, toDraftEntries, toPresetData, validateDraft,
  type DraftEntry,
} from './promptPresetDraft';
import { openPluginPanelView } from '../../plugins/panelView';
import { readPresetParam, writePresetParam } from './promptsRoute';
import { AuthRequired, Card, FieldLabel, PageHeader, PageShell, SelectInput, TextInput } from './settingsPagePrimitives';

type EditorMode = 'entries' | 'raw';

const SOURCE_LABEL: Record<string, string> = { plugin: '插件', private: '私有', template: '模板', missing: '缺失' };
const BADGE_CLASS = 'border border-[var(--duties-border)] px-1.5 py-0.5 font-mono text-[0.6rem] text-[var(--duties-secondary)]';

const sourceText = (row: Pick<PromptPresetRow, 'source' | 'owner' | 'has_template' | 'has_private'>) => {
  if (row.source === 'plugin') return `插件 ${row.owner}`;
  if (row.source === 'private') return row.has_template ? '私有（覆盖模板）' : '私有';
  return SOURCE_LABEL[row.source] || row.source;
};

const dumpYaml = (data: PresetData) => yaml.dump(data, { lineWidth: -1, noRefs: true });

export const PromptsSettingsPage = () => {
  const { isAuthenticated } = useSettingsStore();
  const [presets, setPresets] = useState<PromptPresetRow[]>([]);
  const [bindings, setBindings] = useState<PromptBinding[]>([]);
  const [targets, setTargets] = useState<Record<string, PromptTargetSpec>>({});
  const [fragments, setFragments] = useState<PromptFragmentRow[]>([]);
  const [selectedId, setSelectedId] = useState(readPresetParam);
  const [detail, setDetail] = useState<PromptPresetDetail | null>(null);
  const [mode, setMode] = useState<EditorMode>('entries');
  const [base, setBase] = useState<PresetData>({});
  const [entries, setEntries] = useState<DraftEntry[]>([]);
  const [rawText, setRawText] = useState('');
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');
  const [conflict, setConflict] = useState<string | null>(null);
  const [fragmentDrafts, setFragmentDrafts] = useState<Record<string, string>>({});
  const [copyId, setCopyId] = useState('');
  const [copyName, setCopyName] = useState('');
  const [previewOpen, setPreviewOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [focusKey, setFocusKey] = useState('');

  const readOnly = detail?.source === 'plugin';
  const target: PromptTargetSpec | undefined = targets[detail?.target || 'node'];
  const isNode = (detail?.target || 'node') === 'node';
  const savedFingerprint = useMemo(() => presetFingerprint(detail?.preset), [detail]);
  const draftData = useMemo(() => toPresetData(base, entries), [base, entries]);
  const dirty = !!detail && (mode === 'raw' ? rawText !== (detail.raw ?? '') : presetFingerprint(draftData) !== savedFingerprint);
  useUnsavedChanges(dirty);
  const issues = useMemo(() => validateDraft(entries, target), [entries, target]);

  const loadLists = async () => {
    const [list, frags] = await Promise.all([listPrompts(), listFragments()]);
    setPresets(list.presets);
    setBindings(list.bindings);
    setFragments(frags);
    return list;
  };

  const loadDetail = async (id: string) => {
    setSaveError(''); setConflict(null);
    try {
      const row = await getPreset(id);
      setDetail(row);
      setBase(row.preset ? Object.fromEntries(Object.entries(row.preset).filter(([key]) => key !== 'entries')) : {});
      setEntries(toDraftEntries(row.preset));
      setRawText(row.raw ?? '');
      // 原文无法解析成映射时只能用原文模式修。
      setMode((current) => (row.preset ? current : 'raw'));
      setFocusKey('');
    } catch (err) {
      setDetail(null);
      notify.error(errorText(err, `加载预设 ${id} 失败`));
    }
  };

  useEffect(() => {
    if (!isAuthenticated) return;
    void (async () => {
      try {
        const [list, targets] = await Promise.all([loadLists(), getPromptTargets()]);
        setTargets(targets.targets);
        setSelectedId((current) => (current && list.presets.some((row) => row.id === current) ? current : list.presets[0]?.id || ''));
      } catch (err) {
        notify.error(errorText(err, '加载提示词预设失败'));
      }
    })();
  }, [isAuthenticated]);

  useEffect(() => {
    writePresetParam(selectedId);
    if (selectedId && isAuthenticated) void loadDetail(selectedId);
  }, [selectedId, isAuthenticated]);

  useEffect(() => () => writePresetParam(''), []);

  const select = (id: string) => {
    if (id === selectedId || !confirmDiscardUnsaved()) return;
    setFragmentDrafts({});
    setSelectedId(id);
  };

  const onFragmentDraft = useCallback((name: string, content: string | undefined) => {
    setFragmentDrafts((current) => {
      if (current[name] === content) return current;
      const next = { ...current };
      if (content === undefined) delete next[name]; else next[name] = content;
      return next;
    });
  }, []);

  const switchMode = (next: EditorMode) => {
    if (next === mode || !detail) return;
    if (next === 'raw') {
      setRawText(presetFingerprint(draftData) === savedFingerprint ? detail.raw ?? '' : dumpYaml(draftData));
      setMode('raw');
      return;
    }
    let parsed: unknown;
    try { parsed = yaml.load(rawText); } catch (err) { setSaveError(`YAML 解析失败：${errorText(err, '')}`); return; }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) { setSaveError('预设原文必须是 YAML 映射'); return; }
    const data = parsed as PresetData;
    setBase(Object.fromEntries(Object.entries(data).filter(([key]) => key !== 'entries')));
    setEntries(toDraftEntries(data));
    setSaveError('');
    setMode('entries');
  };

  const save = async (revision = detail?.revision ?? '') => {
    if (!detail || readOnly) return;
    if (mode === 'entries' && issueCount(issues) > 0) { setSaveError('还有未通过校验的条目，请按红色提示修改后再保存。'); return; }
    setSaving(true); setSaveError(''); setConflict(null);
    try {
      const result = await savePreset(detail.id, revision, mode === 'raw' ? { raw: rawText } : { preset: draftData });
      notify.success(`预设 ${detail.id} 已保存，下一次新请求生效`);
      result.warnings.forEach((text) => notify.info(text));
      await Promise.all([loadDetail(detail.id), loadLists()]);
    } catch (err) {
      if (err instanceof PromptApiError && err.status === 409) setConflict(String(err.detail.revision ?? ''));
      else setSaveError(err instanceof PromptApiError ? err.message : errorText(err, '保存失败'));
    } finally {
      setSaving(false);
    }
  };

  const discard = () => { if (detail && window.confirm('放弃本页对该预设的未保存修改？')) void loadDetail(detail.id); };

  const removeOrRestore = async () => {
    if (!detail) return;
    const restore = detail.has_template;
    const text = restore
      ? `恢复预设 ${detail.id} 的默认内容？将删除私有文件 ${detail.id}.yaml，回到模板。`
      : `删除预设 ${detail.id}？将删除文件 ${detail.id}.yaml。`;
    if (!window.confirm(text)) return;
    try {
      const result = await deletePreset(detail.id, detail.revision);
      notify.success(restore ? '已恢复默认' : '预设已删除');
      const list = await loadLists();
      if (result.source === 'missing') setSelectedId(list.presets[0]?.id || '');
      else await loadDetail(detail.id);
    } catch (err) {
      if (err instanceof PromptApiError && Array.isArray(err.detail.bound_nodes)) notify.error(`${err.message}：${(err.detail.bound_nodes as string[]).join('、')}`);
      else if (err instanceof PromptApiError && err.status === 409) { notify.error('预设已被其他地方修改，已重新加载'); await loadDetail(detail.id); }
      else notify.error(errorText(err, '操作失败'));
    }
  };

  const copy = async () => {
    if (!detail) return;
    const newId = copyId.trim();
    if (!newId) { notify.error('请输入新预设 id'); return; }
    if (!confirmDiscardUnsaved()) return;
    try {
      await copyPreset(detail.id, newId, copyName.trim() || undefined);
      notify.success(`已复制为 ${newId}`);
      setCopyId(''); setCopyName(''); setFragmentDrafts({});
      await loadLists();
      setSelectedId(newId);
    } catch (err) {
      notify.error(errorText(err, '复制失败'));
    }
  };

  const bind = async (row: PromptBinding, preset: string) => {
    try {
      await setNodePreset(row.node_id, row.revision, preset === row.node_id ? '' : preset);
      notify.success(`${row.node_id} 现在使用预设 ${preset || row.node_id}，下一次新请求生效`);
    } catch (err) {
      notify.error(err instanceof PromptApiError && err.status === 409 ? `节点 ${row.node_id} 已被其他地方修改，已重新加载` : errorText(err, '切换绑定失败'));
    }
    await loadLists();
  };

  const setPresetField = (key: string, value: boolean, fallback: boolean) => setBase((current) => {
    const next = { ...current };
    if (value === fallback) delete next[key]; else next[key] = value;
    return next;
  });

  const addEntry = () => {
    // node：放在会话历史之前；槽位顺序固定的 target：放在最后一个槽位（如提交确认）之前。
    const anchor = isNode
      ? entries.findIndex((entry) => entry.data.slot === SLOT_HISTORY)
      : entries.map((entry) => isSlot(entry.data)).lastIndexOf(true);
    const id = nextEntryId(entries);
    const entry: DraftEntry = { key: newEntryKey(), data: { id, name: '新条目', role: isNode ? 'system' : 'user', content: '' } };
    const at = anchor >= 0 ? anchor : entries.length;
    setEntries([...entries.slice(0, at), entry, ...entries.slice(at)]);
    setFocusKey(entry.key);
  };

  const placeSection = (name: string) => {
    const history = entries.findIndex((entry) => entry.data.slot === SLOT_HISTORY);
    const entry: DraftEntry = { key: newEntryKey(), data: { slot: `${SECTION_PREFIX}${name}` } };
    const at = history >= 0 ? history : entries.length;
    setEntries([...entries.slice(0, at), entry, ...entries.slice(at)]);
  };

  const jumpTo = (key: string) => {
    setMode('entries');
    setFocusKey('');
    window.setTimeout(() => setFocusKey(key), 0);
    if (window.matchMedia('(max-width: 1023px)').matches) setPreviewOpen(false);
  };

  const bindableFor = (row: PromptBinding) => presets.filter((p) => p.target === (row.target || 'node') && !p.error);
  const placedSections = new Set(entries.map((entry) => sectionOf(entry.data)).filter(Boolean));
  const unplaced = (target?.sections || []).filter((section) => !placedSections.has(section.name));
  const nodesNotHere = bindings.filter((row) => row.editable && !row.error && row.preset !== detail?.id
    && (row.target || 'node') === (detail?.target || 'node'));

  return (
    <PageShell wide>
      <PageHeader
        description="引擎节点的系统提示词由「预设」组成：条目按顺序拼装，片段可被多个预设共用，槽位标出会话历史与插件 section 的位置。保存后下一次新请求生效。"
        title="提示词"
      />
      {!isAuthenticated ? <AuthRequired /> : (
        <>
          <Card description="每个 AI 节点使用一套预设；切换只改节点的 preset 字段，不动预设内容。" title="节点绑定">
            <div className="grid gap-1 xl:grid-cols-2">
              {bindings.map((row) => (
                <div className="flex flex-wrap items-center gap-2 border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2" key={row.node_id}>
                  <div className="min-w-[10rem] flex-1">
                    <p className="font-mono text-xs font-semibold">{row.node_id}</p>
                    <p className="text-[0.65rem] text-[var(--duties-tertiary)]">
                      {row.name}{row.explicit ? '' : ' · 缺省（同名预设）'}{row.editable ? '' : ' · 插件节点，需在插件内修改'}
                    </p>
                    {row.error && <p className="text-[0.65rem] text-[var(--duties-danger)]">{row.error}</p>}
                  </div>
                  <SelectInput
                    aria-label={`${row.node_id} 的预设`}
                    className="!w-auto min-w-[10rem] max-w-full flex-1 sm:flex-none"
                    disabled={!row.editable || !!row.error}
                    onChange={(e) => void bind(row, e.target.value)}
                    value={row.preset}
                  >
                    {!bindableFor(row).some((p) => p.id === row.preset) && <option value={row.preset}>{row.preset || '（无）'}</option>}
                    {bindableFor(row).map((p) => <option key={p.id} value={p.id}>{p.id === row.node_id ? `${p.id}（缺省）` : p.id}</option>)}
                  </SelectInput>
                  <div className="flex gap-1">
                    {row.explicit && row.editable && <Button className="h-9" onClick={() => void bind(row, '')}>恢复缺省</Button>}
                    <Button className="h-9" disabled={!row.preset || row.preset === selectedId} onClick={() => select(row.preset)}>编辑</Button>
                  </div>
                </div>
              ))}
              {bindings.length === 0 && <p className="p-2 text-xs text-[var(--duties-secondary)]">暂无 AI 节点。</p>}
            </div>
          </Card>

          <div className="grid gap-4 lg:grid-cols-[15rem_minmax(0,1fr)]">
            <Card title="预设">
              <ul className="space-y-1" aria-label="预设列表">
                {presets.map((row) => (
                  <li key={row.id}>
                    <button
                      className={`w-full border p-2 text-left ${row.id === selectedId ? 'border-[var(--duties-text)] bg-[var(--duties-hover)]' : 'border-[var(--duties-border)] bg-[var(--duties-bg)] hover:border-[var(--duties-text)]'}`}
                      onClick={() => select(row.id)}
                      type="button"
                    >
                      <span className="flex items-center gap-1">
                        <span className="min-w-0 flex-1 truncate font-mono text-xs font-semibold">{row.name || row.id}</span>
                        {row.error && <Icon className="text-[var(--duties-danger)]" name="error" size={14} />}
                      </span>
                      <span className="mt-0.5 block truncate font-mono text-[0.6rem] text-[var(--duties-tertiary)]">{row.id}</span>
                      <span className="mt-1 flex flex-wrap gap-1">
                        <span className={BADGE_CLASS}>{sourceText(row)}</span>
                        {row.bound_nodes.length > 0 && <span className={BADGE_CLASS}>{row.bound_nodes.length} 个节点</span>}
                        {targets[row.target]?.editor && <span className={BADGE_CLASS}>在{targets[row.target].editor!.label}编辑</span>}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
              <div className="mt-3 border-t border-[var(--duties-border)] pt-3">
                <Button className="w-full" onClick={() => { if (confirmDiscardUnsaved()) setImportOpen(true); }}>
                  <Icon className="mr-1" name="upload_file" size={14} />导入酒馆预设…
                </Button>
              </div>
              {detail && (
                <div className="mt-3 space-y-2 border-t border-[var(--duties-border)] pt-3">
                  <p className="text-xs font-semibold text-[var(--duties-secondary)]">新建 = 复制当前预设</p>
                  <TextInput aria-label="新预设 id" onChange={(e) => setCopyId(e.target.value)} placeholder="新 id，如 my_orchestrator" value={copyId} />
                  <TextInput aria-label="新预设名称" onChange={(e) => setCopyName(e.target.value)} placeholder="名称（可选）" value={copyName} />
                  <Button className="w-full" onClick={() => void copy()}><Icon className="mr-1" name="content_copy" size={14} />复制</Button>
                </div>
              )}
            </Card>

            {!detail ? (
              <Card><p className="text-sm text-[var(--duties-secondary)]">{presets.length ? '正在加载预设…' : '还没有预设。'}</p></Card>
            ) : target?.editor ? (
              // 插件 target 声明了自己的编辑器（如 draw.planner → 绘图面板「提示词模板」）：同一预设只在那里编辑。
              <Card title={detail.name || detail.id}>
                <p className="break-all font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{detail.id} · {sourceText(detail)} · {detail.path}</p>
                <p className="mt-2 text-sm text-[var(--duties-secondary)]">
                  这是{target.label}（{detail.target}）的预设，在{target.editor.label}里可视化编辑（请求结构、内置块文本、内容模板、链预览），这里不提供第二个编辑器。
                </p>
                <Button className="mt-3" onClick={() => openPluginPanelView(target.editor!.plugin, target.editor!.panel, target.editor!.view)}>
                  <Icon className="mr-1" name="open_in_new" size={14} />在{target.editor.label}编辑
                </Button>
              </Card>
            ) : (
              <section className="min-w-0 space-y-3 border border-[var(--duties-border)] bg-[var(--duties-panel)] p-4" aria-label="预设编辑">
                <div className="flex flex-wrap items-start gap-2">
                  <div className="min-w-0 flex-1">
                    <h2 className="font-mono text-sm font-semibold">{(base.name as string) || detail.name || detail.id}{dirty ? <span className="ml-2 text-xs text-[var(--duties-warning)]">● 未保存</span> : null}</h2>
                    <p className="mt-1 break-all font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{detail.id} · {sourceText(detail)} · {detail.path}</p>
                    {detail.bound_nodes.length > 0 && <p className="text-[0.65rem] text-[var(--duties-tertiary)]">绑定节点：{detail.bound_nodes.join('、')}</p>}
                    {!isNode && <p className="text-[0.65rem] text-[var(--duties-tertiary)]">类型：{target?.label || detail.target}（{detail.target}）· 槽位是插件固定的阶段，文本条目是插在阶段之间的自定义消息</p>}
                  </div>
                  <div className="flex flex-wrap gap-1">
                    <Button className="h-9" onClick={() => switchMode(mode === 'raw' ? 'entries' : 'raw')}><Icon className="mr-1" name="code" size={14} />{mode === 'raw' ? '条目' : '原文 YAML'}</Button>
                    <Button className="h-9" onClick={() => setPreviewOpen(true)}><Icon className="mr-1" name="visibility" size={14} />预览</Button>
                    {!readOnly && detail.has_private && (
                      <Button className="h-9" onClick={() => void removeOrRestore()} variant="danger">{detail.has_template ? '恢复默认' : '删除'}</Button>
                    )}
                  </div>
                </div>

                {readOnly && (
                  <p className="border border-[var(--duties-info)] bg-[var(--duties-bg)] p-2 text-xs leading-5 text-[var(--duties-secondary)]">
                    由插件 {detail.owner} 声明，只读。需要修改时在左栏「复制」为自定义预设，再把节点绑定过去。
                  </p>
                )}
                {detail.error && <p className="border border-[var(--duties-danger)] p-2 text-xs leading-5 text-[var(--duties-danger)]">当前文件无法加载：{detail.error}</p>}
                {detail.missing_fragments.length > 0 && <p className="text-xs text-[var(--duties-danger)]">引用的片段不存在：{detail.missing_fragments.join('、')}</p>}
                {detail.warnings.map((text) => <p className="text-xs text-[var(--duties-warning)]" key={text}>{text}</p>)}
                {conflict !== null && <ConflictNotice onOverwrite={() => void save(conflict)} onReload={() => void loadDetail(detail.id)} subject={`预设 ${detail.id}`} />}
                {saveError && <p className="border border-[var(--duties-danger)] bg-[var(--duties-bg)] p-2 text-xs leading-5 text-[var(--duties-danger)]" role="alert">{saveError}</p>}

                {mode === 'raw' ? (
                  <YamlEditor aria-label="预设原文 YAML" height="32rem" onChange={setRawText} readOnly={readOnly} value={rawText} />
                ) : (
                  <>
                    <div className="grid gap-3 border border-[var(--duties-border)] bg-[var(--duties-bg)] p-3 sm:grid-cols-2">
                      <div>
                        <FieldLabel>名称</FieldLabel>
                        <TextInput disabled={readOnly} onChange={(e) => setBase({ ...base, name: e.target.value })} value={(base.name as string) || ''} />
                      </div>
                      <div>
                        <FieldLabel>设为节点的当前预设</FieldLabel>
                        <SelectInput
                          aria-label="设为节点的当前预设"
                          disabled={!nodesNotHere.length}
                          onChange={(e) => { const row = bindings.find((b) => b.node_id === e.target.value); if (row) void bind(row, detail.id); }}
                          value=""
                        >
                          <option value="">{nodesNotHere.length ? '选择节点…' : '没有可切换的节点'}</option>
                          {nodesNotHere.map((row) => <option key={row.node_id} value={row.node_id}>{row.node_id}（当前 {row.preset}）</option>)}
                        </SelectInput>
                      </div>
                      {(target?.preset_fields || []).map((field) => {
                        const value = typeof base[field.key] === 'boolean' ? (base[field.key] as boolean) : field.default;
                        return (
                          <label className="flex items-start gap-2 sm:col-span-2" key={field.key}>
                            <input
                              checked={value}
                              className="mt-0.5 h-4 w-4 accent-[var(--duties-text)]"
                              disabled={readOnly}
                              onChange={(e) => setPresetField(field.key, e.target.checked, field.default)}
                              type="checkbox"
                            />
                            <span>
                              <span className="block text-xs font-semibold text-[var(--duties-text)]">{field.label}</span>
                              {field.note && <span className="block text-[0.65rem] leading-5 text-[var(--duties-tertiary)]">{field.note}</span>}
                            </span>
                          </label>
                        );
                      })}
                    </div>
                    {issues.preset.map((text) => <p className="text-xs text-[var(--duties-danger)]" key={text}>{text}</p>)}
                    <PromptEntryList
                      entries={entries}
                      focusKey={focusKey}
                      fragments={fragments}
                      issues={issues.entries}
                      onChange={setEntries}
                      onFragmentDraft={onFragmentDraft}
                      onFragmentSaved={() => void listFragments().then(setFragments)}
                      readOnly={readOnly}
                      target={target}
                    />
                    {!readOnly && (
                      <div className="flex flex-wrap items-center gap-2">
                        <Button onClick={addEntry}>+ 新增条目</Button>
                        {unplaced.map((section) => (
                          <Button key={section.name} onClick={() => placeSection(section.name)} title="未放置的静态 section 按 order 自动排在会话历史前；放置后可调整位置">放置 section：{section.name}</Button>
                        ))}
                      </div>
                    )}
                    {target?.implicit.length ? (
                      <ul className="list-disc pl-5 text-[0.65rem] leading-5 text-[var(--duties-tertiary)]">
                        {target.implicit.map((item) => <li key={item.slot}>{item.label}：{item.note}</li>)}
                      </ul>
                    ) : null}
                  </>
                )}

                {!readOnly && (
                  <div className="sticky bottom-0 flex flex-wrap items-center gap-2 border-t border-[var(--duties-border)] bg-[var(--duties-panel)] pt-3">
                    <Button disabled={!dirty || saving} onClick={() => void save()} variant="primary">{saving ? '保存中…' : '保存预设'}</Button>
                    <Button disabled={!dirty || saving} onClick={discard}>放弃修改</Button>
                    <span className="text-[0.65rem] text-[var(--duties-tertiary)]">{dirty ? '有未保存的修改' : '已与磁盘一致'}{mode === 'entries' && issueCount(issues) ? ` · ${issueCount(issues)} 处待修正` : ''}</span>
                  </div>
                )}
              </section>
            )}
          </div>

          <PromptImportDialog
            bindings={bindings}
            existingIds={presets.map((row) => row.id)}
            onClose={() => setImportOpen(false)}
            onImported={(id, importedTarget) => {
                setImportOpen(false); setFragmentDrafts({});
                const editor = targets[importedTarget]?.editor;
                // 插件编辑器的 target：保存后直接去那里编辑。
                if (editor) { void loadLists(); openPluginPanelView(editor.plugin, editor.panel, editor.view); return; }
                void loadLists().then(() => setSelectedId(id));
              }}
            open={importOpen}
            targets={targets}
          />
          {detail && (
            <PromptPreviewDrawer
              bindings={bindings}
              draft={dirty ? (mode === 'raw' ? { raw: rawText } : { preset: draftData }) : {}}
              entries={entries}
              fragments={fragmentDrafts}
              onClose={() => setPreviewOpen(false)}
              onJump={jumpTo}
              open={previewOpen}
              presetId={detail.id}
              presetTarget={detail.target || 'node'}
            />
          )}
        </>
      )}
    </PageShell>
  );
};
