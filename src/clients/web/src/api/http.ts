import { lookupOperation } from "../../../../shared/httpOperations.js";
import { admitConnection, onConnectionInvalidated, requestConnection, type ConnectionTarget } from "./gateway/connectionDirectory";
import type { APIResponse, CursorPage } from "../types/backend";
import { gatewayWorkspaceOwner, workspaceRequestTargetFromKey, type GatewayWorkspaceRequestTarget, type WorkspaceOwner, type WorkspaceRequestSelection } from "./workspaceIdentity";
import { abortReason, awaitWithAbort } from "../utils/abortable";
import { boundedFailureText, failureMessage } from "@backyard/plugin-sdk/failures";

export const DEFAULT_BACKEND_HOST = "127.0.0.1";
export const DEFAULT_BACKEND_PORT = 8014;
export const DEFAULT_API_REQUEST_TIMEOUT_MS = 15_000;

/**
 * 生命周期类接口的显式超时：Gateway 启动/重启本地工作区后端时会等到后端通过
 * 健康检查（app/gateway/runtime/process.py 的 GATEWAY_PROCESS_READY_TIMEOUT_SECONDS
 * 为 120s），远端 Gateway 委托重启的上游超时为 40s。这些接口天然可能阻塞数十秒，
 * 必须显式放宽，不能被默认超时误杀成「请求超时」。
 */
export const LIFECYCLE_REQUEST_TIMEOUT_MS = 150_000;

/**
 * 工作区文件批量写操作（创建/粘贴/复制）的超时：后端在同一请求内同步落盘，
 * 大批量目录复制可能超过默认 15s，但不涉及进程生命周期，取折中上限。
 */
export const BULK_FILE_OPERATION_TIMEOUT_MS = 60_000;

/**
 * requestGatewayResponse（自行消费响应体的 SSE/二进制/multipart 入口）的默认超时。
 *
 * 覆盖范围是「一次 fetch 建立连接、发送请求体、等待响应头」这一整段；实测中
 * 把上限压到 1s 并用 8MB multipart 请求体发给一个只接受连接、既不读也不回应的
 * 服务端时，超时发生在请求体发送阶段（t=1.00s）而不是响应头等待阶段。响应头
 * 一旦到达，consume 立即返回并清理定时器，响应体流动阶段由各入口既有的 SSE
 * 空闲超时（REALTIME_IDLE_TIMEOUT_MS）接管，健康长连不会被本上限截断。
 *
 * 可达性：multipart 上传经本入口发送，前端 FILE_BATCH_LIMIT=100 只限制条目数，
 * 不限制单文件字节数，后端 upload 也没有字节上限，因此「单个大文件 + 慢链路」
 * 理论上能在响应头到达前耗尽本上限。本地回环与发行版默认部署下 90s 余量足够，
 * 故本上限保留不放大；若日后支持远程/SSH 大文件上传，需要重新评估该取值。
 *
 * 为什么必须新增而不能复用现成常量：
 * - DEFAULT_API_REQUEST_TIMEOUT_MS(15s) 的语义是覆盖整次 JSON 交换（含响应体消费），
 *   套到 SSE 上会把健康长连误杀；且 15s 也可能短于 Gateway 合法等待慢上游的时间；
 * - LIFECYCLE_REQUEST_TIMEOUT_MS(150s) 的语义是「本地进程生命周期」（对齐
 *   GATEWAY_PROCESS_READY_TIMEOUT_SECONDS=120s 的进程健康检查），与上游建连无关，
 *   且远长于本场景所需，不构成有效上限。
 *
 * 取值推导：这些入口经 Gateway 代理到工作区后端，Gateway 自身的上游响应头等待上限是
 * app/gateway/proxy_upstream.py 的 UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS=60.0
 * （工作区代理与辅助服务代理共用）。在 60s 之内 Gateway 仍可能合法地在等待慢上游，
 * 前端若先于它超时就会把健康建连误判为失败；因此前端上限必须严格大于 60s。
 * 取 90s：比 Gateway 上限多 30s 余量，保证「Gateway 先于前端收口」，不会出现前端比
 * Gateway 更早放弃的健康建连。
 */
export const RAW_RESPONSE_HEADER_TIMEOUT_MS = 90_000;

