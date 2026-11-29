// [2026-06-01] Sidebar for the full settings view.
// Why: settings mode replaces the conversation list with settings categories while
// keeping the right panel independent. How: render tabs from settingsTabs and route
// all selection through viewStore. Purpose: new settings pages only need registry
// entries and do not require Sidebar or App changes.
import { useMemo, useState } from 'react';

import { useSettingsStore } from '../../store/settingsStore';
import { useViewStore } from '../../store/viewStore';
import { Icon } from '../common';
import { SETTINGS_SECTIONS, type SettingsTabDefinition, useSettingsTabs } from './settingsTabs';

// 搜索匹配标题、id 与登记的关键词；插件页签同样参与（标题来自插件清单）。
function matchesQuery(tab: SettingsTabDefinition, query: string): boolean {
  if (!query) return true;
  const haystack = `${tab.label} ${tab.id} ${tab.keywords || ''}`.toLowerCase();
  return query.toLowerCase().split(/\s+/).every((word) => haystack.includes(word));
}

export const SettingsSidebar = () => {
  const { isConnected } = useSettingsStore();
  const { activeSettingsTab, closeSettings, setSettingsTab } = useViewStore();
  // [plugin-admin 2026-08-23] Plugin settings panels join the same navigation.
  const tabs = useSettingsTabs();
  const [query, setQuery] = useState('');
  const groups = useMemo(() => {
    const q = query.trim();
    return SETTINGS_SECTIONS
      .map((section) => ({ ...section, tabs: tabs.filter((tab) => tab.section === section.id && matchesQuery(tab, q)) }))
      .filter((group) => group.tabs.length > 0);
  }, [tabs, query]);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="border-b border-[var(--duties-border)] p-3">
        <button
          className="mb-3 flex w-full items-center gap-2 px-2 py-1.5 text-left text-xs text-[var(--duties-secondary)] transition-colors hover:bg-[var(--duties-muted)] hover:text-[var(--duties-text)]"
          onClick={closeSettings}
          type="button"
        >
          {/* [2026-06-01] Why: replace the back arrow glyph with Material Symbols.
              How: render the shared Icon using arrow_back. Purpose: settings navigation
              uses the same icon font as the rest of the interface. */}
          <Icon name="arrow_back" size={16} />
          <span>返回聊天</span>
        </button>
        <div className="flex items-center gap-2.5">
          <img src={`${import.meta.env.BASE_URL}logo-sm.jpg`} alt="Console" className="h-8 w-8 rounded-lg" />
          <div>
            <h1 className="font-mono text-base font-semibold tracking-[-0.04em]">设置</h1>
            <p className="text-[0.6rem] text-[var(--duties-tertiary)]">配置分类</p>
          </div>
        </div>
      </div>

      <div className="border-b border-[var(--duties-border)] p-2">
        <input
          aria-label="搜索设置"
          className="w-full border border-[var(--duties-border)] bg-transparent px-2 py-1.5 font-mono text-xs text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]"
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            // 回车直接打开第一条结果，Esc 清空。
            if (event.key === 'Enter' && groups[0]?.tabs[0]) setSettingsTab(groups[0].tabs[0].id);
            if (event.key === 'Escape') setQuery('');
          }}
          placeholder="搜索设置…"
          type="search"
          value={query}
        />
      </div>

      <nav aria-label="设置分区" className="min-h-0 flex-1 overflow-y-auto p-2">
        {groups.length === 0 && (
          <p className="px-3 py-2 text-xs text-[var(--duties-tertiary)]">没有匹配的设置项</p>
        )}
        {groups.map((group) => (
        <div key={group.id} className="mb-2">
        <h2 className="px-3 pb-1 pt-2 font-mono text-[0.55rem] uppercase tracking-[0.18em] text-[var(--duties-tertiary)]">{group.label}</h2>
        {group.tabs.map((tab) => {
          const isActive = tab.id === activeSettingsTab;
          return (
            <button
              aria-current={isActive ? 'page' : undefined}
              aria-label={tab.label}
              // [2026-06-01] Keep the accessible tab name free of decorative icons.
              // Why: the visible label includes an icon for visual scanning, but
              // tests and assistive technology should target the stable text label.
              // How: set aria-label to the registered tab label. Purpose: adding or
              // changing icons does not change the navigation contract.
              className={`mb-1 flex w-full items-center gap-2 px-3 py-2.5 text-left text-xs transition-colors hover:bg-[var(--duties-hover)] ${
                isActive ? 'bg-[var(--duties-muted)] text-[var(--duties-text)]' : 'text-[var(--duties-secondary)]'
              }`}
              key={tab.id}
              onClick={() => setSettingsTab(tab.id)}
              type="button"
            >
              {tab.icon && (
                <span className="w-4 text-center text-[var(--duties-tertiary)]">
                  {/* [2026-06-01] Why: settings tab icons are now Material Symbol names.
                      How: pass tab.icon into the shared Icon instead of printing a
                      stored glyph. Purpose: the registry remains data-driven without
                      keeping emoji or Unicode symbols in visible UI. */}
                  <Icon name={tab.icon} size={16} />
                </span>
              )}
              <span className="font-mono">{tab.label}</span>
            </button>
          );
        })}
        </div>
        ))}
      </nav>

      <div className="border-t border-[var(--duties-border)] p-3">
        <div className="flex items-center gap-2 text-[0.7rem] text-[var(--duties-tertiary)]">
          <span className={`inline-block h-1.5 w-1.5 rounded-full ${isConnected ? 'bg-[var(--duties-success)]' : 'bg-[var(--duties-danger)]'}`} />
          {isConnected ? '已连接' : '已断开'}
        </div>
      </div>
    </div>
  );
};
