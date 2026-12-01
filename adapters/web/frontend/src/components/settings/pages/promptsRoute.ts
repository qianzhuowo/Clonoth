// 「提示词」页签的地址参数：?view=settings&tab=prompts&preset=<id>。
// 视图与页签由 viewStore/consoleRoute 统一管理；preset 只是本页内的选择，所以在这里单独读写
// （replaceState，不制造历史记录），离开本页时由页面清掉。
import { useViewStore } from '../../../store/viewStore';

export const PROMPTS_TAB = 'prompts';
const PRESET_PARAM = 'preset';

export function readPresetParam(): string {
  return new URLSearchParams(window.location.search).get(PRESET_PARAM)?.trim() || '';
}

export function writePresetParam(presetId: string): void {
  const url = new URL(window.location.href);
  if (presetId) url.searchParams.set(PRESET_PARAM, presetId);
  else url.searchParams.delete(PRESET_PARAM);
  const next = `${url.pathname}${url.search}${url.hash}`;
  if (next !== `${window.location.pathname}${window.location.search}${window.location.hash}`) {
    window.history.replaceState(window.history.state, '', next);
  }
}

/** 从其他页面跳到「提示词」页并选中某个预设；切页签被未保存确认拦下时什么也不做。 */
export function openPromptsPage(presetId: string): void {
  useViewStore.getState().openSettings(PROMPTS_TAB);
  if (useViewStore.getState().activeSettingsTab === PROMPTS_TAB) writePresetParam(presetId);
}