type GatewayRequestInit = RequestInit & {
  timeoutMs?: number;
  target?: ConnectionTarget;
  /** refresh 仅用于已收到变更通知、需重新取得权威快照的 GET。 */
  operation?: "refresh";
};
export type RequestJsonInit = GatewayRequestInit & {
  onResponse?: (requestId: string | null) => void;
};

export interface HttpFailureContext {
  source: Record<string, string> & { component: string };
  stage: string;
  target?: Record<string, string>;
  error_type?: string;
}

export function isDefinitiveHttpRejection(error: unknown): error is HttpRequestError {
  return error instanceof HttpRequestError && error.status >= 400 && error.status < 500 && error.status !== 408;
}

function parseHttpFailureContext(raw: string): HttpFailureContext {
  const value: unknown = JSON.parse(raw);
  if (!value || typeof value !== "object") throw new Error("错误来源不是对象");
  const context = value as Partial<HttpFailureContext>;
  if (!context.source || typeof context.source !== "object"
    || typeof context.source.component !== "string"
    || !Object.values(context.source).every(item => typeof item === "string")
    || typeof context.stage !== "string"
    || (context.target !== undefined && (!context.target || typeof context.target !== "object"
      || !Object.values(context.target).every(item => typeof item === "string")))) {
    throw new Error("错误来源字段无效");
  }
  return { source: context.source, stage: context.stage,
    ...(context.target ? { target: context.target } : {}),
    ...(typeof context.error_type === "string" ? { error_type: context.error_type } : {}) };
}

export class HttpRequestError extends Error {
  readonly context: HttpFailureContext | null;
  readonly contextDiagnostic?: string;
  readonly bodyDiagnostic?: string;

  constructor(
    readonly status: number,
    readonly statusText: string,
    readonly detail: unknown,
    readonly path: string,
    readonly requestId: string | null,
    rawContext: string | null = null,
    diagnostic: { body?: string; message?: string; cause?: unknown } = {},
  ) {
    let context: HttpFailureContext | null = null;
    let contextDiagnostic: string | undefined;
    if (rawContext !== null) {
      try {
        context = parseHttpFailureContext(rawContext);
      } catch {
        // 不携带原响应头或 JSON 引擎的解析片段。
        contextDiagnostic = "错误来源元数据无效";
      }
    }
    super(diagnostic.message ?? httpErrorDetailMessage(detail), { cause: diagnostic.cause });
    this.name = "HttpRequestError";
    this.context = context;
    this.contextDiagnostic = contextDiagnostic;
    this.bodyDiagnostic = diagnostic.body;
  }
}

/**
 * 浏览器在 Gateway/前端热切换或本地服务重连的窗口内，会把尚未完成的
 * fetch 统一报告为 TypeError，而不会提供可供业务层判断的 HTTP 状态码。
 * 这类错误只能在有界重试后保留已有状态，不能把一次瞬态断连伪装成历史
 * 内容损坏。
 */
export function isTransientNetworkError(error: unknown): boolean {
  if (error instanceof HttpRequestError) return false;
  if (!error || typeof error !== "object") return false;
  const candidate = error as { name?: unknown; message?: unknown };
  const name = typeof candidate.name === "string" ? candidate.name : "";
  const message = typeof candidate.message === "string" ? candidate.message : "";
  if (name === "TimeoutError" || /请求超时/.test(message)) return false;
  return name === "AbortError"
    || name === "NetworkError"
    || /Failed to fetch|NetworkError|ERR_NETWORK_CHANGED|network changed|connection reset|连接被拒绝/i.test(
      message,
    );
}

function httpErrorDetailMessage(detail: unknown): string {
  if (typeof detail === "string" && detail.trim()) return boundedFailureText(detail);
  if (detail && typeof detail === "object" && "message" in detail) {
    const message = detail.message;
    if (typeof message === "string" && message.trim()) return boundedFailureText(message);
  }
  // FastAPI 的标准校验信封只映射路径、规则与原因，不复制 input/context。
  if (Array.isArray(detail)) {
    const messages: string[] = [];
    let remaining = 8192;
    for (const issue of detail.slice(0, 32)) {
      if (!issue || typeof issue !== "object") continue;
      const { loc, type, msg } = issue as { loc?: unknown; type?: unknown; msg?: unknown };
      if (typeof msg !== "string") continue;
      const path = Array.isArray(loc) ? loc.slice(0, 32).map(part =>
        typeof part === "string" ? boundedFailureText(part, { maxBytes: 128 })
          : typeof part === "number" ? String(part) : "?",
      ).join(".") : "";
      const text = boundedFailureText(`${path}: ${msg}${typeof type === "string" ? ` (${type})` : ""}`, { maxBytes: Math.min(1024, remaining) });
      messages.push(text);
      remaining -= new TextEncoder().encode(text).length + 2;
      if (remaining < 128) break;
    }
    if (messages.length) return boundedFailureText(messages.join("; "));
  }
  return "未提供错误原因";
}

