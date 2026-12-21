import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";

const logger = createRuntimeLogger("browser", "browser.browserRuntime")
  .withContext({ workspace_id: process.env.BACKYARD_WORKSPACE_ID });

export const DEFAULT_VIEWPORT = Object.freeze({ width: 1280, height: 800 });
export const NAVIGATION_TIMEOUT_MS = 30000;
export const TOOL_TIMEOUT_MS = 10000;
export const DEFAULT_OPERATION_DRAIN_TIMEOUT_MS = 5000;

// 同一预算内复核原集合的新执行句柄；只结束等待，原执行和失败仍由发起方处理。
export async function drainBrowserExecutions(pendingExecutions, timeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS) {
  let timer;
  const timeout = new Promise((resolve) => { timer = setTimeout(resolve, timeoutMs, false); });
  try {
    let batch = pendingExecutions();
    while (batch.length > 0) {
      if (!await Promise.race([Promise.allSettled(batch).then(() => true), timeout])) return false;
      batch = pendingExecutions();
    }
    return true;
  } finally {
    clearTimeout(timer);
  }
}

export function browserRuntimeFailure({ browserId, pageId = null, stage, cause }) {
  const error = new Error(
    `浏览器运行时操作失败: browser_id=${browserId}, page_id=${pageId}, stage=${stage}, code=${cause?.code || "unknown"}`,
    { cause },
  );
  error.code = cause?.code;
  error.statusCode = cause?.statusCode;
  try {
    logger.error("[browser-runtime] 资源生命周期操作失败", { browser_id: browserId, page_id: pageId, stage }, cause);
  } catch (diagnosticError) {
    error.cause = new AggregateError([cause, diagnosticError], "浏览器运行时操作与诊断输出均失败", { cause });
  }
  return error;
}

export class BrowserToolTimeoutError extends Error {
  constructor(label, timeoutMs) {
    super(`${label} 超时: ${timeoutMs}ms；浏览器页面已重置，可重试`);
    this.name = "BrowserToolTimeoutError";
    this.code = "browser_tool_timeout";
    this.timeout_ms = timeoutMs;
    this.retryable = true;
    this.recovery = "page_reset";
  }

  recordRecoveryFailure(cause) {
    this.recovery = "page_reset_failed";
    this.recovery_error = "浏览器页面重置失败: stage=reset_page";
    this.message = `${this.message}；${this.recovery_error}`;
    this.cause = cause;
    try {
      logger.error("[browser-runtime] 页面超时恢复失败", { timeout_ms: this.timeout_ms }, cause);
    } catch (diagnosticError) {
      // 原超时必须继续结算；诊断次错不能令timer或后台恢复catch再抛一次。
      this.cause = new AggregateError([cause, diagnosticError], "浏览器页面恢复与诊断输出均失败", { cause });
    }
  }
}

export function browserLaunchArgs() {
  if (process.platform !== "linux") return [];
  return ["--disable-dev-shm-usage", "--no-sandbox"];
}

export function browserLaunchOptions() {
  const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH?.trim();
  return {
    headless: true,
    handleSIGINT: false,
    handleSIGTERM: false,
    handleSIGHUP: false,
    args: browserLaunchArgs(),
    ...(executablePath ? { executablePath } : {}),
  };
}

function isSerializablePrimitive(value) {
  return value === null || ["string", "number", "boolean"].includes(typeof value);
}

export async function withTimeout(promise, timeoutMs, label, { onTimeout } = {}) {
  let timeoutId;
  let timedOut = false;
  const guardedPromise = Promise.resolve(promise).catch((error) => {
    // 超时恢复可能会导航同一个页面；Playwright 原始动作因此产生的
    // navigation/page 错误不能覆盖统一的可重试超时错误。
    if (timedOut) return new Promise(() => undefined);
    throw error;
  });
  const timeout = new Promise((_, reject) => {
    timeoutId = setTimeout(() => {
      timedOut = true;
      const error = new BrowserToolTimeoutError(label, timeoutMs);
      try {
        // 超时是当前调用的终态；页面 reset 在后台有独立的队列屏障。
        // 这里不能等待导航/新 Page，否则一个 15 秒工具会被恢复动作再次
        // 阻塞，Agent 既收不到可重试结果，后续短操作也无法进入队列。
        const recovery = onTimeout?.(error);
        if (recovery) {
          void Promise.resolve(recovery).catch((recoveryError) => {
            error.recordRecoveryFailure(recoveryError);
          });
        }
      } catch (recoveryError) {
        error.recordRecoveryFailure(recoveryError);
      }
      reject(error);
    }, timeoutMs);
  });
  try {
    return await Promise.race([guardedPromise, timeout]);
  } finally {
    clearTimeout(timeoutId);
  }
}

export function normalizeToolResult(value) {
  if (isSerializablePrimitive(value)) {
    return value;
  }
  if (value === undefined) {
    return null;
  }
  if (Buffer.isBuffer(value)) {
    return {
      type: "buffer",
      byteLength: value.byteLength,
      base64: value.toString("base64"),
    };
  }
  try {
    return JSON.parse(JSON.stringify(value));
  } catch {
    return String(value);
  }
}
