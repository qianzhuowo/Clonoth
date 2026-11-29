import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import { LS_KEY_CLIENT_PREFS, type ThemePreference } from './store/clientPrefsStore';
import { resolveTheme, SYSTEM_DARK_QUERY } from './theme';

// index.html 的首屏脚本与 resolveTheme 必须对同一份存储得出同一结论，否则刷新时会先闪一下另一套主题。
function runInitScript(stored: string | null, systemDark: boolean) {
  const html = readFileSync(fileURLToPath(new URL('../index.html', import.meta.url)), 'utf8');
  const match = html.match(/<script id="clonoth-theme-init">([\s\S]*?)<\/script>/);
  if (!match) throw new Error('index.html 缺少 clonoth-theme-init 脚本');
  const classes = new Set<string>();
  const root = { classList: { add: (name: string) => classes.add(name) }, style: { colorScheme: '' } };
  const queries: string[] = [];
  const window = { matchMedia: (query: string) => { queries.push(query); return { matches: systemDark }; } };
  const localStorage = { getItem: (key: string) => (key === LS_KEY_CLIENT_PREFS ? stored : null) };
  new Function('window', 'document', 'localStorage', match[1])(window, { documentElement: root }, localStorage);
  return { dark: classes.has('dark'), colorScheme: root.style.colorScheme, queries };
}

describe('theme', () => {
  it('resolves explicit preferences and follows the system otherwise', () => {
    expect(resolveTheme('light', true)).toBe('light');
    expect(resolveTheme('dark', false)).toBe('dark');
    expect(resolveTheme('system', true)).toBe('dark');
    expect(resolveTheme('system', false)).toBe('light');
  });

  it('first-paint script agrees with resolveTheme for every stored preference', () => {
    const prefs: ThemePreference[] = ['light', 'dark', 'system'];
    for (const pref of prefs) {
      for (const systemDark of [true, false]) {
        const result = runInitScript(JSON.stringify({ theme: pref }), systemDark);
        const expected = resolveTheme(pref, systemDark);
        expect(result.dark).toBe(expected === 'dark');
        expect(result.colorScheme).toBe(expected);
      }
    }
    expect(runInitScript(JSON.stringify({ theme: 'system' }), true).queries).toEqual([SYSTEM_DARK_QUERY]);
  });

  it('first-paint script falls back to the system for missing or malformed storage', () => {
    expect(runInitScript(null, true).dark).toBe(true);
    expect(runInitScript('{not json', false).dark).toBe(false);
    expect(runInitScript(JSON.stringify({ theme: 'sepia' }), true).dark).toBe(true);
  });
});
