export function readStreamChunk(reader, { idleTimeoutMs, idleTimeoutError, signal }, readError) {
  if (idleTimeoutMs !== undefined && idleTimeoutMs <= 0) {
    throw new Error(`事件流空闲超时必须大于 0: ${idleTimeoutMs}`);
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    let timeoutId;
    const finish = (callback, value) => {
      if (settled) {
        return;
      }
      settled = true;
      if (timeoutId !== undefined) {
        globalThis.clearTimeout(timeoutId);
      }
      signal?.removeEventListener('abort', handleAbort);
      callback(value);
    };
    const handleAbort = () => finish(
      reject,
      new DOMException('事件流读取已中止', 'AbortError'),
    );

    if (signal?.aborted) {
      handleAbort();
      return;
    }
    signal?.addEventListener('abort', handleAbort, { once: true });
    if (idleTimeoutMs !== undefined) {
      timeoutId = globalThis.setTimeout(() => {
        finish(
          reject,
          idleTimeoutError?.(idleTimeoutMs)
            ?? new Error(`事件流超过 ${idleTimeoutMs}ms 未收到任何数据`),
        );
      }, idleTimeoutMs);
    }
    void reader.read().then(
      (result) => finish(resolve, result),
      (error) => finish(reject, readError(error)),
    );
  });
}

