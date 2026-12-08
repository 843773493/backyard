import { readStreamChunk } from "./streamReader.js";

/**
 * 标准 SSE 帧解析与流消费器。这里只处理传输语义，不解释业务 DTO。
 */

export class SseProtocolError extends Error {
  constructor(message, options) {
    super(message, options);
    this.name = 'SseProtocolError';
  }
}

export function defineSseEvent(decode, handle) {
  return { decode, handle };
}

export function decodeJsonSseData(data, frame) {
  try {
    return JSON.parse(data);
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    throw new SseProtocolError(
      `SSE JSON 无法解析: event=${frame.event} id=${frame.id ?? ''} error=${detail}`,
      { cause: error },
    );
  }
}

export function parseSseFrameBlock(block) {
  let event = 'message';
  let id = null;
  const dataLines = [];
  for (const line of block.split('\n')) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    const separatorIndex = line.indexOf(':');
    const field = separatorIndex === -1 ? line : line.slice(0, separatorIndex);
    let value = separatorIndex === -1 ? '' : line.slice(separatorIndex + 1);
    if (value.startsWith(' ')) {
      value = value.slice(1);
    }
    if (field === 'event') {
      event = value || 'message';
    } else if (field === 'id' && !value.includes('\0')) {
      id = value;
    } else if (field === 'data') {
      dataLines.push(value);
    }
  }
  if (dataLines.length === 0) {
    return null;
  }
  return { event, id, data: dataLines.join('\n') };
}

function assertEventStreamResponse(response) {
  const contentType = response.headers.get('content-type')?.toLowerCase() ?? '';
  if (!contentType.includes('text/event-stream')) {
    throw new SseProtocolError(
      `SSE 响应 Content-Type 错误: ${contentType || '<missing>'}`,
    );
  }
  if (!response.body) {
    throw new SseProtocolError('SSE 响应缺少可读 body');
  }
}

function yieldBetweenEvents() {
  return new Promise((resolve) => {
    globalThis.setTimeout(resolve, 0);
  });
}

const EVENT_BATCH_TIME_MS = 8;

export async function consumeSseResponse(response, options) {
  assertEventStreamResponse(response);
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  const frameParts = [];
  let pendingLineFeed = false;
  let pendingCarriageReturn = false;
  let reachedEnd = false;
  let readFailed = false;
  let yieldDeadline = performance.now() + EVENT_BATCH_TIME_MS;
  const readError = (cause) => {
    readFailed = true;
    return options.readError?.(cause) ?? cause;
  };

  const dispatchBlock = (block) => {
    const frame = parseSseFrameBlock(block);
    if (!frame) {
      return;
    }
    // 事件名来自网络，只认注册表自身的键：用普通下标读取会把 Object.prototype
    // 成员（constructor / toString / __proto__ 等）当成已注册事件并抛出掩盖根因的
    // "definition.decode is not a function"，同时让 '*' 通配漏掉这些事件名。
    const definition = Object.prototype.hasOwnProperty.call(options.events, frame.event)
      ? options.events[frame.event]
      : options.events['*'];
    if (!definition) {
      throw new SseProtocolError(`未注册的 SSE 事件类型: ${frame.event}`);
    }
    definition.handle(definition.decode(frame.data, frame), frame);
  };

  try {
    while (true) {
      const readStarted = performance.now();
      const { done, value } = await readStreamChunk(reader, options, readError);
      // 网络等待不消耗处理时间片；已缓冲的多个网络 chunk 共用同一预算。
      yieldDeadline += performance.now() - readStarted;
      if (value && value.byteLength > 0) {
        options.onActivity?.();
      }
      let decoded = decoder.decode(value ?? new Uint8Array(), { stream: !done });
      if (pendingCarriageReturn) {
        decoded = `\r${decoded}`;
        pendingCarriageReturn = false;
      }
      if (!done && decoded.endsWith('\r')) {
        decoded = decoded.slice(0, -1);
        pendingCarriageReturn = true;
      }
      if (done && pendingCarriageReturn) {
        decoded += '\r';
        pendingCarriageReturn = false;
      }
      let chunk = decoded.includes('\r')
        ? decoded.replace(/\r\n|\r/g, '\n')
        : decoded;
      // 只扫描新片段；跨片段仅携带末尾换行，完整帧交付时再合并正文。
      if (pendingLineFeed) {
        chunk = `\n${chunk}`;
      }

      let frameStart = 0;
      let boundaryIndex = chunk.indexOf('\n\n');
      while (boundaryIndex !== -1 && !options.signal?.aborted) {
        frameParts.push(chunk.slice(frameStart, boundaryIndex));
        dispatchBlock(frameParts.join(''));
        frameParts.length = 0;
        frameStart = boundaryIndex + 2;
        boundaryIndex = chunk.indexOf('\n\n', frameStart);
        if (options.yieldBetweenEvents) {
          // 逐帧保留微任务交接，长批次才让出主线程，避免每帧触发浏览器 4ms 定时器限制。
          if (performance.now() >= yieldDeadline) {
            await yieldBetweenEvents();
            yieldDeadline = performance.now() + EVENT_BATCH_TIME_MS;
          } else if (boundaryIndex !== -1) {
            await Promise.resolve();
          }
        }
      }
      if (options.signal?.aborted) return;
      pendingLineFeed = frameStart < chunk.length && chunk.endsWith('\n');
      const remainder = chunk.slice(frameStart, pendingLineFeed ? -1 : undefined);
      if (remainder) {
        frameParts.push(remainder);
      }
      if (done) {
        reachedEnd = true;
        if (pendingLineFeed) frameParts.push('\n');
        const buffer = frameParts.join('');
        if (buffer.trim()) {
          dispatchBlock(buffer);
        }
        return;
      }
    }
  } catch (error) {
    if (options.signal?.aborted) {
      return;
    }
    throw error;
  } finally {
    try {
      // 已出错的 reader 再 cancel 会以原异常拒绝，覆盖领域错误及其请求身份。
      if (!reachedEnd && !readFailed) await reader.cancel();
    } finally {
      reader.releaseLock();
    }
  }
}
