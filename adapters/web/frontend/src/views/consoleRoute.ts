// 控制台路由：视图与设置页签写进 URL（?view=settings&tab=model）。
// 为什么：刷新、分享链接、浏览器前进后退都应回到同一个页面，而不是每次落回聊天。
// 这里只放纯函数，不碰 window 与 store，方便单测；同步逻辑在 viewStore。
// panelOverlay 是临时覆盖层，不进 URL。
import type { ViewMode } from '../store/viewStore';

export const DEFAULT_SETTINGS_TAB = 'general';

export interface ConsoleRoute {
  view: ViewMode;
  /** 只在 view=settings 时有意义。 */
  tab: string;
}

export function parseConsoleRoute(search: string): ConsoleRoute {
  const params = new URLSearchParams(search);
  if (params.get('view') !== 'settings') return { view: 'chat', tab: DEFAULT_SETTINGS_TAB };
  return { view: 'settings', tab: params.get('tab')?.trim() || DEFAULT_SETTINGS_TAB };
}

/** 生成新的查询串；只改 view/tab，保留其他参数。聊天视图不带参数，保持地址干净。 */
export function buildConsoleSearch(currentSearch: string, route: ConsoleRoute): string {
  const params = new URLSearchParams(currentSearch);
  if (route.view === 'settings') {
    params.set('view', 'settings');
    params.set('tab', route.tab);
  } else {
    params.delete('view');
    params.delete('tab');
  }
  const text = params.toString();
  return text ? `?${text}` : '';
}

export function sameConsoleRoute(a: ConsoleRoute, b: ConsoleRoute): boolean {
  return a.view === b.view && (a.view === 'chat' || a.tab === b.tab);
}

export type SettingsTabResolution = 'found' | 'pending' | 'unknown';

/**
 * 判断 URL 里的页签能否显示。插件页签（plugin: 前缀）来自运行时清单，
 * 清单加载完成前不能断定它不存在，否则带插件页签的链接会被错误改写成默认页。
 */
export function resolveSettingsTabId(tabId: string, knownIds: readonly string[], pluginsLoaded: boolean): SettingsTabResolution {
  if (knownIds.includes(tabId)) return 'found';
  if (tabId.startsWith('plugin:') && !pluginsLoaded) return 'pending';
  return 'unknown';
}
