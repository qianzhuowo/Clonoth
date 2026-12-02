// [2026-06-01] Settings tab registry for the full settings view.
// Why: adding settings pages should be a registration change, not another App.tsx
// conditional. How: each tab provides a label, order, main Page, and optional right
// panel component. Purpose: the settings sidebar, host, and right panel all resolve
// pages from the same data source.
import { createElement, lazy, useMemo, useState, type ComponentType } from 'react';

import { SessionConfigPanel } from './SessionConfigPanel';

// 设置页按需加载：首屏只需要聊天，设置页各自成 chunk，进入对应页签才下载。
// 渲染处（SettingsPageHost / SettingsRightPanel / SettingsHeader）负责 Suspense；
// 部署后旧 chunk 404 由 chunkReload.ts 统一刷新处理。
// 同一模块的多个导出（模型页与它的 HeaderActions、各右栏面板）共用一个 import()，
// Vite 会把它们放进同一个 chunk。
function lazyNamed<M>(load: () => Promise<M>, name: keyof M): ComponentType {
  return lazy(() => load().then((module) => ({ default: module[name] as unknown as ComponentType })));
}

const loadModelPage = () => import('./pages/ModelSettingsPage');
const loadContextPanels = () => import('./panels/SettingsContextPanels');

const GeneralSettingsPage = lazyNamed(() => import('./pages/GeneralSettingsPage'), 'GeneralSettingsPage');
const ClientSettingsPage = lazyNamed(() => import('./pages/ClientSettingsPage'), 'ClientSettingsPage');
const ModelSettingsPage = lazyNamed(loadModelPage, 'ModelSettingsPage');
const ModelHeaderActions = lazyNamed(loadModelPage, 'ModelHeaderActions');
const AudioSettingsPage = lazyNamed(() => import('./pages/AudioSettingsPage'), 'AudioSettingsPage');
const QQSettingsPage = lazyNamed(() => import('./pages/QQSettingsPage'), 'QQSettingsPage');
const UsageSettingsPage = lazyNamed(() => import('./pages/UsageSettingsPage'), 'UsageSettingsPage');
const MonitorSettingsPage = lazyNamed(() => import('./pages/MonitorSettingsPage'), 'MonitorSettingsPage');
const SystemSettingsPage = lazyNamed(() => import('./pages/SystemSettingsPage'), 'SystemSettingsPage');
const ApprovalsSettingsPage = lazyNamed(() => import('./pages/ApprovalsSettingsPage'), 'ApprovalsSettingsPage');
const AgentsSettingsPage = lazyNamed(() => import('./pages/AgentsSettingsPage'), 'AgentsSettingsPage');
const PromptsSettingsPage = lazyNamed(() => import('./pages/PromptsSettingsPage'), 'PromptsSettingsPage');
const ToolsSettingsPage = lazyNamed(() => import('./pages/ToolsSettingsPage'), 'ToolsSettingsPage');
const AutomationSettingsPage = lazyNamed(() => import('./pages/AutomationSettingsPage'), 'AutomationSettingsPage');
const AdvancedSettingsPage = lazyNamed(() => import('./pages/AdvancedSettingsPage'), 'AdvancedSettingsPage');
const AgentsSettingsRightPanel = lazyNamed(loadContextPanels, 'AgentsSettingsRightPanel');
const ToolsSettingsRightPanel = lazyNamed(loadContextPanels, 'ToolsSettingsRightPanel');
const AutomationSettingsRightPanel = lazyNamed(loadContextPanels, 'AutomationSettingsRightPanel');

// 侧栏分区：对话相关能力 / 系统与客户端设置 / 插件贡献的页签。
// 分区只影响侧栏分组与搜索结果的归类，不改变页签 id 与 URL。
export type SettingsSectionId = 'chat' | 'system' | 'plugin';