/** 非 JSON 错误响应保留的原始文本片段上限：HTML 错误页可能极长，不能整段带进错误文案。 */
const ERROR_BODY_SNIPPET_LIMIT = 200;

/**
 * 错误响应体的唯一解析实现：优先取后端信封的 detail/message；响应体为空或不是
 * JSON 时，把这件事本身作为可诊断信息返回，而不是吞成无 detail。断流与截断响应
 * 下用户才能看到真实原因。
 */
export async function readHttpErrorDetail(response: Response, signal?: AbortSignal): Promise<{ detail?: unknown; diagnostic?: string }> {
  const reader = response.body?.getReader();
  if (!reader) return { diagnostic: "响应体为空" };
  let raw = "";
  let json = response.headers.get("Content-Type")?.includes("json") ?? false;
  const decoder = new TextDecoder();
  try {
    while (true) {
      const chunk = await awaitWithAbort(reader.read(), signal);
      if (chunk.done) { raw += decoder.decode(); break; }
      if (!json) {
        const prefix = new TextDecoder().decode(chunk.value);
        json = /^[\s]*[\[{]/.test(raw + prefix);
        if (!json) {
          raw += boundedFailureText(prefix);
          // HTML／文本只消费摘要，避免把整份错误页读入内存。
          await reader.cancel();
          break;
        }
      }
      // JSON detail 仍是原业务合同；摘要预算不截断它或改写原响应。
      raw += decoder.decode(chunk.value, { stream: true });
    }
  } catch (error) {
    void reader.cancel().catch(() => undefined);
    return { diagnostic: `响应体不可读取: ${failureMessage(error)}` };
  } finally {
    reader.releaseLock();
  }
  const trimmed = raw.trim();
  if (!trimmed) return { diagnostic: "响应体为空" };
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return { diagnostic: jsonBodyDiagnosticMessage(trimmed) };
  }
  if (parsed && typeof parsed === "object") {
    const envelope = parsed as { detail?: unknown; message?: unknown };
    // 保留业务 detail 原结构；顶层公共 Error 的 code/details 也不能在解析时丢失。
    return { detail: envelope.detail ?? parsed };
  }
  return { diagnostic: jsonBodyDiagnosticMessage(trimmed) };
}

/** 本机认证在转发前拒绝，证明必须绑定本次响应及调用方指定的请求身份。 */
export function isLocalAuthRejection(response: Pick<Response, "status" | "headers">, request: Headers): boolean {
  const id = response.headers.get("X-Request-ID");
  const expected = request.get("X-Request-ID");
  return response.status === 401 && !!id && (expected === null || expected === id)
    && response.headers.get("X-Backyard-Local-Auth-Rejected") === id;
}

interface RequestAbortState {
  signal: AbortSignal | undefined;
  start(): void;
  didTimeout(): boolean;
  cleanup(): void;
}

function createRequestAbortState(
  externalSignal: AbortSignal | null | undefined,
  timeoutMs: number | undefined,
  timeoutErrorMessage: string,
  deferred = false,
): RequestAbortState {
  if (!timeoutMs) {
    return {
      signal: externalSignal ?? undefined,
      start: () => undefined,
      didTimeout: () => false,
      cleanup: () => undefined,
    };
  }

  const controller = new AbortController();
  // 响应头到达后只结束建连期限，原调用方仍能取消后续二进制／SSE 正文读取。
  const signal = externalSignal ? AbortSignal.any([externalSignal, controller.signal]) : controller.signal;
  let timedOut = false;
  let timeoutId: ReturnType<typeof globalThis.setTimeout> | undefined;
  const expire = () => {
    if (signal.aborted) return;
    timedOut = true;
    controller.abort(new DOMException(timeoutErrorMessage, "TimeoutError"));
  };
  const start = () => { timeoutId ??= globalThis.setTimeout(expire, timeoutMs); };
  if (!deferred) start();

  return {
    signal,
    start,
    didTimeout: () => timedOut,
    cleanup: () => {
      globalThis.clearTimeout(timeoutId);
    },
  };
}

export function workspaceHeader(selection?: WorkspaceRequestSelection | WorkspaceOwner | null): Record<string, string> {
  if (!selection) return {};
  if (typeof selection === "string") return gatewayWorkspaceRequestHeaders(workspaceRequestTargetFromKey(selection));
  if ("gateway_id" in selection) return gatewayWorkspaceRequestHeaders(selection);
  const owner = selection;
  return { "X-Backyard-Target-Gateway-Id": owner.gatewayId, "X-Backyard-Workspace-Id": owner.workspaceId };
}

export function gatewayWorkspaceRequestHeaders(target: GatewayWorkspaceRequestTarget): Record<string, string> {
  return { ...workspaceHeader(gatewayWorkspaceOwner(target)),
    ...(target.gateway_connection_id ? { "X-Backyard-Gateway-Connection-Id": target.gateway_connection_id } : {}) };
}

export function getApiBaseUrl(port: number): string {
  // 浏览器中的 API 必须走当前页面同源地址：开发环境由 Vite 代理到 Gateway，
  // 发布版由 Gateway 自己托管 Web。不要在浏览器中拼接 127.0.0.1，避免
  // localhost 页面与 127.0.0.1 API 之间产生跨站本地凭据请求。
  if (typeof window !== "undefined") return "";
  return `http://${DEFAULT_BACKEND_HOST}:${port}`;
}

const identityGeneration = new Map<number, number>();
const gatewayTokenByPort = new Map<number, Promise<string>>();
type GatewayTokenInvalidationReason = "invalidated" | "refresh";
const gatewayTokenInvalidations = new Map<number, Set<(reason: GatewayTokenInvalidationReason) => void>>();

/** 撤销依赖旧凭据的在途展示，凭据刷新仍由唯一 HTTP 入口负责。 */
export function onGatewayTokenInvalidated(port: number, listener: (reason: GatewayTokenInvalidationReason) => void): () => void {
  const listeners = gatewayTokenInvalidations.get(port) ?? new Set<(reason: GatewayTokenInvalidationReason) => void>();
  gatewayTokenInvalidations.set(port, listeners);
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size) gatewayTokenInvalidations.delete(port);
  };
}

