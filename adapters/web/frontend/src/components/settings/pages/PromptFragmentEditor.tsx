// 片段就地编辑（保存 / 恢复默认 / 删除，带 revision 与 409 冲突处理）与冲突提示。
// 提示词结构编辑器（PromptLayoutEditor）的条目与槽位片段位共用；样式来自共享的 styles/prompt-layout.css。
import { useEffect, useState } from 'react';

import { PromptApiError, deleteFragment, getFragment, saveFragment } from '../../../api/supervisor/prompts';
import { useUnsavedChanges } from '../../../hooks/useUnsavedChanges';
import { errorText, notify } from '../../../store/toastStore';
import { Button, Icon } from '../../common';

interface FragmentEditorProps {
  name: string;
  readOnly?: boolean;
  /** 未保存的片段内容作为预览草稿上报（undefined = 没有草稿）。 */
  onDraft: (name: string, content: string | undefined) => void;
  onSaved: () => void;
}

export const FragmentEditor = ({ name, readOnly = false, onDraft, onSaved }: FragmentEditorProps) => {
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
      setMeta(`${row.source === 'private' ? (row.has_template ? '私有（覆盖模板）' : '私有') : row.source === 'template' ? '模板' : row.source}${row.referenced_by.length ? ` · 被 ${row.referenced_by.join('、')} 引用` : ''}`);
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
      setFiles((current) => ({ ...current, hasPrivate: true }));
      notify.success(`片段 ${name} 已保存`);
      onSaved();
    } catch (err) {
      if (err instanceof PromptApiError && err.status === 409) setConflict(String(err.detail.revision ?? ''));
      else setError(err instanceof PromptApiError ? err.message : errorText(err, '保存片段失败'));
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
    <div className="ple-builtin-editor">
      {conflict !== '' && <ConflictNotice onOverwrite={() => void save(conflict)} onReload={() => void load()} subject={`片段 ${name}`} />}
      <label className="ple-field">
        <span>片段 {name}.md（被多个预设共用时，修改对它们同时生效；未保存的修改会用于预览）</span>
        <textarea
          aria-label={`片段 ${name} 内容`}
          className="ple-textarea"
          disabled={loading || readOnly}
          onChange={(e) => setContent(e.target.value)}
          spellCheck={false}
          value={loading ? '加载中…' : content}
        />
      </label>
      {error && <p className="ple-notice danger" role="alert">{error}</p>}
      <div className="ple-body-actions">
        <span className="ple-builtin-state" data-dirty={dirty ? 'true' : 'false'}>{meta}{dirty ? ' · 未保存' : ''}</span>
        {!readOnly && removable && (
          <button className="ple-btn ple-btn-small ple-btn-danger" disabled={saving} onClick={() => void remove()} type="button">
            {files.hasTemplate ? '恢复默认' : '删除片段'}
          </button>
        )}
        {!readOnly && (
          <button className="ple-btn ple-btn-small ple-btn-primary" disabled={!dirty || saving} onClick={() => void save()} type="button">
            {saving ? '保存中…' : '保存片段'}
          </button>
        )}
      </div>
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
