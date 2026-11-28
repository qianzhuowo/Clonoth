// [2026-06-01] Dedicated application view store for chat/settings mode.
// Why: settings navigation is an application shell concern, not model/admin
// configuration data. How: keep the active view and active settings tab in a small
// Zustand store. Purpose: App.tsx can select a registered view without growing new
// modal booleans or business conditionals.
// 视图与页签同时是 URL 状态（views/consoleRoute.ts）：初始值取自地址栏，变化后由
// installConsoleRouteSync 写回。所有导航动作先经 confirmDiscardUnsaved，未保存的
// 编辑不会被切页签、返回聊天或浏览器后退悄悄丢掉。
import { create } from 'zustand';

import { confirmDiscardUnsaved } from '../hooks/useUnsavedChanges';
import {
  DEFAULT_SETTINGS_TAB,
  buildConsoleSearch,
  parseConsoleRoute,
  sameConsoleRoute,
  type ConsoleRoute,
} from '../views/consoleRoute';
import { usePluginsStore } from './pluginsStore';
import { useSettingsStore } from './settingsStore';

export type ViewMode = 'chat' | 'settings';

// Panel overlay — temporarily replaces the default left/right panel content.
// id is a free-form string matched by viewRegistry; null = show default content.
// intent is an opaque payload forwarded to the panel page on mount (postMessage).
export interface PanelOverlayState {
  left: string | null;
  right: string | null;
  leftIntent?: unknown;
  rightIntent?: unknown;
}

export interface ViewState {
  viewMode: ViewMode;
  activeSettingsTab: string;
  panelOverlay: PanelOverlayState;
  /** [AutoC 2026-08-25] Opaque open-intent handed to the panel page on mount.
   * Plugins pass any object; the host forwards it via postMessage and never
   * inspects it. Cleared on overlay switch/close. */
  openSettings: (tab?: string) => void;
  closeSettings: () => void;
  setSettingsTab: (tab: string) => void;
  setPanelOverlay: (panel: 'left' | 'right', id: string | null, intent?: unknown) => void;
  clearPanelOverlays: () => void;
}

const _emptyOverlay: PanelOverlayState = { left: null, right: null };

/** 进入某个页签时的界面副作用；点击切换与浏览器前进后退共用。 */
function enterSettingsTab(tab: string): void {
  // [AutoC 2026-08-28] 切换页签时清除上一页签的编辑器目标，插件页右栏
  // 回到提示文本（与内置页签的“未选中显示帮助”行为一致）。
  try {
    usePluginsStore.getState().setPluginEditorTarget(null);
  } catch { /* store 不可用时忽略 */ }
  // [AutoC 2026-08-28] 移动端：插件页签无编辑器时右栏常驻提示块会以
  // 全屏遮罩盖住主区。Why: AppLayout 在 <768px 把右栏渲染为 fixed
  // overlay，常驻提示块没有信息量却每次盖屏。How: 进入插件页签时
  // 主动收起；点开条目时由 editor bus 重新展开。桌面不受影响。
  if (tab.startsWith('plugin:') && window.matchMedia('(max-width: 767px)').matches) {
    try { useSettingsStore.getState().setRightPanelOpen(false); } catch { /* ignore */ }
  }
}

const initialRoute = parseConsoleRoute(window.location.search);

export const useViewStore = create<ViewState>((set, get) => ({
  viewMode: initialRoute.view,
  activeSettingsTab: initialRoute.tab,
  panelOverlay: { ..._emptyOverlay },

  openSettings: (tab) => {
    const nextTab = tab || DEFAULT_SETTINGS_TAB;
    const s = get();
    if (s.viewMode === 'settings' && s.activeSettingsTab === nextTab) return;
    if (!confirmDiscardUnsaved()) return;
    enterSettingsTab(nextTab);
    set({ viewMode: 'settings', activeSettingsTab: nextTab, panelOverlay: { ..._emptyOverlay } });
  },

  closeSettings: () => {
    if (get().viewMode === 'chat') return;
    if (!confirmDiscardUnsaved()) return;
    set({ viewMode: 'chat' });
  },

  setSettingsTab: (tab) => {
    if (get().activeSettingsTab === tab) return;
    if (!confirmDiscardUnsaved()) return;
    enterSettingsTab(tab);
    set({ activeSettingsTab: tab });
  },

  setPanelOverlay: (panel, id, intent) => set((s) => {
    const next: PanelOverlayState = { ...s.panelOverlay, [panel]: id };
    if (panel === 'right') next.rightIntent = intent;
    else next.leftIntent = intent;
    return { panelOverlay: next };
  }),

  clearPanelOverlays: () => set({
    panelOverlay: { ..._emptyOverlay },
  }),
}));

function currentRoute(): ConsoleRoute {
  const s = useViewStore.getState();
  return { view: s.viewMode, tab: s.activeSettingsTab };
}

function routeUrl(route: ConsoleRoute): string {
  const { pathname, search, hash } = window.location;
  return `${pathname}${buildConsoleSearch(search, route)}${hash}`;
}

// 规范化（如未知页签回落默认页）只替换当前历史记录，不额外制造一条“后退”记录。
let replaceNextRouteWrite = false;

/** 把无效页签改成默认页；不询问未保存（此时没有可编辑的页面挂载）。 */
export function replaceSettingsTab(tab: string): void {
  replaceNextRouteWrite = true;
  useViewStore.setState({ activeSettingsTab: tab });
  replaceNextRouteWrite = false;
}

/** 在主应用挂载时调用：store → URL 写回，浏览器前进后退 → store。返回清理函数。 */
export function installConsoleRouteSync(): () => void {
  const write = (replace: boolean) => {
    const url = routeUrl(currentRoute());
    if (url === `${window.location.pathname}${window.location.search}${window.location.hash}`) return;
    if (replace) window.history.replaceState(null, '', url);
    else window.history.pushState(null, '', url);
  };
  // 补全不完整的地址（如只有 ?view=settings）。
  write(true);

  const unsubscribe = useViewStore.subscribe((s, prev) => {
    if (s.viewMode === prev.viewMode && s.activeSettingsTab === prev.activeSettingsTab) return;
    write(replaceNextRouteWrite);
  });

  const onPopState = () => {
    const target = parseConsoleRoute(window.location.search);
    if (sameConsoleRoute(target, currentRoute())) return;
    if (!confirmDiscardUnsaved()) {
      // 用户选择继续编辑：地址栏已经变了，推回当前页面的地址。
      window.history.pushState(null, '', routeUrl(currentRoute()));
      return;
    }
    if (target.view === 'settings') {
      enterSettingsTab(target.tab);
      useViewStore.setState({ viewMode: 'settings', activeSettingsTab: target.tab, panelOverlay: { ..._emptyOverlay } });
    } else {
      useViewStore.setState({ viewMode: 'chat' });
    }
  };
  window.addEventListener('popstate', onPopState);

  return () => {
    unsubscribe();
    window.removeEventListener('popstate', onPopState);
  };
}
