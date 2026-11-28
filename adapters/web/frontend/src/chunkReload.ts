// 部署后旧页面加载旧 chunk 失败时自动刷新一次。
// 为什么：生产部署是整目录替换 dist/，已打开的旧页面懒加载的是旧 hash 文件，必然 404；
// index.html 是 no-cache，刷新一次就能拿到新入口。
// 防循环：sessionStorage 记下刷新时间，窗口期内再次失败说明不是“版本过期”
// （例如服务器真的缺文件或断网），不再刷新，错误交给区域错误边界显示。
// 用时间窗而不是一次性标记：同一个标签页之后再遇到新的部署，仍然可以自动刷新。

export const CHUNK_RELOAD_KEY = 'clonoth:chunk-reload-at';
export const CHUNK_RELOAD_WINDOW_MS = 60_000;

/** 纯判定：上次因 chunk 失败刷新的时间（存储里的原始字符串）距今是否已超过窗口期。 */
export function shouldReloadForStaleChunk(lastReloadAt: string | null, now: number): boolean {
  const last = Number(lastReloadAt);
  if (!lastReloadAt || !Number.isFinite(last) || last <= 0) return true;
  // 时钟回拨（now < last）也按已过期处理，避免永久卡住。
  return now - last >= CHUNK_RELOAD_WINDOW_MS || now < last;
}

interface ReloadEnv {
  storage: Pick<Storage, 'getItem' | 'setItem'>;
  now: () => number;
  reload: () => void;
}

/** 处理一次 chunk 加载失败；返回是否已发起刷新（调用方据此决定是否吞掉错误）。 */
export function handleStaleChunk(env: ReloadEnv): boolean {
  let last: string | null = null;
  try { last = env.storage.getItem(CHUNK_RELOAD_KEY); } catch { /* 存储不可用时按首次处理 */ }
  const now = env.now();
  if (!shouldReloadForStaleChunk(last, now)) return false;
  try { env.storage.setItem(CHUNK_RELOAD_KEY, String(now)); } catch {
    // 记不下时间就无法防循环，宁可不自动刷新。
    return false;
  }
  env.reload();
  return true;
}

/** 入口调用一次。Vite 在懒加载模块或其预加载资源失败时派发 vite:preloadError。 */
export function installStaleChunkReload(): void {
  window.addEventListener('vite:preloadError', (event) => {
    const reloading = handleStaleChunk({
      storage: window.sessionStorage,
      now: () => Date.now(),
      reload: () => window.location.reload(),
    });
    // 正在刷新就吞掉错误，避免刷新前闪出错误提示；否则让错误照常抛给错误边界。
    if (reloading) event.preventDefault();
  });
}
