// 局部错误边界：某个区域（设置页、右栏、插件 slot、消息区）渲染抛错时，
// 只把该区域换成错误提示，其余界面照常可用，避免整页白屏。
// 与 public/error-overlay.js 分工：那边兜底 React 之外的全局脚本错误，这里只管组件树。
import { Component, type ErrorInfo, type ReactNode } from 'react';

interface ErrorBoundaryProps {
  children?: ReactNode;
  /** 区域名称，显示在错误提示里，便于用户描述是哪块坏了。 */
  label: string;
  /** 变化时自动清除错误（如切换设置页签），不必手动点重试。 */
  resetKey?: string;
  /** 自定义降级内容；插件 slot 这类嵌在消息里的小区域可以选择静默。 */
  fallback?: (error: Error, retry: () => void) => ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
  resetKey?: string;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null, resetKey: this.props.resetKey };

  static getDerivedStateFromError(error: Error): Partial<ErrorBoundaryState> {
    return { error };
  }

  static getDerivedStateFromProps(props: ErrorBoundaryProps, state: ErrorBoundaryState): Partial<ErrorBoundaryState> | null {
    if (props.resetKey !== state.resetKey) return { error: null, resetKey: props.resetKey };
    return null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error(`[ErrorBoundary:${this.props.label}]`, error, info.componentStack);
  }

  private retry = (): void => {
    this.setState({ error: null });
  };

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    if (this.props.fallback) return this.props.fallback(error, this.retry);
    return (
      <section className="m-3 border border-[var(--duties-danger)]/40 bg-[var(--duties-danger)]/5 p-3 text-xs text-[var(--duties-text)]" role="alert">
        <p className="mb-1 font-mono font-semibold text-[var(--duties-danger)]">「{this.props.label}」渲染出错</p>
        <p className="mb-2 break-all font-mono text-[0.7rem] text-[var(--duties-secondary)]">{String(error.message || error)}</p>
        <div className="flex gap-2">
          <button className="border border-[var(--duties-border)] px-2 py-1 hover:bg-[var(--duties-muted)]" onClick={this.retry} type="button">重试</button>
          <button className="border border-[var(--duties-border)] px-2 py-1 hover:bg-[var(--duties-muted)]" onClick={() => window.location.reload()} type="button">刷新页面</button>
        </div>
      </section>
    );
  }
}