/** 允许复用只读展示的范围，由原凭据和连接登记共同约束。 */
export function onWorkspaceAccessInvalidated(port: number, workspace: string | null | undefined, revoke: () => void) {
  const target = workspace ? workspaceRequestTargetFromKey(workspace) : undefined;
  const releaseToken = onGatewayTokenInvalidated(port, reason => { if (reason !== "refresh") revoke(); });
  const releaseRoute = target && onConnectionInvalidated(port, target, revoke);
  return () => { releaseToken(); releaseRoute?.(); };
}

export function invalidateGatewayToken(port: number, reason: GatewayTokenInvalidationReason = "invalidated", expected?: Promise<string>): void {
  if (expected && gatewayTokenByPort.get(port) !== expected) return;
  if (reason === "invalidated") identityGeneration.set(port, (identityGeneration.get(port) ?? 0) + 1);
  gatewayTokenByPort.delete(port);
  for (const listener of [...(gatewayTokenInvalidations.get(port) ?? [])]) listener(reason);
}

let startingLocalGateway: Promise<string> | undefined;

/** 安装版工作台可先显示，首次本机凭据请求沿用进程启动期限。 */
export function connectStartingLocalGateway(): void {
  const pending = getGatewayToken(0, LIFECYCLE_REQUEST_TIMEOUT_MS);
  startingLocalGateway = pending;
  const clear = () => { if (startingLocalGateway === pending) startingLocalGateway = undefined; };
  void pending.then(clear, clear);
}

