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

const recoveryByUrl = new Map();
const MAX_HANDSHAKES = 8;
const retryDelay = attempt => Math.min(1000 * 2 ** attempt, 30_000);

function delayRetry(ms, done) {
  const timer = setTimeout(finish, ms);
  function finish() {
    clearTimeout(timer);
    globalThis.removeEventListener?.("online", finish);
    done();
  }
  globalThis.addEventListener?.("online", finish, { once: true });
  return finish;
}

// 同一入口只保留一份物理退避。观察者自己保留单项失败次数和游标。
class ConnectionRecovery {
  generation = 0;
  observers = 0;
  attempt = 0;
  waiting = new Set();
  itemDelays = new Set();
  establishedAt;
  resume;

  disconnected() {
    if (this.resume) return;
    this.generation++;
    if (this.establishedAt !== undefined && performance.now() - this.establishedAt >= 30_000)
      this.attempt = 0;
    this.establishedAt = undefined;
    this.resume = delayRetry(retryDelay(this.attempt++), () => {
      this.resume = undefined;
      for (const done of this.waiting) done();
    });
    for (const wake of this.itemDelays) wake();
  }

  wait(signal) {
    return new Promise(resolve => {
      const done = () => {
        this.waiting.delete(done);
        signal?.removeEventListener("abort", done);
        resolve();
      };
      this.waiting.add(done);
      signal?.addEventListener("abort", done, { once: true });
    });
  }
}

