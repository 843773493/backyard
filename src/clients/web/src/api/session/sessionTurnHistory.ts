import type {
  APIResponse,
  SessionTurnBootstrap,
  StaleTurnCursorError,
  StaleTurnReferenceError,
  TurnHistoryLoadRequest,
  TurnHistoryPage,
} from "../../types/backend";
import type { ContextNoticeAnchorDTO, TurnMessageSearchRequest, TurnMessageSearchResultsDTO, TurnMessageReferenceDTO, TurnMessageLocationDTO, TurnToolResultDTO, TurnMessageMatchDTO, ThreadItemLocationDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import {
  HttpRequestError,
  requestJson,
  unwrapApiData,
  workspaceHeader,
} from "../http";

const SESSION_TURN_HISTORY_TIMEOUT_MS = 10_000;

export type TurnItemNavigation = ThreadItemLocationDTO;
export type TurnNavigationTarget = TurnMessageMatchDTO | TurnToolResultDTO | TurnItemNavigation;
export type LoadDirectionalTurnPage = (beforeApply?: () => void) => Promise<void>;
export type LoadAroundTurn = (turnId: string, signal?: AbortSignal, message?: TurnMessageReferenceDTO, toolResultId?: string, item?: Pick<TurnItemNavigation, "item_id"> & {heading?: boolean}, executionId?: string, context?: ContextNoticeAnchorDTO) => Promise<TurnMessageLocationDTO | TurnToolResultDTO | ThreadItemLocationDTO | void>;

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
  sourceViewId: string;
  sourceViewRevision: number;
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
  include?: TurnHistoryInclude[];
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
  try {
    return unwrapApiData(await requestJson<APIResponse<TurnHistoryPage>>(port, path, {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      body: JSON.stringify(request),
      timeoutMs: SESSION_TURN_HISTORY_TIMEOUT_MS,
      signal,
    }));
  } catch (error) {
    mapTurnCursorError(error);
  }
}
