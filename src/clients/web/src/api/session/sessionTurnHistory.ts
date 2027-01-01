import type {
  APIResponse,
  SessionTurnBootstrap,
  StaleTurnCursorError,
  StaleTurnReferenceError,
  TurnHistoryLoadRequest,
  TurnHistoryPage,
} from "../../types/backend";
import type { ContextNoticeAnchorDTO, TurnMessageSearchRequest, TurnMessageSearchResultsDTO, TurnMessageReferenceDTO, TurnMessageLocationDTO, TurnToolResultDTO, TurnMessageMatchDTO, ThreadItemLocationDTO } from "@backyard/protocol/json/workspace/v2/public";
import { catalogResourceUri, workspaceOwnerFromKey } from "../workspaceIdentity";
import type { HistoryEvidencePage, HistoryEvidenceRequest, ThreadItemInspectionDTO, ThreadItemInspectionRequest } from "@backyard/protocol/json/workspace/v2/public";
import {
  HttpRequestError,
  requestJson,
  unwrapApiData,
  workspaceHeader,
} from "../http";

const SESSION_TURN_HISTORY_TIMEOUT_MS = 10_000;

/** 同一次读取的等待、视图重绑和后续页共用原请求期限。 */
export function historyReadSignal(signal: AbortSignal) {
  return AbortSignal.any([signal, AbortSignal.timeout(SESSION_TURN_HISTORY_TIMEOUT_MS)]);
}
type FrozenHistoryRead<T> = { controller: AbortController; promise: Promise<T>; readers: number };
const frozenHistoryReads = new Map<string, FrozenHistoryRead<TurnHistoryPage>>();
const programReads = new Map<string, FrozenHistoryRead<HistoryEvidencePage>>();

export type TurnItemNavigation = ThreadItemLocationDTO;
export type TurnNavigationTarget = TurnMessageMatchDTO | TurnToolResultDTO | TurnItemNavigation;
export type LoadDirectionalTurnPage = (beforeApply?: () => void) => Promise<void>;
export type LoadAroundTurn = (turnId: string, signal?: AbortSignal, message?: TurnMessageReferenceDTO, toolResultId?: string, item?: Pick<TurnItemNavigation, "item_id"> & {heading?: boolean}, executionId?: string, context?: ContextNoticeAnchorDTO) => Promise<TurnMessageLocationDTO | TurnToolResultDTO | ThreadItemLocationDTO | void>;

