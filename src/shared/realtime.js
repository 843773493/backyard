import { readStreamChunk } from "./streamReader.js";

/** 容忍三个 15 秒的实时心跳周期。 */
export const REALTIME_IDLE_TIMEOUT_MS = 45_000;

export class RealtimeProtocolError extends Error {}
export function defineRealtimeEvent(decode, handle) { return { decode, handle }; }

export class RealtimeDisconnectedError extends TypeError {
  constructor(message, context = {}) {
    super(message, { cause: context.cause });
    this.subscriptionId = context.subscriptionId;
    this.path = context.path;
    this.stableWindowEligible = context.stableWindowEligible ?? true;
  }
}
export class RealtimeConnectionExhaustedError extends Error {}

export function isTemporaryRealtimeStatus(status) {
  return status === 502 || status === 503 || status === 504;
}

/** 工作台与独立页面共用重试预算；永久拒绝与协议错误不重试。 */
export async function runWithRealtimeReconnect(operation, signal) {
  let attempt = 0;
  while (!signal?.aborted) {
    let establishedAt;
    try {
      return await operation(() => {
        establishedAt ??= performance.now();
      });
    }
    catch (error) {
      if (signal?.aborted) return;
      const disconnection = error instanceof RealtimeDisconnectedError;
      if (!disconnection && !(error instanceof RealtimeTransportError && isTemporaryRealtimeStatus(error.status)))
        throw error;
      // 首帧快照后立即断开的源不能反复清零；至少稳定运行两个心跳周期。
      if ((!disconnection || error.stableWindowEligible)
        && establishedAt !== undefined && performance.now() - establishedAt >= 30_000) attempt = 0;
      if (attempt >= 6) throw new RealtimeConnectionExhaustedError(
        "实时订阅连续重连失败，已停止重试", { cause: error });
      await new Promise(resolve => {
        const done = () => {
          clearTimeout(timer);
          signal?.removeEventListener("abort", done);
          globalThis.removeEventListener?.("online", done);
          resolve();
        };
        const timer = setTimeout(done, Math.min(1000 * 2 ** attempt++, 30_000));
        signal?.addEventListener("abort", done, { once: true });
        // 浏览器确认重新上线时立即恢复原订阅，仍使用同一重试预算。
        globalThis.addEventListener?.("online", done, { once: true });
      });
    }
  }
}
export class RealtimeTransportError extends Error {
  constructor(status, message, requestId, context = {}) {
    super(message, { cause: context.cause });
    this.status = status;
    this.requestId = requestId;
    this.detail = context.detail;
    this.subscriptionId = context.subscriptionId;
    this.path = context.path;
  }
}
const channels = new Map();
let nextId = 0;
/** 每个入口 Gateway 共用一个连接；业务模块不直接持有 WebSocket。 */
class RealtimeChannel {
  url;
  credential;
  socket;
  pending = new Map();
  ready;
  resolveReady;
  rejectReady;
  closed = false;
  idleTimer;
  lastFrameAt = 0;
  constructor(url, credential) {
    this.url = url;
    this.credential = credential;
    this.ready = new Promise((resolve, reject) => {
      this.resolveReady = resolve;
      this.rejectReady = reject;
    });
    // 失败只交付给已登记的订阅，避免无消费者的 ready Promise 产生额外未处理异常。
    void this.ready.catch(() => {});
    void this.connect().catch((error) => this.fail(error));
  }
  async connect() {
    const token = await this.credential;
    if (this.closed) return;
    const socket = (this.socket = new WebSocket(this.url));
    socket.onopen = () => this.send({ type: "auth", token, headers: {} });
    socket.onmessage = (event) => {
      try {
        this.lastFrameAt = performance.now();
        this.receive(event.data);
      } catch (error) {
        this.fail(error);
      }
    };
    socket.onerror = () =>
      this.fail(new RealtimeDisconnectedError("Gateway 实时连接失败"));
    socket.onclose = (event) =>
      this.fail(
        new RealtimeDisconnectedError(`Gateway 实时连接已断开 (${event.code})`),
      );
  }
  send(frame) {
    if (this.socket?.readyState === WebSocket.OPEN)
      this.socket.send(JSON.stringify(frame));
  }
  checkConnectionIdle = () => {
    const remaining = REALTIME_IDLE_TIMEOUT_MS - (performance.now() - this.lastFrameAt);
    if (remaining > 0) {
      this.idleTimer = setTimeout(this.checkConnectionIdle, remaining);
      return;
    }
    this.fail(new RealtimeDisconnectedError(
      `Gateway 实时连接超过 ${REALTIME_IDLE_TIMEOUT_MS}ms 未收到任何帧`,
      { stableWindowEligible: false },
    ));
  };