export const SETTINGS_SECTIONS: ReadonlyArray<{ id: SettingsSectionId; label: string }> = [
  { id: 'chat', label: '对话' },
  { id: 'system', label: '设置' },
  { id: 'plugin', label: '插件' },
];

export interface SettingsTabDefinition {
  id: string;
  label: string;
  section: SettingsSectionId;
  /** 侧栏搜索额外匹配的词（页内主要内容），标题太短时靠它找到页面。 */
  keywords?: string;
  // [2026-06-01] Why: settings icon values used to be literal Unicode glyphs.
  // How: keep the field as a string but store Material Symbol names instead.
  // Purpose: renderers can pass the value directly to the shared Icon component.
  icon?: string;
  order: number;
  Page: ComponentType;
  RightPanel?: ComponentType;
  /** Buttons shown on the right of the settings header for this tab. */
  HeaderActions?: ComponentType;
}

const ModelSettingsRightPanel = () => {
  // [2026-06-01] Reuse the existing session model helper for the Model tab's
  // right column. Why: the main Model page edits global defaults, while the right
  // column should still explain or edit the current session's inherited override.
  // How: create the element without JSX so this registry can remain the requested
  // settingsTabs.ts file. Purpose: settings mode keeps the requested 60/40 right-
  // panel structure without reintroducing the old full-height model override.
  return createElement(SessionConfigPanel, { focus: 'model', sessionId: 'no-session' });
};

export const settingsTabs: SettingsTabDefinition[] = ([
  { id: 'general', section: 'system', label: '通用', keywords: '主题 语言 入口节点', icon: 'tune', order: 0, Page: GeneralSettingsPage },
  // [2026-06-01] Register browser-only preferences as a first-class settings tab.
  // Why: auto-approval and render defaults are local frontend choices, not backend
  // policy. How: point the new Client tab to ClientSettingsPage. Purpose: future
  // client preferences can be added without editing App.tsx or settings hosts.
  { id: 'client', section: 'system', label: '客户端', keywords: '自动审批 渲染 朗读 tts 浏览器', icon: 'display_settings', order: 1, Page: ClientSettingsPage },
  { id: 'model', section: 'chat', label: '模型', keywords: '渠道 channel provider 备用 fallback 视觉 角色 api key', icon: 'model_training', order: 2, Page: ModelSettingsPage, RightPanel: ModelSettingsRightPanel, HeaderActions: ModelHeaderActions },
  { id: 'audio', section: 'chat', label: '语音', keywords: 'mimo ryza onnx tts asr 合成 转写 音色 audio voice', icon: 'graphic_eq', order: 3, Page: AudioSettingsPage },
  // [2026-06-02] Register the full P0/P1 settings surface requested by operators.
  // Why: system, approvals, agents, tools, skills, MCP, automation, and advanced raw
  // config are independent settings domains. How: add each page with a Material
  // Symbol icon, explicit order, and contextual right panel. Purpose: future settings
  // navigation remains data-driven through this one registry.
  { id: 'qq', section: 'chat', label: 'QQ', keywords: 'onebot 群聊 私聊 防抖 合并转发 分段 表情 回执 触发', icon: 'forum', order: 3.2, Page: QQSettingsPage },
  { id: 'usage', section: 'system', label: '用量', keywords: 'token 计费 定价 费用', icon: 'monitoring', order: 3.5, Page: UsageSettingsPage },
  { id: 'monitor', section: 'system', label: '监控', keywords: '链路 入站 出站 投递 回执 死信 重试 审计 配置变更', icon: 'hub', order: 3.7, Page: MonitorSettingsPage },
  { id: 'system', section: 'system', label: '系统', keywords: '重启 重载 运行状态 runtime', icon: 'settings_power', order: 4, Page: SystemSettingsPage },
  { id: 'approvals', section: 'chat', label: '审批', icon: 'approval', order: 5, Page: ApprovalsSettingsPage },
  { id: 'agents', section: 'chat', label: '节点', keywords: 'agent node yaml 委派', icon: 'smart_toy', order: 6, Page: AgentsSettingsPage, RightPanel: AgentsSettingsRightPanel },
  { id: 'prompts', section: 'chat', label: '提示词', keywords: 'prompt preset 预设 片段 fragment 系统提示词 role 预览', icon: 'edit_document', order: 6.5, Page: PromptsSettingsPage },
  { id: 'tools', section: 'chat', label: '工具', keywords: 'tool python 脚本 风险', icon: 'build', order: 7, Page: ToolsSettingsPage, RightPanel: ToolsSettingsRightPanel },
  { id: 'automation', section: 'chat', label: '自动化', keywords: '定时 cron schedule', icon: 'schedule', order: 10, Page: AutomationSettingsPage, RightPanel: AutomationSettingsRightPanel },
  { id: 'advanced', section: 'system', label: '高级', keywords: 'yaml runtime policy 安全策略', icon: 'code', order: 11, Page: AdvancedSettingsPage },
] satisfies SettingsTabDefinition[]).sort((a, b) => a.order - b.order);

