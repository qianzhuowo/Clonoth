import { describe, expect, it } from 'vitest';

import { buildConsoleSearch, parseConsoleRoute, resolveSettingsTabId, sameConsoleRoute } from './consoleRoute';

describe('consoleRoute', () => {
  it('解析视图与页签，缺省落到聊天/默认页', () => {
    expect(parseConsoleRoute('')).toEqual({ view: 'chat', tab: 'general' });
    expect(parseConsoleRoute('?view=settings&tab=model')).toEqual({ view: 'settings', tab: 'model' });
    expect(parseConsoleRoute('?view=settings')).toEqual({ view: 'settings', tab: 'general' });
    expect(parseConsoleRoute('?view=bogus&tab=model').view).toBe('chat');
  });

  it('只改 view/tab，保留其他参数；聊天视图不带参数', () => {
    expect(buildConsoleSearch('?x=1', { view: 'settings', tab: 'plugin:a:b' })).toBe('?x=1&view=settings&tab=plugin%3Aa%3Ab');
    expect(buildConsoleSearch('?view=settings&tab=model&x=1', { view: 'chat', tab: 'model' })).toBe('?x=1');
    expect(buildConsoleSearch('?view=settings&tab=model', { view: 'chat', tab: 'model' })).toBe('');
  });

  it('解析与生成互逆', () => {
    const route = { view: 'settings' as const, tab: 'plugin:mgr:main' };
    expect(parseConsoleRoute(buildConsoleSearch('', route))).toEqual(route);
  });

  it('聊天视图比较时忽略页签', () => {
    expect(sameConsoleRoute({ view: 'chat', tab: 'a' }, { view: 'chat', tab: 'b' })).toBe(true);
    expect(sameConsoleRoute({ view: 'settings', tab: 'a' }, { view: 'settings', tab: 'b' })).toBe(false);
  });

  it('插件页签在清单加载前判为待定，加载后不存在才判为未知', () => {
    const known = ['general', 'model'];
    expect(resolveSettingsTabId('model', known, false)).toBe('found');
    expect(resolveSettingsTabId('plugin:x:y', known, false)).toBe('pending');
    expect(resolveSettingsTabId('plugin:x:y', known, true)).toBe('unknown');
    expect(resolveSettingsTabId('nope', known, false)).toBe('unknown');
  });
});
