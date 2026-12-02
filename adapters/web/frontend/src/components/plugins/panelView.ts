// 打开插件设置页签时要落到的面板内视图。面板页自己用 location.hash 切视图；宿主只在打开页签时
// 把它作为 iframe 地址的 hash 转交一次，不解析。用于“这个预设在插件面板里编辑”的跳转。
import { useViewStore } from '../../store/viewStore';

const pending = new Map<string, string>();

/** 页签渲染时取走（只用一次）。 */
export function takePanelView(tabKey: string): string {
  const view = pending.get(tabKey) || '';
  pending.delete(tabKey);
  return view;
}

/** 打开插件设置页签 plugin:<plugin>:<panel> 并落到面板内的 view；切页签被未保存确认拦下时什么也不做。 */
export function openPluginPanelView(plugin: string, panel: string, view: string): void {
  const key = `plugin:${plugin}:${panel}`;
  pending.set(key, view);
  useViewStore.getState().openSettings(key);
  if (useViewStore.getState().activeSettingsTab !== key) pending.delete(key);
}