export function getGatewayToken(port: number, timeoutMs = DEFAULT_API_REQUEST_TIMEOUT_MS): Promise<string> {
  const existing = gatewayTokenByPort.get(port);
  if (existing) return existing;
  const path = "/api/gateway/auth/local-credential";
  // 本地凭据是业务请求的前置屏障，超时后抛错并作废缓存，供下一次请求重新获取。
  const abortState = createRequestAbortState(
    undefined,
    timeoutMs,
    `请求超时: ${path}`,
  );
  const pending = fetch(`${getApiBaseUrl(port)}${path}`, {
    credentials: "include",
    signal: abortState.signal,
  })
    .then(async (response) => {
      if (!response.ok) {
        const body = await readHttpErrorDetail(response, abortState.signal);
        throw new HttpRequestError(response.status, response.statusText,
          body.detail, path, response.headers.get("X-Request-ID"),
          response.headers.get("X-Backyard-Error-Context"), { body: body.diagnostic });
      }
      const payload = await parseJsonResponseOrThrowDiagnostic<APIResponse<{ token: string }>>(
        response, path, abortState.signal,
      );
      const token = payload.data?.token;
      if (!token) throw new Error("Gateway 本地凭据响应缺少 token");
      return token;
    })
    .catch((error) => {
      if (gatewayTokenByPort.get(port) === pending) gatewayTokenByPort.delete(port);
      if (abortState.didTimeout() && !(error instanceof HttpRequestError)) throw new Error(`请求超时: ${path}`);
      throw error;
    })
    .finally(() => abortState.cleanup());
  gatewayTokenByPort.set(port, pending);
  return pending;
}

type WorkspaceStartupWait = (
  target: GatewayWorkspaceRequestTarget | undefined,
  signal: AbortSignal | undefined,
  deadline: number,
  rejected?: { cursor: string; failure: HttpRequestError },
) => Promise<void>;

let workspaceStartupWait: WorkspaceStartupWait | undefined;

export function installWorkspaceStartupWait(wait: WorkspaceStartupWait): () => void {
  workspaceStartupWait = wait;
  return () => { if (workspaceStartupWait === wait) workspaceStartupWait = undefined; };
}

/** 在普通传输期限之外等待。只允许对未转发的只读请求补发一次。 */
export async function withWorkspaceStartup<T>(
  port: number,
  path: string,
  read: boolean,
  headers: HeadersInit | undefined,
  signal: AbortSignal | null | undefined,
  send: () => Promise<T>,
): Promise<T> {
  if (port !== 0 || !workspaceStartupWait ||
    !(path.startsWith("/api/v1/") || path.startsWith("/api/gateway/files/download-binding"))) return send();
  const route = new Headers(headers);
  const gateway_id = route.get("X-Backyard-Target-Gateway-Id");
  const workspace_id = route.get("X-Backyard-Workspace-Id") ?? /^\/api\/v1\/workspaces\/([^/?]+)/.exec(path)?.[1];
  const gateway_connection_id = route.get("X-Backyard-Gateway-Connection-Id") ?? undefined;
  // 只有完整路由或未指定身份的 Gateway 活动工作区能用目录核对。
  if (Boolean(gateway_id) !== Boolean(workspace_id) || (gateway_connection_id && !gateway_id)) return send();
  const target = gateway_id && workspace_id ? { gateway_id, workspace_id, gateway_connection_id } : undefined;
  const deadline = performance.now() + LIFECYCLE_REQUEST_TIMEOUT_MS;
  await workspaceStartupWait(target, signal ?? undefined, deadline);
  signal?.throwIfAborted();
  try {
    return await send();
  } catch (error) {
    if (!target || !read || !isWorkspaceStartupRejection(error)) throw error;
    const detail = error.detail;
    const expected = route.get("X-Request-ID");
    if (!error.requestId || (expected && expected !== error.requestId) || !detail.directory_cursor
      || error.context?.source.component !== "gateway" || error.context.source.gateway_id !== target.gateway_id
      || target.gateway_id !== detail.gateway_id || target.workspace_id !== detail.workspace_id) throw error;
    await workspaceStartupWait(target, signal ?? undefined, deadline, { cursor: detail.directory_cursor, failure: error });
    signal?.throwIfAborted();
    return send();
  }
}

export function isWorkspaceStartupRejection(error: unknown): error is HttpRequestError & {
  detail: { code: "workspace_starting"; gateway_id: string; workspace_id: string; directory_cursor: string };
} {
  if (!(error instanceof HttpRequestError) || error.status !== 503) return false;
  const detail = error.detail;
  return Boolean(detail && typeof detail === "object" && "code" in detail && detail.code === "workspace_starting"
    && "gateway_id" in detail && typeof detail.gateway_id === "string"
    && "workspace_id" in detail && typeof detail.workspace_id === "string"
    && "directory_cursor" in detail && typeof detail.directory_cursor === "string");
}

/**
 * 带凭据请求的唯一实现：收口本地凭据获取与
 * 本机明确未转发后的凭据刷新、统一的 HttpRequestError。凭据与重试逻辑只
 * 存在于这里，任何入口都必须经由它，不得另写一份。
 */