export async function inspectThreadItem(
  apiPort: number, workspaceId: string, sessionId: string, threadId: string,
  request: ThreadItemInspectionRequest, signal?: AbortSignal,
): Promise<ThreadItemInspectionDTO> {
  return unwrapApiData(await requestJson<APIResponse<ThreadItemInspectionDTO>>(
    apiPort, `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/items/inspect`,
    { method: "POST", body: JSON.stringify(request), headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function searchThreadHistoryMessages(
  apiPort: number, sessionId: string, threadId: string,
  request: TurnMessageSearchRequest, workspaceId: string, signal?: AbortSignal,
): Promise<TurnMessageSearchResultsDTO> {
  try {
    return unwrapApiData(await requestJson<APIResponse<TurnMessageSearchResultsDTO>>(
      apiPort, `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/history/search`,
      { method: "POST", body: JSON.stringify(request), headers: workspaceHeader(workspaceId),
        signal, timeoutMs: SESSION_TURN_HISTORY_TIMEOUT_MS },
    ));
  } catch (error) { mapTurnCursorError(error); }
}

export type TurnHistoryInclude =
  | "activity_outline"
  | "user"
  | "text"
  | "reasoning_summary"
  | "reasoning_detail"
  | "encrypted_reasoning_meta"
  | "assistant_text"
  | "assistant"
  | "tool_summary"
  | "tool_call"
  | "tool_result"
  | "thinking"
  | "internal"
  | "metadata"
  | "final_response";

/** 过程详情复用同一 history 请求和 canonical reducer；分页不改变主窗口。 */
export interface ProcessDetailSelection {
  executionId?: string;
  itemIds?: string[];
  beforeCursor?: string;
  afterCursor?: string;
  anchorItemId?: string;
  sourceViewId: string;
  sourceViewRevision: number;
  /** 提交事件已给出精确 Item，其最新归属由同一历史 owner 校验。 */
  committedItem?: boolean;
}

export type LoadTurnDetails = (
  turnIds: string[],
  requestIdentity?: string | null,
  refreshAfterInFlight?: boolean,
  include?: TurnHistoryInclude[],
  toolCallIds?: string[],
  selection?: ProcessDetailSelection,
  beforeApply?: () => void,
) => Promise<void>;

export type TurnHistoryLoadRequestPayload = Omit<TurnHistoryLoadRequest, "include"> & {
  include?: TurnHistoryInclude[] | ["input_preview"];
};

export class StaleTurnCursorHttpError extends Error {
  constructor(readonly detail: StaleTurnCursorError, readonly requestId?: string | null) {
    super(detail.message + (requestId ? `；request_id=${requestId}` : ""));
    this.name = "StaleTurnCursorHttpError";
  }
}

export class StaleTurnReferenceHttpError extends Error {
  constructor(readonly detail: StaleTurnReferenceError, readonly requestId?: string | null) {
    super(detail.message + (requestId ? `；request_id=${requestId}` : ""));
    this.name = "StaleTurnReferenceHttpError";
  }
}

function isStaleTurnCursorError(value: unknown): value is StaleTurnCursorError {
  if (!value || typeof value !== "object") return false;
  const detail = value as Partial<StaleTurnCursorError>;
  return detail.code === "stale_turn_cursor"
    && typeof detail.session_id === "string"
    && typeof detail.cursor_epoch === "number"
    && typeof detail.current_epoch === "number"
    && typeof detail.message === "string";
}

function isStaleTurnReferenceError(value: unknown): value is StaleTurnReferenceError {
  if (!value || typeof value !== "object") return false;
  const detail = value as Partial<StaleTurnReferenceError>;
  return detail.code === "stale_turn_reference"
    && typeof detail.session_id === "string"
    && Array.isArray(detail.turn_ids)
    && detail.turn_ids.every((turnId) => typeof turnId === "string")
    && typeof detail.message === "string";
}

function mapTurnCursorError(error: unknown): never {
  if (
    error instanceof HttpRequestError
    && error.status === 409
    && isStaleTurnCursorError(error.detail)
  ) {
    throw new StaleTurnCursorHttpError(error.detail, error.requestId);
  }
  if (
    error instanceof HttpRequestError
    && error.status === 409
    && isStaleTurnReferenceError(error.detail)
  ) {
    throw new StaleTurnReferenceHttpError(error.detail, error.requestId);
  }
  throw error;
}

export async function getSessionTurnBootstrap(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  signal?: AbortSignal,
  threadId?: string,
): Promise<SessionTurnBootstrap> {
  const path = `/api/v1/sessions/${encodeURIComponent(sessionId)}/bootstrap${threadId === undefined ? "" : `?thread_id=${encodeURIComponent(threadId)}`}`;
  try {
    return unwrapApiData(await requestJson<APIResponse<SessionTurnBootstrap>>(port, path, {
      headers: workspaceHeader(workspaceId),
      timeoutMs: SESSION_TURN_HISTORY_TIMEOUT_MS,
      signal,
    }));
  } catch (error) {
    mapTurnCursorError(error);
  }
}

// 分屏共享本次在途写入，各视图仍按自己的生命周期读取恢复状态。
const recoveryRequests = new Map<string, Promise<boolean>>();
export function retryThreadRecovery(
  port: number, sessionId: string, threadId: string, workspaceId?: string | null,
): Promise<boolean> {
  const key = JSON.stringify([port, workspaceId, sessionId, threadId]);
  const existing = recoveryRequests.get(key);
  if (existing) return existing;
  const request = requestJson<APIResponse<{ retried: boolean }>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/recovery/retry`,
    { method: "POST", headers: workspaceHeader(workspaceId) },
  ).then(response => {
    const result = unwrapApiData(response);
    if (typeof result.retried !== "boolean") throw new Error("后台恢复回执缺少 retried");
    return result.retried;
  }).finally(() => recoveryRequests.delete(key));
  recoveryRequests.set(key, request);
  return request;
}

export async function loadSessionHistory(
  port: number,
  sessionId: string,
  request: TurnHistoryLoadRequestPayload,
  workspaceId?: string | null,
  signal?: AbortSignal,
  threadId?: string,
): Promise<TurnHistoryPage> {
  const owner = `/api/v1/sessions/${encodeURIComponent(sessionId)}`;
  const path = threadId === undefined
    ? `${owner}/history`
    : `${owner}/threads/${encodeURIComponent(threadId)}/history`;
  const body = JSON.stringify(request);
  const read = async (requestSignal?: AbortSignal) => unwrapApiData(await requestJson<APIResponse<TurnHistoryPage>>(port, path, {
    method: "POST", headers: workspaceHeader(workspaceId), body,
    timeoutMs: SESSION_TURN_HISTORY_TIMEOUT_MS, signal: requestSignal,
  }));
  try {
    if (!signal || !workspaceId || (request.committed_item_revision == null
      && (request.source_view_revision == null || !request.source_view_id))) {
      return await read(signal);
    }
    signal.throwIfAborted();
    // 同一历史页或已提交 Item 可以由多个可见编辑器共同读取，每个调用方独立撤销。
    const key = JSON.stringify([port, workspaceId, path, body]);
    return await shareHistoryRead(frozenHistoryReads, key, read, signal);
  } catch (error) {
    mapTurnCursorError(error);
  }
}


async function shareHistoryRead<T>(reads: Map<string, FrozenHistoryRead<T>>, key: string,
  read: (signal: AbortSignal) => Promise<T>, signal: AbortSignal): Promise<T> {
  let active = reads.get(key);
  if (!active) {
    const controller = new AbortController();
    const pending = { controller, promise: read(controller.signal), readers: 0 };
    active = pending;
    reads.set(key, pending);
  }
  const shared = active;
  shared.readers++;
  try {
    return await new Promise<T>((resolve, reject) => {
      const abort = () => reject(signal.reason);
      signal.addEventListener("abort", abort, { once: true });
      void shared.promise.then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
    });
  } finally {
    if (--shared.readers === 0) {
      reads.delete(key);
      shared.controller.abort();
    }
  }
}

export interface ProgramHistoryOwner {
  apiPort: number; workspaceId: string; sessionId: string; threadId: string; itemId: string; view?: string;
}

export async function readProgramCalls(owner: ProgramHistoryOwner, signal: AbortSignal,
  sequence?: number, version?: HistoryEvidenceRequest["expected_version"]): Promise<HistoryEvidencePage> {
  const { apiPort, workspaceId, sessionId, threadId, itemId } = owner;
  const session = catalogResourceUri(workspaceOwnerFromKey(workspaceId), "session", sessionId);
  const path = `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/history/evidence`;
  const item = encodeURIComponent(itemId).replace(/[!'()*]/g, character =>
    "%" + character.charCodeAt(0).toString(16).toUpperCase());
  const request: HistoryEvidenceRequest = {
    mode: "program_calls", item_uri: `${session}/threads/${threadId}/items/${item}`, sequence,
    expected_version: version, limit: 64,
  };
  const rows: HistoryEvidencePage["program_calls"] = [];
  for (;;) {
    signal.throwIfAborted();
    const body = JSON.stringify(request);
    const page = await shareHistoryRead(programReads, JSON.stringify([apiPort, workspaceId, path, owner.view, body]), async active =>
      unwrapApiData(await requestJson<APIResponse<HistoryEvidencePage>>(apiPort, path, {
        method: "POST", body, headers: workspaceHeader(workspaceId), signal: active,
        timeoutMs: SESSION_TURN_HISTORY_TIMEOUT_MS,
      })), signal);
    if (page.detail_state !== "available") return page;
    rows.push(...page.program_calls);
    if (!page.next_cursor) return { ...page, program_calls: rows };
    if (page.next_cursor === request.cursor || !page.program_calls.length || rows.length >= 100) {
      throw new Error("编排明细续页未推进或超过子操作上限");
    }
    request.expected_version = page.version;
    request.cursor = page.next_cursor;
  }
}
