// [2026-06-01] Header for the full settings view.
// Why: settings mode replaces the chat title with the active settings category.
// How: resolve activeSettingsTab through the same registry used by the sidebar and
// page host. Purpose: the shell header remains a slot and App.tsx stays data-driven.
import { Suspense } from 'react';

import { useViewStore } from '../../store/viewStore';
import { Icon } from '../common';
import { HeaderBar } from '../layout/HeaderBar';
import { getSettingsTab } from './settingsTabs';

export const SettingsHeader = () => {
  const activeSettingsTab = useViewStore(state => state.activeSettingsTab);
  const tab = getSettingsTab(activeSettingsTab);

  return (
    <HeaderBar actions={tab.HeaderActions && <Suspense fallback={null}><tab.HeaderActions /></Suspense>}>
      <h2 className="truncate font-mono text-sm font-semibold tracking-[-0.03em]">设置</h2>
      <div className="mt-1 flex items-center gap-1.5 font-mono text-[0.6rem] text-[var(--duties-tertiary)]">
        <span className="inline-flex items-center gap-1.5">
          {/* [2026-06-01] Why: header fallback used a literal bullet glyph.
              How: render the tab's Material Symbol name and fall back to tune.
              Purpose: the settings header no longer emits decorative Unicode. */}
          <Icon name={tab.icon || 'tune'} size={14} />
          <span>{tab.label}</span>
        </span>
      </div>
    </HeaderBar>
  );
};