async function runGatewayRequest<T>(
  port: number,
  path: string,
  init: GatewayRequestInit | undefined,
  consume: (response: Response, signal: AbortSignal | undefined) => T | Promise<T>,
  defaultTimeoutMs = RAW_RESPONSE_HEADER_TIMEOUT_MS,
): Promise<T> {
  const { timeoutMs, operation, target, signal, headers, ...fetchInit } = init ?? {};
  const requestHeaders = new Headers(headers);
  const selected = requestConnection(requestHeaders, target);
  const method = fetchInit.method?.toUpperCase() ?? "GET";
  const contract = lookupOperation(method, path);
  if (!contract && selected) throw new Error(`跨端请求缺少操作合同: ${method} ${path}`);
  const read = contract?.[1] === "read" || contract?.[1] === "receipt";
  if (operation === "refresh" && (method !== "GET" || !contract?.[2])) throw new Error("变更通知补读必须使用已登记的快照 GET");
  let deadline = timeoutMs === undefined ? undefined : Date.now() + timeoutMs;
  requestHeaders.delete("X-Backyard-Gateway-Read-Deadline");
  const replayable = !(fetchInit.body instanceof ReadableStream);
  const generation = identityGeneration.get(port);
  const invalidated = new AbortController();
  const lifetime = signal ? AbortSignal.any([signal, invalidated.signal]) : invalidated.signal;
  const timeoutErrorMessage = `请求超时: ${path}`;
  // 初始受管启动有独立窗口。显式总期限从入口计时，普通传输计时也只启动一次。
  const abortState = createRequestAbortState(lifetime, timeoutMs ?? defaultTimeoutMs, timeoutErrorMessage, timeoutMs === undefined);
  const pending = abortState.signal;
  let interrupted = false;
  const releaseRoute = selected?.gateway_connection_id ? onConnectionInvalidated(port, selected,
    () => invalidated.abort(new Error("Gateway 连接已变化")),
    read ? { read, onRecovering: () => { interrupted = true; } } : undefined) : undefined;
  const releaseToken = read && onGatewayTokenInvalidated(port, reason => {
    if (reason !== "refresh") invalidated.abort(new Error("Gateway 身份已变化"));
  });
  let response: Response | undefined;
  let refreshed = false;
  let sends = 0;
  const send = async (): Promise<T> => {
    abortState.start();
    deadline ??= Date.now() + defaultTimeoutMs;
    for (;;) {
      pending?.throwIfAborted();
      response = undefined;
      const admission = admitConnection(port, selected, read, pending);
      if (admission) await admission;
      pending?.throwIfAborted();
      const credential = getGatewayToken(port);
      const token = await awaitWithAbort(credential, pending);
      pending?.throwIfAborted();
      if (identityGeneration.get(port) !== generation) throw new Error("Gateway 身份已变化，未发送请求");
      // 凭据等待期间可能断线，唤醒后重新取得当前凭据并同步复核再发送。
      const wait = admitConnection(port, selected, read, pending, requestHeaders);
      if (wait) { await wait; continue; }
      if (read && selected) requestHeaders.set("X-Backyard-Gateway-Read-Deadline", String(deadline / 1000));
      requestHeaders.set("X-Local-Token", token);
      interrupted = false;
      sends++;
      response = await awaitWithAbort(fetch(`${getApiBaseUrl(port)}${path}`, {
        ...fetchInit, headers: requestHeaders, credentials: "include", signal: pending,
      }), pending);
      if (!refreshed && replayable && isLocalAuthRejection(response, requestHeaders)
        && identityGeneration.get(port) === generation) {
        refreshed = true;
        sends--;
        await response.body?.cancel();
        pending?.throwIfAborted();
        invalidateGatewayToken(port, "refresh", credential);
        continue;
      }
      if (!response.ok) {
        const body = await readHttpErrorDetail(response, pending);
        throw new HttpRequestError(response.status, response.statusText, body.detail, path,
          response.headers.get("X-Request-ID"), response.headers.get("X-Backyard-Error-Context"),
          { body: body.diagnostic });
      }
      return await consume(response, pending);
    }
  };

  try {
    pending?.throwIfAborted();
    if (!read) admitConnection(port, selected, false, pending);
    if (port === 0 && startingLocalGateway) await awaitWithAbort(startingLocalGateway, pending);
    try {
      return await withWorkspaceStartup(port, path, read && replayable, requestHeaders, pending, send);
    } catch (error) {
      // 收到变更后快照已失效，单次 502 可补读一次。共用原期限和次数，不推断整条连接离线。
      const refresh = operation === "refresh" && error instanceof HttpRequestError && error.status === 502;
      if (sends !== 1 || !replayable || pending?.aborted || isWorkspaceStartupRejection(error)
        || !(refresh || interrupted && contract?.[2])) throw error;
      if (error instanceof HttpRequestError
        ? ![502, 503, 504].includes(error.status) || error.context?.source.component === "workspace_backend"
        : !isTransientNetworkError(error)) throw error;
      if (refresh) console.debug("变更通知补读遇到 502，重新读取原快照", error.requestId);
      return await send();
    }
  } catch (error) {
    if (invalidated.signal.aborted) throw abortReason(lifetime);
    if (signal?.aborted) throw abortReason(signal);
    // 已收到的响应不能被正文期限覆盖成无状态的网络错误。
    if (abortState.didTimeout() && response && !(error instanceof HttpRequestError)) {
      throw new HttpRequestError(response.status, response.statusText, undefined, path,
        response.headers.get("X-Request-ID"), response.headers.get("X-Backyard-Error-Context"),
        { message: response.ok ? "响应正文读取超时" : undefined, body: failureMessage(error) });
    }
    if (abortState.didTimeout() && !(error instanceof HttpRequestError)) throw new Error(timeoutErrorMessage);
    throw error;
  } finally {
    releaseRoute?.();
    if (releaseToken) releaseToken();
    abortState.cleanup();
  }
}

