import { errorMessage } from "../../utils/errorMessage";
import { RealtimeConnectionExhaustedError, RealtimeProtocolError } from "../../../../../shared/realtime.js";
import { ObservationInvalidatedError, sharedObservation } from "./sharedObservation";
import { admitConnection, onConnectionInvalidated, requestConnection, type ConnectionTarget } from "../gateway/connectionDirectory";
import { consumeRealtimeEvents, REALTIME_IDLE_TIMEOUT_MS, type ConsumeRealtimeEventsOptions, type RealtimeSubscription } from "../../../../../shared/realtime.js";
import {
  getApiBaseUrl,
  getGatewayToken,
  invalidateGatewayToken,
  isLocalAuthRejection,
  readHttpErrorDetail,
  HttpRequestError,
  isTransientNetworkError,
  isWorkspaceStartupRejection,
  withWorkspaceStartup,
  onGatewayTokenInvalidated,
  RAW_RESPONSE_HEADER_TIMEOUT_MS,
} from "../http";
import {
  openRealtimeSubscription,
  invalidateRealtimeConnection,
  isTemporaryRealtimeStatus,
  RealtimeDisconnectedError,
  RealtimeTransportError,
  runWithRealtimeReconnect,
} from "../../../../../shared/realtime.js";
export type { RealtimeSubscriptionRequest } from "../../../../../shared/realtime.js";
import type { RealtimeSubscriptionRequest } from "../../../../../shared/realtime.js";
export type RealtimeSubscriptionOptions = ConsumeRealtimeEventsOptions & {
  retryLimit?: number;
  target?: ConnectionTarget;
  onConnected?: (headers: Headers) => void;
  onDisconnected?: (error: unknown) => void;
  /** 有限领域流允许 owner 正常结束，常驻观察默认恢复。 */
  allowEnd?: boolean | (() => boolean);
};
/** 连接重试已由统一入口结清，业务层不能再叠加传输重试。 */
export { RealtimeConnectionExhaustedError };

export interface ObservationFailure {
  id: string;
  message: string;
  category: "denied" | "protocol" | "exhausted" | "capacity" | "stopped";
  diagnostic?: string;
  retry?: () => void;
  recovering?: boolean;
}

let occurrence = 0;
/** 一次停止只产生一个发生身份。请求编号用于诊断，不决定合并或重试。 */
export function observationFailure(error: unknown, retry?: () => void): ObservationFailure {
  const reason = error instanceof RealtimeConnectionExhaustedError ? error.cause : error;
  const origin = reason instanceof RealtimeDisconnectedError ? reason.cause ?? reason : reason;
  const http = origin instanceof HttpRequestError || origin instanceof RealtimeTransportError ? origin : undefined;
  const category = error instanceof RealtimeConnectionExhaustedError ? "exhausted"
    : error instanceof ObservationInvalidatedError || http && [401, 403].includes(http.status) ? "denied"
    : error instanceof RealtimeProtocolError ? "protocol" : "stopped";
  const diagnostic = [http?.status, http?.path, http?.requestId && "request_id=" + http.requestId,
    origin && origin !== error ? errorMessage(origin) : null].filter(Boolean).join(" · ");
  return { id: "sync-" + ++occurrence, category, message: errorMessage(error), diagnostic: diagnostic || undefined,
    retry: category === "denied" || category === "protocol" || http && [400, 404, 405, 422].includes(http.status) ? undefined : retry };
}

