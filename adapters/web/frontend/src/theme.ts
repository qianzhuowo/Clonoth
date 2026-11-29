// [2026-11-29] 主题落地的唯一入口：把 clientPrefsStore.theme 解析成浅/暗，并写到 <html>
// 的 dark 类与 color-scheme 上；配色本身全部由 styles/index.css 的 :root / html.dark 变量决定。
// 首屏由 index.html 的内联脚本按同一规则先行设置（避免闪白），这里在应用启动后接管：
// 偏好变化即时生效，偏好为“跟随系统”时监听系统配色变化。
import { type ThemePreference, useClientPrefsStore } from './store/clientPrefsStore';

export type ResolvedTheme = 'light' | 'dark';

export const SYSTEM_DARK_QUERY = '(prefers-color-scheme: dark)';

export function resolveTheme(preference: ThemePreference, systemPrefersDark: boolean): ResolvedTheme {
  if (preference === 'system') return systemPrefersDark ? 'dark' : 'light';
  return preference;
}

export function applyResolvedTheme(root: HTMLElement, theme: ResolvedTheme): void {
  root.classList.toggle('dark', theme === 'dark');
  root.style.colorScheme = theme;
}

export function installThemeSync(): () => void {
  const media = window.matchMedia?.(SYSTEM_DARK_QUERY);
  const apply = () => {
    const preference = useClientPrefsStore.getState().theme;
    applyResolvedTheme(document.documentElement, resolveTheme(preference, media?.matches ?? false));
  };
  apply();
  const unsubscribe = useClientPrefsStore.subscribe((state, prev) => {
    if (state.theme !== prev.theme) apply();
  });
  media?.addEventListener('change', apply);
  return () => {
    unsubscribe();
    media?.removeEventListener('change', apply);
  };
}
