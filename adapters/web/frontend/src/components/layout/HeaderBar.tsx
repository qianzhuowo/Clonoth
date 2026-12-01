// [2026-12-01] 顶栏标题区的唯一布局：标题块贴着 AppLayout 的侧栏开关按钮左对齐，右侧放操作区。
// 标题左侧间距只由 AppLayout 里侧栏开关按钮的内边距决定，这里不再加左内边距、也不居中限宽；
// 此前聊天 Header 与设置 SettingsHeader 各自写 px-3/sm:px-4 + mx-auto max-w-3xl，主区越宽
// （侧栏收起、右栏关闭、宽屏）标题离左侧越远。
import type { ReactNode } from 'react';

export const HeaderBar = ({ children, actions }: { children: ReactNode; actions?: ReactNode }) => (
  <header className="flex min-w-0 items-center justify-between gap-2 py-2 pr-3 sm:py-3 sm:pr-4">
    <div className="min-w-0 flex-1">{children}</div>
    {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
  </header>
);