  receive(raw) {
    if (typeof raw !== "string")
      throw new RealtimeProtocolError("实时帧必须为 JSON 文本");
    const frame = JSON.parse(raw);
    if (!frame || typeof frame !== "object")
      throw new RealtimeProtocolError("实时控制帧必须为对象");
    if (frame.type === "ready") {
      this.resolveReady();
      return;
    }
    if (frame.subscription_id === undefined) {
      if (frame.type === "error")
        throw new RealtimeTransportError(
          frame.status ?? 500,
          frame.message ?? "实时连接失败",
          frame.request_id ?? null,
          { detail: frame.detail },
        );
      throw new RealtimeProtocolError("实时控制帧缺少订阅 ID");
    }
    if (
      !Number.isInteger(frame.subscription_id) ||
      frame.subscription_id < 1
    )
      throw new RealtimeProtocolError("实时控制帧类型或订阅 ID 无效");
    const pending = this.pending.get(frame.subscription_id);
    if (!pending) return;
    try {
      if (typeof frame.type !== "string")
        throw new RealtimeProtocolError("实时控制帧缺少类型");
      if (frame.type === "event" || frame.type === "heartbeat") {
        if (pending.events) throw new RealtimeProtocolError("实时事件早于响应头");
        if (frame.type === "event" && (typeof frame.event !== "string" || !("data" in frame)
          || (frame.id != null && typeof frame.id !== "string")))
          throw new RealtimeProtocolError("实时事件信封无效");
        pending.unacknowledged += new TextEncoder().encode(raw).byteLength;
        pending.controller.enqueue(frame);
        pending.pullDone?.();
        pending.pullDone = undefined;
      } else if (frame.type === "headers") {
        if (!Number.isInteger(frame.status) || !frame.headers)
          throw new RealtimeProtocolError("实时订阅响应头无效");
        clearTimeout(pending.timer);
        const events = pending.events;
        if (!events) throw new RealtimeProtocolError("实时订阅重复返回响应头");
        const headers = new Headers(frame.headers);
        const ok = frame.status >= 200 && frame.status < 300;
        pending.events = undefined;
        if (ok && this.idleTimer === undefined) {
          this.idleTimer = setTimeout(this.checkConnectionIdle, REALTIME_IDLE_TIMEOUT_MS);
        }
        pending.resolve(
          { events, status: frame.status, ok, headers, errorBody: frame.error_body },
        );
      } else if (frame.type === "end") {
        if (pending.events) throw new RealtimeProtocolError("实时订阅在响应头之前结束");
        pending.controller.close();
        this.release(frame.subscription_id);
      } else if (frame.type === "error") {
        const error = new RealtimeTransportError(
          frame.status ?? 500,
          frame.message ?? "实时订阅失败",
          frame.request_id ?? null,
          { detail: frame.detail, subscriptionId: frame.subscription_id, path: pending.path },
        );
        this.rejectSubscription(frame.subscription_id, error);
      } else throw new RealtimeProtocolError(`未知实时控制帧: ${frame.type}`);
    } catch (error) {
      this.send({ type: "unsubscribe", subscription_id: frame.subscription_id, headers: {} });
      this.rejectSubscription(frame.subscription_id, error);
    }
  }
  rejectSubscription(identity, error) {
    const pending = this.pending.get(identity);
    if (!pending) return;
    pending.reject(error);
    pending.controller.error(error);
    this.release(identity);
  }
  open(request, signal, headerTimeoutMs) {
    const identity = ++nextId;
    return new Promise((resolve, reject) => {
      const cancel = (readerCancelled = false) => {
        const pending = this.pending.get(identity);
        if (!pending) return;
        pending.reject(
          signal?.reason ?? new DOMException("实时订阅已取消", "AbortError"),
        );
        if (!readerCancelled) pending.controller.close();
        this.send({
          type: "unsubscribe",
          subscription_id: identity,
          headers: {},
        });
        this.release(identity);
      };
      let controller;
      const events = new ReadableStream(
        {
          start(value) {
            controller = value;
          },
          pull: () => {
            const pending = this.pending.get(identity);
            if (!pending) return;
            // 高水位为 0，只有原 reader 消费完已缓冲字节才确认，后端据此反压单个订阅。
            if (pending.unacknowledged) {
              this.send({
                type: "ack",
                subscription_id: identity,
                consumed_bytes: pending.unacknowledged,
                headers: {},
              });
              pending.unacknowledged = 0;
            }
            return new Promise((done) => {
              pending.pullDone = done;
            });
          },
          cancel: () => cancel(true),
        },
        { highWaterMark: 0 },
      );
      const abort = () => cancel();
      const pending = {
        path: request.path,
        resolve,
        reject,
        controller,
        events,
        cancel: () => signal?.removeEventListener("abort", abort),
        unacknowledged: 0,
        timer: setTimeout(() => {
          const error = new RealtimeDisconnectedError(
            `请求超时: ${request.path}；等待实时响应头超过 ${headerTimeoutMs}ms`,
            { subscriptionId: identity, path: request.path },
          );
          reject(error);
          controller.error(error);
          this.send({
            type: "unsubscribe",
            subscription_id: identity,
            headers: {},
          });
          this.release(identity);
        }, headerTimeoutMs),
      };
      this.pending.set(identity, pending);
      signal?.addEventListener("abort", abort, { once: true });
      void this.ready.then(
        () => {
          if (this.pending.has(identity))
            this.send({
              type: "subscribe",
              subscription_id: identity,
              ...request,
              headers: request.headers ?? {},
              method: request.method ?? "GET",
            });
        },
        (error) => {
          reject(error);
        },
      );
    });
  }
  release(identity) {
    const pending = this.pending.get(identity);
    if (!pending) return;
    clearTimeout(pending.timer);
    pending.cancel();
    pending.pullDone?.();
    pending.events = undefined;
    this.pending.delete(identity);
    if (!this.pending.size) this.close();
  }
  close() {
    this.closed = true;
    clearTimeout(this.idleTimer);
    if (channels.get(this.url) === this) channels.delete(this.url);
    this.socket?.close();
  }
  fail(error) {
    if (this.closed) return;
    this.rejectReady(error);
    for (const [identity, pending] of this.pending) {
      // 共享连接失败沿各自发起路径交付，不能改写同一个异常的订阅归属。
      const failure = error instanceof RealtimeTransportError
        ? new RealtimeTransportError(error.status, error.message, error.requestId,
          { detail: error.detail, path: pending.path, subscriptionId: identity, cause: error })
        : error instanceof RealtimeDisconnectedError
          ? new RealtimeDisconnectedError(error.message,
            { path: pending.path, subscriptionId: identity, cause: error,
              stableWindowEligible: error.stableWindowEligible })
        : error;
      this.rejectSubscription(identity, failure);
    }
    this.close();
  }
}

