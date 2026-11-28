// [2026-06-01] Main content host for registered settings tabs.
// Why: App.tsx should not know which concrete settings page is selected. How: read
// activeSettingsTab from viewStore and resolve the component through settingsTabs.
// Purpose: settings pages can be added, removed, or reordered without changing the
// root application component.
// 页签 id 可能来自 URL：插件页签要等插件清单加载完才能判断是否存在；确认不存在的
// id 改写为默认页（替换历史记录），而不是一直显示另一个页面却挂着错误的地址。
import { Suspense, useEffect } from 'react';

import { usePluginsStore } from '../../store/pluginsStore';
import { replaceSettingsTab, useViewStore } from '../../store/viewStore';
import { DEFAULT_SETTINGS_TAB, resolveSettingsTabId } from '../../views/consoleRoute';
import { useSettingsTabs } from './settingsTabs';

export const SettingsPageHost = () => {
  const activeSettingsTab = useViewStore(state => state.activeSettingsTab);
  const pluginsLoaded = usePluginsStore(state => state.loaded);
  const tabs = useSettingsTabs();
  const resolution = resolveSettingsTabId(activeSettingsTab, tabs.map(tab => tab.id), pluginsLoaded);

  useEffect(() => {
    if (resolution === 'unknown') replaceSettingsTab(DEFAULT_SETTINGS_TAB);
  }, [resolution]);

  if (resolution !== 'found') {
    return (
      <p className="p-6 font-mono text-xs text-[var(--duties-tertiary)]">
        {resolution === 'pending' ? '正在加载插件页签…' : '页签不存在，正在返回默认页…'}
      </p>
    );
  }
  const Page = tabs.find(tab => tab.id === activeSettingsTab)!.Page;
  return (
    <Suspense fallback={<p className="p-6 font-mono text-xs text-[var(--duties-tertiary)]">加载中…</p>}>
      <Page />
    </Suspense>
  );
};
