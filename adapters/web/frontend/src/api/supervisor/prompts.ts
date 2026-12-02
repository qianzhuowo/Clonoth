// 提示词预设管理接口（supervisor/routes/prompts.py，前缀 /v1/admin/config）。
// 这些接口的错误统一是 detail: {message, ...}：409 带当前 revision，422 是校验错误。
// 页面要区分冲突/校验/其它，所以这里抛 PromptApiError（status + message + detail），
// 而不是 supervisorClient 里只拼字符串的 Error。
import { API, fetchWithDeadline, type DeadlineInit } from '../core';
import { getStoredAdminToken } from '../supervisorClient';

export type PromptSourceKind = 'plugin' | 'private' | 'template' | 'missing';
export type PromptRole = 'system' | 'user' | 'assistant';

export interface PromptPresetRow {
  id: string;
  name: string;
  target: string;
  source: PromptSourceKind;
  owner: string;
  path: string;
  revision: string;
  has_template: boolean;
  has_private: boolean;
  bound_nodes: string[];
  error: string | null;
}

export interface PromptBinding {
  node_id: string;
  name: string;
  preset: string;
  explicit: boolean;
  editable: boolean;
  /** 节点要求的预设 target（引擎节点 node；插件接管的节点是插件 target，如 draw.planner）。 */
  target: string;
  revision: string;
  error?: string;
}

/** 文件里的一条条目：文本条目或槽位条目（node：history / section:<name>；插件 target 按其 spec）。 */
export interface PresetEntryData {
  id?: string;
  name?: string;
  role?: PromptRole;
  enabled?: boolean;
  content?: string;
  fragment?: string;
  depth?: number;
  scope?: 'static' | 'dynamic';
  slot?: string;
  /** 槽位的片段位：part → 片段名；null = 停用这个可选片段位。 */
  fragments?: Record<string, string | null>;
}

export interface PresetData {
  id?: string;
  name?: string;
  target?: string;
  merge_adjacent_roles?: boolean;
  entries?: PresetEntryData[];
  [key: string]: unknown;
}

export interface PromptPresetDetail extends PromptPresetRow {
  raw: string | null;
  preset: PresetData | null;
  merge_adjacent_roles?: boolean;
  missing_fragments: string[];
  warnings: string[];
}

export interface PromptFragmentRow {
  name: string;
  source: PromptSourceKind;
  owner: string;
  path: string;
  revision: string;
  has_template: boolean;
  has_private: boolean;
  referenced_by: string[];
}

export interface PromptFragmentDetail extends PromptFragmentRow {
  content: string | null;
}

export interface TargetSlotPart { key: string; label: string; default: string; optional: boolean; placeholders?: string[] }
export interface TargetSlotSpec {
  slot: string; label: string; required?: boolean; max?: number; can_disable?: boolean; before?: string;
  note?: string; parts?: TargetSlotPart[];
}
export interface TargetImplicitSpec { slot: string; label: string; after?: string; before?: string; note?: string }
export interface TargetPresetField { key: string; label: string; type: 'bool'; default: boolean; note?: string }
export interface TargetSection { name: string; order: number }

export interface PromptTargetSpec {
  label: string;
  /** 插件 target：使用这类预设的节点。 */
  nodes?: string[];
  /** 槽位必须按 slots 的顺序出现。 */
  ordered_slots?: boolean;
  roles: PromptRole[];
  scopes: string[];
  slots: TargetSlotSpec[];
  implicit: TargetImplicitSpec[];
  preset_fields: TargetPresetField[];
  entry: { id_pattern: string; fields: string[]; rules: string[] };
  /** 这类预设在插件面板里编辑（主「提示词」页只列出并跳转）：设置页签 plugin:<plugin>:<panel> 的面板内视图 view。 */
  editor?: { plugin: string; panel: string; view: string; label: string };
  sections: TargetSection[];
  dynamic_sections: TargetSection[];
}

export interface PreviewMessage {
  index: number;
  role: string;
  content: string;
  multimodal: boolean;
  dynamic: boolean;
  chars: number;
  tokens_est: number;
}

export interface PreviewSegment {
  kind: string;
  label: string;
  owner: string;
  ref: Record<string, unknown> | string | null;
  message_index: number | null;
  range: [number, number] | null;
  tokens_est?: number;
}

export interface PreviewResponse {
  node_id: string;
  preset: { id: string; name: string; draft: boolean; merge_adjacent_roles: boolean };
  session_id: string;
  messages: PreviewMessage[];
  segments: PreviewSegment[];
  summary: Record<string, unknown> & { messages: number; tokens_est: number };
  warnings: string[];
  tools: { included: boolean; tool_mode?: string; note?: string };
}

export interface PreviewRequest {
  node_id: string;
  preset_id?: string;
  preset?: PresetData;
  raw?: string;
  fragments?: Record<string, string>;
  session_id?: string;
  sample_input?: string;
}