/**
 * 带凭据的原始 Response 唯一入口。调用方自行消费响应体，只用于 SSE 实时流、
 * 二进制下载与 multipart 上传这类不能走 JSON 解包的场景；非 2xx 已弹出
 * HttpRequestError。JSON 请求一律改用 requestJson。
 */
export async function requestGatewayResponse(
  port: number,
  path: string,
  init?: GatewayRequestInit,
): Promise<Response> {
  // 默认给「建连 + 发送请求体 + 等待响应头」一个有限上限；调用方显式传 timeoutMs
  // 时仍以其为准。runGatewayRequest 的 consume 在这里是同步的，响应头一到就返回
  // 并清理定时器，因此该上限天然不覆盖后续响应体消费，无需额外分支。
  return await runGatewayRequest(
    port,
    path,
    init,
    (response) => response,
  );
}

/** 有限正文与发送、凭据刷新共用单次请求期限。长连接仍只限制建连。 */
export function requestGatewayContent<T>(port: number, path: string, init: GatewayRequestInit,
  consume: (response: Response) => Promise<T>): Promise<T> {
  return runGatewayRequest(port, path, init,
    (response, signal) => awaitWithAbort(consume(response), signal));
}

export async function requestJson<T>(
  port: number,
  path: string,
  init?: RequestJsonInit,
): Promise<T> {
  const {
    onResponse,
    headers,
    ...fetchInit
  } = init ?? {};
  const requestHeaders = new Headers(headers);
  if (!(fetchInit.body instanceof FormData) && !requestHeaders.has("Content-Type")) {
    requestHeaders.set("Content-Type", "application/json");
  }
  return await runGatewayRequest(
    port,
    path,
    { ...fetchInit, headers: requestHeaders },
    async (response, signal) => {
      onResponse?.(response.headers.get("X-Request-ID"));
      return response.status === 204
        ? undefined as T
        : await parseJsonResponseOrThrowDiagnostic<T>(
          response,
          path,
          signal,
        );
    },
    DEFAULT_API_REQUEST_TIMEOUT_MS,
  );
}

/**
 * JSON 解包的唯一收口：解析失败时把正文形态与路径拼进可诊断中文错误，
 * 绝不把引擎 SyntaxError 原样透给用户。
 */
async function parseJsonResponseOrThrowDiagnostic<T>(
  response: Response,
  path: string,
  signal: AbortSignal | undefined,
): Promise<T> {
  let text: string;
  try {
    text = await awaitWithAbort(response.text(), signal);
    if (signal?.aborted) throw abortReason(signal);
  } catch (error) {
    throw new HttpRequestError(response.status, response.statusText, undefined, path,
      response.headers.get("X-Request-ID"), response.headers.get("X-Backyard-Error-Context"),
      { message: signal?.reason instanceof DOMException && signal.reason.name === "TimeoutError"
        ? "响应正文读取超时" : "响应正文无法读取", body: failureMessage(error) });
  }
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new HttpRequestError(response.status, response.statusText, undefined, path,
      response.headers.get("X-Request-ID"), response.headers.get("X-Backyard-Error-Context"),
      { message: "响应无法按 JSON 解包", body: jsonBodyDiagnosticMessage(text) });
  }
}