/** 仅单项失败使用有限预算；物理故障由同一入口的所有观察共同等待。 */
export async function runWithRealtimeReconnect(operation, signal, { retryLimit = 6, url } = {}) {
  if (!Number.isInteger(retryLimit) || retryLimit < 0 || retryLimit > 6)
    throw new RangeError("实时订阅重试次数必须为 0 至 6 的整数");
  const recovery = url && (recoveryByUrl.get(url) ?? new ConnectionRecovery());
  if (recovery) {
    recoveryByUrl.set(url, recovery);
    recovery.observers++;
  }
  let attempt = 0, retryPending = false;
  try {
    while (!signal?.aborted) {
      if (recovery?.resume) {
        await recovery.wait(signal);
        continue;
      }
      let establishedAt, generation = recovery?.generation;
      const sent = () => {
        generation = recovery?.generation;
        if (retryPending) attempt++;
        retryPending = false;
      };
      try {
        if (!url) sent();
        return await operation(() => { establishedAt ??= performance.now(); }, sent);
      } catch (error) {
        if (signal?.aborted) return;
        const disconnection = error instanceof RealtimeDisconnectedError;
        if (!disconnection && !(error instanceof RealtimeTransportError && isTemporaryRealtimeStatus(error.status)))
          throw error;
        // 父连接换代后的旧 reader 可能直到退避结束才报错。等待不算稳定运行，也不另扣一次。
        if (recovery && (error.parentDisconnected || generation !== recovery.generation)) continue;
        if ((!disconnection || error.stableWindowEligible) && establishedAt !== undefined
          && performance.now() - establishedAt >= 30_000) attempt = 0;
        if (attempt >= retryLimit) throw new RealtimeConnectionExhaustedError(
          "实时订阅连续重连失败，已停止重试", { cause: error });
        retryPending = true;
        if (!recovery?.resume) await new Promise(resolve => {
          const wake = delayRetry(retryDelay(attempt), () => {
            recovery?.itemDelays.delete(wake);
            signal?.removeEventListener("abort", wake);
            resolve();
          });
          recovery?.itemDelays.add(wake);
          signal?.addEventListener("abort", wake, { once: true });
        });
      }
    }
  } finally {
    if (recovery && --recovery.observers === 0) {
      recovery.resume?.();
      recoveryByUrl.delete(url);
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
  authenticated = false;
  handshakes = 0;
  queue = new Set();
  priority = new Set();
  closed = false;
  idleTimer;
  lastFrameAt = 0;
  constructor(url, credential) {
    this.url = url;
    this.credential = credential;
    void this.connect().catch((error) => this.fail(error));
  }
  async connect() {
    let token;
    try { token = await this.credential; }
    catch (error) {
      if (isTemporaryRealtimeStatus(error?.status)) throw new RealtimeDisconnectedError("无法取得 Gateway 凭据", { cause: error });
      throw error;
    }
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
      this.authenticated = true;
      const recovery = recoveryByUrl.get(this.url);
      if (recovery) recovery.establishedAt = performance.now();
      this.drain();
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
      if (frame.type === "waiting" || frame.type === "resume") {
        if (!Number.isSafeInteger(frame.handshake_id) || frame.handshake_id < 1)
          throw new RealtimeProtocolError("实时订阅缺少握手代次");
        if (!pending.events) return;
        if (frame.type === "waiting") {
          if (!pending.handshaking || frame.handshake_id <= (pending.generation ?? 0)) return;
          pending.generation = frame.handshake_id;
          pending.waiting = true;
          this.finishHandshake(pending);
        } else if (pending.waiting && pending.generation === frame.handshake_id) {
          pending.waiting = false;
          this.enqueue(frame.subscription_id);
        }
      } else if (frame.type === "event" || frame.type === "heartbeat") {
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
        this.finishHandshake(pending);
        if (ok && this.idleTimer === undefined) {
          this.idleTimer = setTimeout(this.checkConnectionIdle, REALTIME_IDLE_TIMEOUT_MS);
        }
        pending.resolve(
          { events, signal: pending.lifetime.signal, status: frame.status, ok, headers, errorBody: frame.error_body },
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
      this.rejectSubscription(frame.subscription_id, error, true);
    }
  }
  rejectSubscription(identity, error, cancel = false) {
    const pending = this.pending.get(identity);
    if (!pending) return;
    if (cancel || (pending.generation && pending.events)) this.send({ type: "unsubscribe", subscription_id: identity, headers: {} });
    pending.lifetime.abort(error);
    pending.reject(error);
    pending.controller.error(error);
    this.release(identity);
  }
  finishHandshake(pending) {
    if (!pending.handshaking) return;
    pending.handshaking = false;
    this.handshakes--;
    this.drain();
  }
  enqueue(id) {
    const pending = this.pending.get(id);
    if (!pending) return;
    this.queue.add(id);
    if (pending.path === "/api/gateway/management/gateways/events" || pending.path === "/api/gateway/workspaces/events")
      this.priority.add(id);
    this.drain();
  }
  drain() {
    if (this.closed || !this.authenticated) return;
    while (this.priority.size || this.queue.size) {
      const id = (this.priority.size ? this.priority : this.queue).values().next().value;
      if (this.handshakes >= MAX_HANDSHAKES || this.closed) break;
      const pending = this.pending.get(id);
      this.priority.delete(id);
      this.queue.delete(id);
      try {
        const admission = pending.onSend?.(pending.lifetime.signal);
        if (admission) {
          // 等待原连接时沿用本轮响应头期限，不占握手名额。恢复后重新排队复核。
          admission.then(() => this.enqueue(id), error => this.rejectSubscription(id, error));
          continue;
        }
      } catch (error) {
        this.rejectSubscription(id, error);
        continue;
      }
      if (!this.pending.has(id)) continue;
      pending.handshaking = true;
      this.handshakes++;
      if (pending.generation) {
        this.send({ type: "resume", subscription_id: id, handshake_id: pending.generation, headers: {} });
        continue;
      }
      const { request } = pending;
      this.send({
        type: "subscribe", subscription_id: id, ...request,
        headers: request.headers ?? {}, method: request.method ?? "GET",
      });
    }
  }
  open(request, signal, headerTimeoutMs, onSend) {
    const identity = ++nextId;
    return new Promise((resolve, reject) => {
      const cancel = (readerCancelled = false) => {
        const pending = this.pending.get(identity);
        if (!pending) return;
        pending.lifetime.abort(signal?.reason);
        pending.reject(
          signal?.reason ?? new DOMException("实时订阅已取消", "AbortError"),
        );
        if (!readerCancelled) pending.controller.close();
        if (pending.handshaking || pending.generation || !pending.events) this.send({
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
        request, onSend, lifetime: new AbortController(),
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
          if (pending.handshaking && !pending.generation) this.send({
            type: "unsubscribe",
            subscription_id: identity,
            headers: {},
          });
          this.rejectSubscription(identity, error);
        }, headerTimeoutMs),
      };
      this.pending.set(identity, pending);
      signal?.addEventListener("abort", abort, { once: true });
      this.enqueue(identity);
    });
  }
  release(identity) {
    const pending = this.pending.get(identity);
    if (!pending) return;
    clearTimeout(pending.timer);
    pending.cancel();
    pending.pullDone?.();
    pending.events = undefined;
    this.priority.delete(identity);
    this.queue.delete(identity);
    this.pending.delete(identity);
    this.finishHandshake(pending);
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
    this.closed = true;
    const parentDisconnected = error instanceof RealtimeDisconnectedError ||
      (error instanceof TypeError && !(error instanceof RealtimeProtocolError));
    if (parentDisconnected) recoveryByUrl.get(this.url)?.disconnected();
    for (const [identity, pending] of this.pending) {
      // 共享连接失败沿各自发起路径交付，不能改写同一个异常的订阅归属。
      const failure = error instanceof RealtimeTransportError
        ? new RealtimeTransportError(error.status, error.message, error.requestId,
          { detail: error.detail, path: pending.path, subscriptionId: identity, cause: error })
        : parentDisconnected
          ? new RealtimeDisconnectedError(error.message,
            { path: pending.path, subscriptionId: identity, cause: error,
              stableWindowEligible: error.stableWindowEligible })
        : error;
      if (parentDisconnected) failure.parentDisconnected = true;
      if (!this.authenticated && failure instanceof RealtimeTransportError && failure.status === 401)
        failure.localAuthRejected = true;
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
  onSend,
) {
  if (signal?.aborted) return Promise.reject(signal.reason);
  let channel = channels.get(url);
  if (!channel) {
    channel = new RealtimeChannel(url, Promise.resolve(credential));
    channels.set(url, channel);
  }
  return channel.open(request, signal, headerTimeoutMs, onSend);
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
  const signal = subscription.signal ?? options.signal;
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
      try {
        const handling = definition.handle(definition.decode(value.data, value), value, signal);
        if (handling) await handling;
      } catch (error) {
        if (options.signal?.aborted) return;
        throw signal?.aborted ? signal.reason : error;
      }
      if (signal?.aborted && !options.signal?.aborted) throw signal.reason;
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
