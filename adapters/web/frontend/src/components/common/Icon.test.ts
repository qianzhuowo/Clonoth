import { describe, expect, it } from 'vitest';

import settingsTabsSource from '../settings/settingsTabs.ts?raw';
import toolCallCardSource from '../chat/ToolCallCard.tsx?raw';
import { hasIcon } from './Icon';

// Icon 不认识的名字会原样显示成文字（设置导航里叠出来的 “forum” 就是这样）。
// 设置导航与工具卡片的图标名都写成 `icon: '...'` 字面量，逐个确认在 ICON_MAP 里。
const iconLiterals = (source: string) => [...source.matchAll(/\bicon: '([a-z_]+)'/g)].map((match) => match[1]);

describe('icon names', () => {
  it.each([
    ['settingsTabs.ts', settingsTabsSource],
    ['ToolCallCard.tsx', toolCallCardSource],
  ])('%s only uses known SVG icons', (_file, source) => {
    const names = iconLiterals(source);
    expect(names.length).toBeGreaterThan(5);
    expect(names.filter((name) => !hasIcon(name))).toEqual([]);
  });
});
