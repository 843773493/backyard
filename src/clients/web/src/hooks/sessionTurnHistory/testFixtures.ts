import type { Session, SessionTurnBootstrap, TurnDetail } from "../../types/backend";
import type { AppState } from "../../types/frontend";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { sessionScopeKey } from "../../state/session/sessionScope";
import {
  invalidateGatewayToken,


} from "../../api/http";

export const SESSION_ID = "ses_partial_projection";
export const THREAD_ID = "thr_018f0000000070008000000000000001";
export const WORKSPACE_ID = "00000000-0000-4000-8000-000000000001";
export const WORKSPACE_OWNER = { gateway_id: "gateway-history-fixture", workspace_id: WORKSPACE_ID } as const;
export const WORKSPACE_KEY = gatewayWorkspaceKey(WORKSPACE_OWNER);
export const SCOPE_KEY = sessionScopeKey(WORKSPACE_KEY, SESSION_ID);
export const HISTORY_SOURCE_BINDING = {
  source_view_id: "view_history_fixture",
  source_view_revision: 1,
} as const;
export const originalFetch = globalThis.fetch;

const originalWindowDescriptor = Object.getOwnPropertyDescriptor(
  globalThis,
  "window",
);
let installedApiPort: number | null = null;

export function wait(milliseconds: number): Promise<void> {
  return new Promise((resolve) => globalThis.setTimeout(resolve, milliseconds));
}

export function session(): Session {
  return {
    session_id: SESSION_ID,
    workspace_id: WORKSPACE_ID,
    resource_identity: `fixture-${SESSION_ID}`,
    uri: `boxteam://workspace/${WORKSPACE_ID}/resources/session/${SESSION_ID}`,
    scope: "workspace",
    title: "渐进 Turn 历史",
    archived_at: undefined,
    created_at: "2026-07-28T00:00:00Z",
    updated_at: "2026-07-28T00:00:00Z",
  };
}

export function latestTurn(): NonNullable<SessionTurnBootstrap["latest_turn"]> {
  return {
    turn_id: "job_latest",
    job_id: "job_latest",
    session_id: SESSION_ID,
    ordinal: 3,
    root_logical_item_ordinal: 20,
    ...HISTORY_SOURCE_BINDING,
    revision: 1,
    status: "completed",
    created_at: "2026-07-28T00:00:03Z",
    updated_at: "2026-07-28T00:00:03Z",
    completed_at: "2026-07-28T00:00:03Z",
    items_view: "summary",
    source_message_ids: ["msg_latest"],
    source_message_count: 1,
    merged_job_ids: [],
    merged_job_count: 0,
    sources_truncated: false,
    user_messages: [],
    user_message_count: 0,
    user_messages_truncated: false,
    response_preview: "最新回复",
    preview_truncated: false,
    item_count: 1,
  };
}

export function turnDetail(epoch: number): TurnDetail {
  return {
    turn_id: "job_latest",
    job_id: "job_latest",
    session_id: SESSION_ID,
    ordinal: 3,
    root_logical_item_ordinal: 20,
    ...HISTORY_SOURCE_BINDING,
    revision: 1,
    status: "completed",
    created_at: "2026-07-28T00:00:03Z",
    updated_at: "2026-07-28T00:00:03Z",
    completed_at: "2026-07-28T00:00:03Z",
    items_view: "full",
    source_message_ids: ["msg_latest"],
    merged_job_ids: [],
    user_messages: [],
    response_preview: "最新回复",
    preview_truncated: false,
    final_response: `epoch ${epoch} 完整回复`,
    items: [],
  };
}

export function bootstrap(
  projectionState: "partial" | "ready",
  projectionEpoch: number,
): SessionTurnBootstrap {
  return {
    session: session(),
    thread_id: THREAD_ID,
    thread_selection: undefined,
    latest_turn: latestTurn(),
    active_job_id: null,
    active_jobs: [],
    active_job_count: 0,
    active_jobs_truncated: false,
    projection_state: projectionState,
    older_cursor: projectionState === "ready" ? "older-ready" : null,
    event_cursor: `event-${projectionEpoch}`,
    projection_epoch: projectionEpoch,
  };
}

export function emptyPendingResponse(threadId = THREAD_ID): Response {
  return Response.json({
    code: 0, message: "ok", request_id: "req_history_pending",
    data: { session_id: SESSION_ID, thread_id: threadId, active_job_id: null,
      requests: [], snapshot_version: 1 },
  });
}

export function emptyHistoryPageResponse(
  requestId: string,
  projectionEpoch = 1,
): Response {
  return Response.json({
    code: 0,
    message: "ok",
    request_id: requestId,
    data: {
      thread_id: THREAD_ID,
      ...HISTORY_SOURCE_BINDING,
      items: [],
      internal_executions: [],
      projection_epoch: projectionEpoch,
    },
  });
}

export function appState(): AppState {
  const currentSession = session();
  return {
    sessions: [currentSession],
    sessionsByWorkspace: new Map([[WORKSPACE_KEY, [currentSession]]]),
    sessionGatewayWorkspaceById: new Map([[SCOPE_KEY, WORKSPACE_KEY]]),
    currentSession,
    currentSessionWorkspaceId: WORKSPACE_KEY,
    eventQueuesBySession: new Map(),
    pendingConversations: new Map(),
    pendingQueueVersions: new Map(),
    activeJobIdsBySession: new Map(),
    unreadSessionKeys: new Set(),
    sessionAttachmentSummaries: new Map(),
    turnTimelinesBySession: new Map(),
    sessionHistoryReloadNonce: 0,
    status: "",
    sessionExecutionSyncError: null,
  } as AppState;
}

export function installWindow(apiPort: number): void {

  // 进程级 token 缓存跨测试文件存活，同一端口必须显式作废。
  invalidateGatewayToken(apiPort);
  installedApiPort = apiPort;
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: String(apiPort) },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    },
  });
}

export function restoreTurnHistoryTestGlobals(): void {
  if (installedApiPort !== null) {

    invalidateGatewayToken(installedApiPort);
    installedApiPort = null;
  }
  globalThis.fetch = originalFetch;
  if (originalWindowDescriptor) {
    Object.defineProperty(globalThis, "window", originalWindowDescriptor);
  } else {
    Reflect.deleteProperty(globalThis, "window");
  }
}
