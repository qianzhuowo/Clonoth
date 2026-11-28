// 请求层唯一出口：所有 HTTP 调用都经过 fetchWithDeadline。
// 为什么：低配服务器繁忙或连接半断时 fetch 可能永远不返回，按钮会一直停在
// “处理中”。给每个请求一个等待上限，超时后抛出明确的中文错误，由调用方照常提示。
export const API = '/v1';

/** 读请求（GET/HEAD）等待响应头的上限。 */
const READ_TIMEOUT_MS = 30_000;
/** 写请求的默认上限；比读宽松，因为保存配置、拉取模型列表要等后端访问上游。 */
const WRITE_TIMEOUT_MS = 120_000;
/** 上传、语音转写/合成、上下文压缩这类明确的长耗时操作。 */
export const LONG_TIMEOUT_MS = 600_000;

export class RequestTimeoutError extends Error {
  constructor(timeoutMs: number, method: string) {
    const seconds = Math.round(timeoutMs / 1000);
    // 写操作超时不代表没生效（服务器可能已处理只是没及时回），提示用户核对。
    const hint = method === 'GET' || method === 'HEAD' ? '请稍后重试' : '请刷新核对操作是否已生效后再重试';
    super(`请求超时（${seconds} 秒未响应），服务器可能繁忙，${hint}`);
    this.name = 'TimeoutError';
  }
}

export interface DeadlineInit extends RequestInit {
  /** 覆盖默认超时；只给确实需要长等待的接口使用。 */
  timeoutMs?: number;
}

/**
 * 带截止时间的 fetch。计时只覆盖“等到响应头”这一段：响应头到了说明服务器
 * 已经在处理并开始回传，正文（附件、文件）可能很大，不应被同一个计时器掐断。
 * 调用方传入的 signal 仍然有效，取消时原样抛出 AbortError。
 */
export async function fetchWithDeadline(input: string, init: DeadlineInit = {}): Promise<Response> {
  const { timeoutMs, signal: callerSignal, ...rest } = init;
  const method = (rest.method || 'GET').toUpperCase();
  const limit = timeoutMs ?? (method === 'GET' || method === 'HEAD' ? READ_TIMEOUT_MS : WRITE_TIMEOUT_MS);
  const controller = new AbortController();
  const onCallerAbort = () => controller.abort(callerSignal?.reason);
  if (callerSignal) {
    if (callerSignal.aborted) onCallerAbort();
    else callerSignal.addEventListener('abort', onCallerAbort, { once: true });
  }
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, limit);
  try {
    return await fetch(input, { ...rest, signal: controller.signal });
  } catch (error) {
    if (timedOut) throw new RequestTimeoutError(limit, method);
    throw error;
  } finally {
    clearTimeout(timer);
    callerSignal?.removeEventListener('abort', onCallerAbort);
  }
}