/** 导入酒馆（SillyTavern）预设的报告（engine/prompt_presets_st.py StImport.report）。 */
export interface StImportReport {
  order_source: string;
  merge_note: string;
  skipped_markers: { identifier: string; name: string; meaning: string; enabled: boolean }[];
  macros_mapped: { entry_id: string; macro: string; to: string; count: number }[];
  macros_unmapped: { entry_id: string; macro: string; count: number }[];
  ignored_fields: string[];
  notes: string[];
  warnings: string[];
}

export interface StImportRequest {
  source: string | Record<string, unknown>;
  preset_id: string;
  name?: string;
  target?: string;
  dry_run: boolean;
  bind?: { node_id: string; revision: string };
}

export interface StImportPreview {
  ok: boolean;
  preset: PresetData;
  raw: string;
  report: StImportReport;
  /** 转换结果未通过 A 的预设校验时的错误。 */
  error: string | null;
  /** 同 id 的预设已存在（保存会 409）。 */
  exists: boolean;
}

export class PromptApiError extends Error {
  readonly status: number;
  readonly detail: Record<string, unknown>;

  constructor(status: number, message: string, detail: Record<string, unknown>) {
    super(message);
    this.name = 'PromptApiError';
    this.status = status;
    this.detail = detail;
  }
}

const BASE = '/admin/config';
const part = (value: string) => encodeURIComponent(value);
// 片段名可以分级（persona/cat），路由是 {name:path}，逐级编码保留斜杠。
const fragmentPart = (name: string) => name.split('/').map(part).join('/');

async function request<T>(path: string, init: DeadlineInit = {}): Promise<T> {
  const headers: Record<string, string> = { Authorization: `Bearer ${getStoredAdminToken()}` };
  if (init.body !== undefined) headers['Content-Type'] = 'application/json';
  const resp = await fetchWithDeadline(`${API}${BASE}${path}`, { ...init, headers: { ...headers, ...(init.headers as Record<string, string> || {}) } });
  if (!resp.ok) {
    let detail: Record<string, unknown> = {};
    try {
      const body = await resp.json();
      detail = typeof body.detail === 'object' && body.detail ? body.detail : { message: String(body.detail || '') };
    } catch { /* 非 JSON 响应 */ }
    const message = typeof detail.message === 'string' && detail.message ? detail.message : `请求失败（${resp.status}）`;
    throw new PromptApiError(resp.status, message, detail);
  }
  return resp.json() as Promise<T>;
}

const json = (method: string, body: unknown): DeadlineInit => ({ method, body: JSON.stringify(body) });

export const listPrompts = () => request<{ presets: PromptPresetRow[]; bindings: PromptBinding[] }>('/prompts');
export const getPromptTargets = () => request<{ targets: Record<string, PromptTargetSpec> }>('/prompts/targets');
export const getPreset = (id: string) => request<PromptPresetDetail>(`/prompts/${part(id)}`);

export const savePreset = (id: string, revision: string, body: { preset: PresetData } | { raw: string }) =>
  request<{ ok: boolean; id: string; revision: string; warnings: string[] }>(`/prompts/${part(id)}`, json('PUT', { revision, ...body }));

export const deletePreset = (id: string, revision: string) =>
  request<{ ok: boolean; id: string; source: PromptSourceKind; revision: string }>(`/prompts/${part(id)}?revision=${part(revision)}`, { method: 'DELETE' });

export const copyPreset = (id: string, newId: string, name?: string) =>
  request<{ ok: boolean; id: string; revision: string }>(`/prompts/${part(id)}/copy`, json('POST', { new_id: newId, name: name || null }));

export const listFragments = () => request<PromptFragmentRow[]>('/prompts/fragments');
export const getFragment = (name: string) => request<PromptFragmentDetail>(`/prompts/fragments/${fragmentPart(name)}`);
export const saveFragment = (name: string, revision: string, content: string) =>
  request<{ ok: boolean; name: string; revision: string }>(`/prompts/fragments/${fragmentPart(name)}`, json('PUT', { revision, content }));

/** 删私有片段：有模板即恢复默认；没有模板时只能删未被引用的片段。 */
export const deleteFragment = (name: string, revision: string) =>
  request<{ ok: boolean; name: string; source: PromptSourceKind; revision: string }>(`/prompts/fragments/${fragmentPart(name)}?revision=${part(revision)}`, { method: 'DELETE' });

export const setNodePreset = (nodeId: string, revision: string, preset: string) =>
  request<{ ok: boolean; node_id: string; preset: string; revision: string }>(`/nodes/${part(nodeId)}/preset`, json('PUT', { revision, preset }));

export const previewPrompt = (body: PreviewRequest) => request<PreviewResponse>('/prompts/preview', json('POST', body));

export const previewStImport = (body: Omit<StImportRequest, 'dry_run' | 'bind'>) =>
  request<StImportPreview>('/prompts/import', json('POST', { ...body, dry_run: true }));

export const saveStImport = (body: Omit<StImportRequest, 'dry_run'>) =>
  request<{ ok: boolean; id: string; revision: string; bound: { node_id: string; preset: string } | null }>(
    '/prompts/import', json('POST', { ...body, dry_run: false }));