export function getSettingsTab(tabId: string): SettingsTabDefinition {
  // [2026-06-01] Unknown tab ids fall back to the first registered settings page.
  // Why: stale links or future removed tabs should not blank the settings view. How:
  // resolve through the registry and return settingsTabs[0] as a safe default.
  // Purpose: the host and right panel share identical fallback behavior.
  // [AutoC 2026-08-28] 插件页签也参与解析：plugin: 前缀的 id 在静态表中
  // 必然不存在，此前回退到第一项“通用”，header 副标题永远显示“通用”。
  return pluginSettingsTabs().find(tab => tab.id === tabId)
    || settingsTabs.find(tab => tab.id === tabId)
    || settingsTabs[0];
}

// [plugin-admin 2026-08-23] Plugin-declared settings pages.
// Why: plugins can declare panel slot 'settings' in PLUGIN_META; the manager
// plugin uses it to own one full settings tab without a frontend build. How:
// merge the static registry with the runtime manifest — each plugin panel
// becomes a tab whose Page renders a chrome-less PluginPanel iframe (no title
// bar; the settings sidebar already names the tab). Purpose: settings
// navigation stays data-driven for plugins exactly as for built-ins.
// [AutoC 2026-08-25] Settings panels fill the area between the two rails.
// Why: the previous wrapper (padding + max-w-4xl card) followed the built-in
// page convention but narrowed the iframe and added unwanted margins — plugin
// pages carry their own internal padding. Horizontal overflow is the panel
// page's own compression problem, not the container's. How: render the
// chrome-less PluginPanel directly so the iframe fills the main column, which
// by layout sits between the two sidebars. Purpose: no host-side chrome; the
// constraint is the layout itself.
import { usePluginsStore } from '../../store/pluginsStore';
import { PluginPanel } from '../plugins/PluginPanel';
import { takePanelView } from '../plugins/panelView';

function pluginSettingsTabs(): SettingsTabDefinition[] {
  const panels = usePluginsStore.getState().settingsPanels;
  return panels.map((panel) => ({
    id: panel.key,
    label: panel.title,
    section: 'plugin' as const,
    icon: panel.icon || 'extension',
    order: 100,
    Page: function PluginSettingsPage() {
      // 从别处跳来时要落到的面板内视图（openPluginPanelView），只在页签打开时取一次。
      const [view] = useState(() => takePanelView(panel.key));
      return createElement(PluginPanel, {
        chrome: false,
        view,
        entry: panel.entry,
        sessionId: '',
        title: panel.title,
        onClose: () => undefined,
      });
    },
  }));
}

export function useSettingsTabs(): SettingsTabDefinition[] {
  const settingsPanels = usePluginsStore((s) => s.settingsPanels);
  return useMemo(() => [...settingsTabs, ...pluginSettingsTabs()], [settingsPanels]);
}
