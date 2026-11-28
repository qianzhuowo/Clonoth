// 未保存修改的统一登记与离开确认。
// 为什么：切设置页签、返回聊天、浏览器前进后退、关闭标签页都会丢掉编辑中的内容，
// 这些入口必须问同一个问题、走同一个判断，否则总有一条路漏掉。
// 做法：编辑器用 useUnsavedChanges 登记“当前是否有未保存修改”；导航动作统一先调
// confirmDiscardUnsaved()，关闭/刷新页面由 beforeunload 拦截。
import { useEffect, useRef } from 'react';

const checks = new Set<() => boolean>();

const LEAVE_MESSAGE = '当前页面有未保存的修改，离开后将丢失。确定离开吗？';

export function hasUnsavedChanges(): boolean {
  for (const check of checks) {
    if (check()) return true;
  }
  return false;
}

/** 没有未保存修改直接放行；有则询问用户，返回是否允许离开。 */
export function confirmDiscardUnsaved(): boolean {
  return !hasUnsavedChanges() || window.confirm(LEAVE_MESSAGE);
}

/** 编辑器组件登记自己的脏状态；卸载即注销，不需要手动清理。 */
export function useUnsavedChanges(dirty: boolean): void {
  const latest = useRef(dirty);
  latest.current = dirty;
  useEffect(() => {
    const check = () => latest.current;
    const beforeUnload = (event: BeforeUnloadEvent) => {
      if (!check()) return;
      event.preventDefault();
      event.returnValue = '';
    };
    checks.add(check);
    window.addEventListener('beforeunload', beforeUnload);
    return () => {
      checks.delete(check);
      window.removeEventListener('beforeunload', beforeUnload);
    };
  }, []);
}