/** 唯一的浏览器事件订阅入口；重连重新调用 request，领域 owner 提供自己的最新游标。 */
export async function consumeRealtimeSubscription(
  port: number,
  request: () => RealtimeSubscriptionRequest,
  options: RealtimeSubscriptionOptions,
): Promise<void> {
  const idleTimeoutMs = options.idleTimeoutMs ?? REALTIME_IDLE_TIMEOUT_MS;
  if (!Number.isFinite(idleTimeoutMs) || idleTimeoutMs <= 0)
    throw new RangeError("实时订阅空闲期限必须是有限正数");
  const url = new URL(
    "/api/gateway/realtime",
    getApiBaseUrl(port) || window.location.origin,
  );
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const releaseToken = onGatewayTokenInvalidated(port, () =>
    invalidateRealtimeConnection(url.href),
  );
  try {
    await runWithRealtimeReconnect(async (markEstablished, sent) => {
      let refreshedCredential = false;
      while (!options.signal?.aborted) {
        const subscription = request();
        if (options.signal?.aborted) return;
        let response: RealtimeSubscription | undefined;
        let consumed = false, localRejection = false;
        const controller = new AbortController();
        const abort = () => controller.abort(options.signal?.reason);
        options.signal?.addEventListener("abort", abort, { once: true });
        let tokenPromise: Promise<string> | undefined;
        let releaseRoute: (() => void) | undefined;
        try {
          const target = requestConnection(new Headers(subscription.headers), options.target);
          releaseRoute = target?.gateway_connection_id
            ? onConnectionInvalidated(port, target, () => controller.abort(new ObservationInvalidatedError()), { read: true })
            : undefined;
          response = await withWorkspaceStartup(port, subscription.path, true,
            subscription.headers, controller.signal, async () => {
              controller.signal.throwIfAborted();
              const headers = new Headers(subscription.headers);
              const outgoing = { ...subscription };
              const deadline = Date.now() + RAW_RESPONSE_HEADER_TIMEOUT_MS;
              const opened = await openRealtimeSubscription(
                url.href, tokenPromise = getGatewayToken(port), outgoing, controller.signal, RAW_RESPONSE_HEADER_TIMEOUT_MS, signal => {
                  controller.signal.throwIfAborted();
                  const wait = admitConnection(port, target, true, signal, headers);
                  if (wait) return wait;
                  if (target) {
                    headers.set("X-Backyard-Gateway-Read-Deadline", String(deadline / 1000));
                    outgoing.headers = Object.fromEntries(headers);
                  }
                  sent();
                },
              );
              if (opened.ok) return opened;
              localRejection = isLocalAuthRejection(opened, new Headers(subscription.headers));
              const body = await readHttpErrorDetail(new Response(opened.errorBody, { status: opened.status, headers: opened.headers }), controller.signal);
              throw new HttpRequestError(
                opened.status,
                "Realtime rejected",
                body.detail,
                subscription.path,
                opened.headers.get("X-Request-ID"),
                opened.headers.get("X-Backyard-Error-Context"),
                { body: body.diagnostic },
              );
            });
          controller.signal.throwIfAborted();
          options.onConnected?.(response.headers);
          markEstablished();
          consumed = true;
          await consumeRealtimeEvents(response, {
            ...options,
            signal: controller.signal,
            idleTimeoutMs,
          });
          controller.signal.throwIfAborted();
          const allowEnd = typeof options.allowEnd === "function"
            ? options.allowEnd()
            : options.allowEnd;
          if (!options.signal?.aborted && !allowEnd)
            throw new RealtimeDisconnectedError("常驻实时订阅意外结束", {
              path: subscription.path,
            });
          return;
        } catch (failure) {
          if (options.signal?.aborted) return;
          controller.signal.throwIfAborted();
          // 成功响应后的普通异常来自领域消费；即使文案像网络错误，也应原样交付。
          const transportFailure = !response?.ok
            || failure instanceof RealtimeTransportError
            || failure instanceof RealtimeDisconnectedError;
          if (!transportFailure) throw failure;
          const error = classifyRealtimeError(
            failure instanceof RealtimeTransportError
              ? new HttpRequestError(
                  failure.status,
                  "Realtime failed",
                  failure.detail ?? failure.message,
                  failure.path ?? subscription.path,
                  failure.requestId,
                  null,
                  { cause: failure },
                )
              : failure,
            subscription.path,
          );
          if (error instanceof RealtimeDisconnectedError) options.onDisconnected?.(error);
          if (
            !refreshedCredential && tokenPromise &&
            error instanceof HttpRequestError &&
            error.status === 401 &&
            (localRejection || (failure instanceof RealtimeTransportError && failure.localAuthRejected))
          ) {
            refreshedCredential = true;
            // 同一旧连接的所有订阅都会收到 401，只能由仍持旧凭据的一项发起刷新。
            invalidateGatewayToken(port, "refresh", tokenPromise);
            continue;
          }
          throw error;
        } finally {
          releaseRoute?.();
          options.signal?.removeEventListener("abort", abort);
          controller.abort();
          if (!consumed && response?.events && !response.events.locked) await response.events.cancel();
        }
      }
    }, options.signal, { retryLimit: options.retryLimit, url: url.href });
  } finally {
    releaseToken();
  }
}

function classifyRealtimeError(error: unknown, path?: string): unknown {
  if (isWorkspaceStartupRejection(error)) return error;
  if (error instanceof RealtimeDisconnectedError) {
    if (error.path !== undefined || path === undefined) return error;
    return new RealtimeDisconnectedError(error.message, {
      cause: error.cause ?? error,
      path,
      subscriptionId: error.subscriptionId,
      stableWindowEligible: error.stableWindowEligible,
    });
  }
  if (
    (error instanceof HttpRequestError && isTemporaryRealtimeStatus(error.status))
    || isTransientNetworkError(error)
  ) {
    return new RealtimeDisconnectedError(error instanceof Error ? error.message : "实时传输失败", {
      cause: error,
      path: error instanceof HttpRequestError ? error.path : path,
    });
  }
  return error;
}

/** 仅用于每次建连都下发完整首帧的事件源。授权撤销时同步摘除旧源，允许同一目标立即重订。 */
export function sharedRealtimeSnapshot<T>(revision?: (value: T) => number) {
  const observe = sharedObservation<{ receive: (value: T) => void; disconnected?: () => void }, { latest?: T }>(
    () => ({}), (state, listener) => { if (state.latest !== undefined) listener.receive(state.latest); },
  );
  return (port: number, target: ConnectionTarget, key: string, signal: AbortSignal, receive: (value: T) => void,
    request: RealtimeSubscriptionRequest, events: (accept: (value: T) => void) => ConsumeRealtimeEventsOptions["events"],
    disconnected?: () => void,
  ) => observe(key, { receive, disconnected }, signal, (lifetime, state, notify) =>
    consumeRealtimeSubscription(port, () => request, {
      signal: lifetime, target,
      onDisconnected: () => { state.latest = undefined; notify(listener => listener.disconnected?.()); },
      events: events(value => {
        if (revision && state.latest !== undefined && revision(value) < revision(state.latest)) return;
        state.latest = value;
        notify(listener => listener.receive(value));
      }),
    }), { port, target });
}