/** 页面内按入口 URL 共享连接，具体 owner 保留自己的路由与游标。 */
export function openRealtimeSubscription(
  url,
  credential,
  request,
  signal,
  headerTimeoutMs = 90000,
) {
  if (signal?.aborted) return Promise.reject(signal.reason);
  let channel = channels.get(url);
  if (!channel) {
    channel = new RealtimeChannel(url, Promise.resolve(credential));
    channels.set(url, channel);
  }
  return channel.open(request, signal, headerTimeoutMs);
}

export function invalidateRealtimeConnection(url) {
  channels
    .get(url)
    ?.fail(
      new RealtimeDisconnectedError("Gateway 凭据已改变，重新认证实时连接"),
    );
}

/** 直接消费结构化事件；心跳只更新当前订阅的活动时间，不进入业务回调。 */
export async function consumeRealtimeEvents(subscription, options) {
  const reader = subscription.events.getReader();
  let ended = false, readFailed = false;
  let deadline = performance.now() + 8;
  try {
    while (!options.signal?.aborted) {
      const started = performance.now();
      const { done, value } = await readStreamChunk(reader, {
        ...options,
        idleTimeoutError: options.idleTimeoutMs === undefined ? undefined : timeoutMs => {
          const cause = options.idleTimeoutError?.(timeoutMs);
          return new RealtimeDisconnectedError(
            cause?.message ?? `实时订阅超过 ${timeoutMs}ms 未收到任何数据`,
            { cause, stableWindowEligible: false },
          );
        },
      }, cause => {
        readFailed = true;
        return options.readError?.(cause) ?? cause;
      });
      deadline += performance.now() - started;
      if (done) { ended = true; return; }
      if (options.signal?.aborted) return;
      options.onActivity?.();
      if (value.type === "heartbeat") continue;
      const definition = Object.hasOwn(options.events, value.event)
        ? options.events[value.event] : options.events["*"];
      if (!definition) throw new RealtimeProtocolError(`未注册的实时事件类型: ${value.event}`);
      const handling = definition.handle(definition.decode(value.data, value), value);
      if (handling) await handling;
      if (options.yieldBetweenEvents) {
        await Promise.resolve();
        if (performance.now() >= deadline) {
          await new Promise(resolve => setTimeout(resolve, 0));
          deadline = performance.now() + 8;
        }
      }
    }
  } finally {
    try { if (!ended && !readFailed) await reader.cancel(); }
    finally { reader.releaseLock(); }
  }
}