export function unwrapApiData<T>(response: APIResponse<T>): T {
  validateApiEnvelope(response);
  if (response.data == null) {
    throw new Error(`后端响应缺少 data 字段: ${response.message || "unknown message"}`);
  }
  return response.data;
}

/** 响应信封的唯一校验实现：request_id 必须是非空字符串。 */
function validateApiEnvelope(response: APIResponse<unknown>): void {
  if (typeof response.request_id !== "string" || !response.request_id) {
    throw new Error("后端响应缺少 request_id");
  }
}

/**
 * 与 unwrapApiData 共用同一信封校验，但允许 data 显式为 null。
 * 适用于「空结果本身是合法业务语义」的读取接口（如浏览器视图状态、会话目标）；
 * data 字段缺失仍属契约被破坏，必须响亮失败。
 */
export function unwrapApiDataOrNull<T>(response: APIResponse<T | null>): T | null {
  validateApiEnvelope(response);
  if (!Object.prototype.hasOwnProperty.call(response, "data")) {
    throw new Error(`后端响应缺少 data 字段: ${response.message || "unknown message"}`);
  }
  return response.data;
}

/**
 * 2xx 成功路径收到非 JSON 响应体时的唯一诊断实现：把「代理返回了 HTML 错误页」
 * 「响应体为空」这类真实原因写进错误文案，而不是把引擎的 SyntaxError 直接暴露给用户。
 * 正文只带前缀片段，绝不把巨型载荷整段带进错误。
 */
function jsonBodyDiagnosticMessage(body: string): string {
  const trimmed = boundedFailureText(body).trim();
  const points = Array.from(trimmed);
  const snippet = points.length > ERROR_BODY_SNIPPET_LIMIT
    ? `${points.slice(0, ERROR_BODY_SNIPPET_LIMIT).join("")}…` : trimmed;
  const shape = !trimmed
    ? "响应体为空"
    : trimmed.startsWith("<")
      ? "响应体看起来是 HTML"
      : "响应体不是 JSON";
  return `${shape}${snippet ? `: ${snippet}` : ""}`;
}

/** 描述非法值的观测形态，供协议校验错误定位用（不打印原始内容，避免巨型载荷）。 */
function describeUnknownValue(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "数组";
  return typeof value;
}

/**
 * 校验并归一后端 CursorPage 载荷。
 *
 * 信封层（request_id、data 非空）由 unwrapApiData 负责；本函数只守载荷形状。
 * 后端 CursorPage.items 必填且保证为数组、has_more 保证为布尔
 * （app/schemas/internal_v2/common.py 的 CursorPage），因此「字段存在但类型错误」
 * 属于契约被破坏，必须响亮失败，不得伪造空页把协议损坏伪装成合法结果。
 * next_cursor 是 Optional[str]，保留其缺失/为 null 的合法语义。
 */
export function normalizePageResult<T>(value: unknown, context: string): CursorPage<T> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`${context}响应必须是对象，实际为 ${describeUnknownValue(value)}`);
  }
  const record = value as { items?: unknown; next_cursor?: unknown; has_more?: unknown };
  if (!Array.isArray(record.items)) {
    throw new Error(
      `${context}响应 items 必须是数组，实际为 ${describeUnknownValue(record.items)}`,
    );
  }
  if (record.has_more !== undefined && typeof record.has_more !== "boolean") {
    throw new Error(
      `${context}响应 has_more 必须是布尔值，实际为 ${describeUnknownValue(record.has_more)}`,
    );
  }
  if (
    record.next_cursor !== undefined
    && record.next_cursor !== null
    && typeof record.next_cursor !== "string"
  ) {
    throw new Error(
      `${context}响应 next_cursor 必须是字符串或 null，实际为 ${describeUnknownValue(record.next_cursor)}`,
    );
  }
  return {
    items: record.items as T[],
    next_cursor: (record.next_cursor as string | null | undefined) ?? null,
    has_more: record.has_more as boolean | undefined,
  };
}
