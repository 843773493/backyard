import { consumeRealtimeSubscription } from "../stream/realtime";
import {  defineRealtimeEvent, RealtimeProtocolError } from "../../../../../shared/realtime.js";
import { validateThreadCompactionStatusDTO, validateWorkspaceResourceChangesDTO } from "../../../../../shared/sseRuntimeValidators.js";
import type { ThreadCompactionStatusDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import type {
  APIResponse,
  ChildThreadList,
  ChildThreadSummary,
  CursorPage,
  Session,
  SessionCompactResult,
  SessionForkOrigin,
  SessionForkRequest,
  SessionForkResult,
  SessionForkSourcePoint,
  SessionInformationSnapshot,
  SessionMainThread,
  ThreadSelectionDTO,
  ThreadSelectionUpdateRequest,
} from "../../types/backend";
import { parseChildThreadStatus } from "../../types/protocol";
import {
  HttpRequestError,
  gatewayWorkspaceRequestHeaders,
  normalizePageResult,
  requestJson,
  unwrapApiData,
  unwrapApiDataOrNull,
  workspaceHeader,
} from "../http";

import type { GatewayWorkspaceRequestTarget } from "../workspaceIdentity";

import type { SessionThreadDirectoryDTO, ThreadArchiveRequest, ThreadArchiveResultDTO, ThreadDeleteRequest, ThreadDeleteResultDTO, SessionCreateRequest, SessionCreatedDTO, TeamBoardDTO, TeamCreateRequest, TeamEventDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";

export type CreatedSession = Session & { initial_thread_selection: ThreadSelectionDTO };
export type SessionCreationOptions = Pick<SessionCreateRequest, "agent_id" | "operation_id">;

export const DEFAULT_SESSION_TITLE = "新会话";

/** 仅权威不存在或删除准入拒绝可收敛已打开会话，其它冲突仍须报告。 */
export function isSessionUnavailableError(error: unknown): boolean {
  if (!(error instanceof HttpRequestError)) return false;
  return error.status === 404 || (error.status === 409
    && error.detail !== null && typeof error.detail === "object"
    && "code" in error.detail && error.detail.code === "session_deletion_pending");
}

function parseChildThreadList(value: unknown): ChildThreadList {
  if (!value || typeof value !== "object") {
    throw new Error("child thread 协议响应必须是对象");
  }
  const record = value as {
    parent_session_id?: unknown;
    items?: unknown;
    total?: unknown;
    teams?: unknown;
  };
  if (
    typeof record.parent_session_id !== "string"
    || !Array.isArray(record.items)
    || typeof record.total !== "number"
    || !Array.isArray(record.teams)
  ) {
    throw new Error("child thread 协议响应缺少 parent_session_id、items、total 或 teams");
  }
  const items = record.items.map((item, index): ChildThreadSummary => {
    if (!item || typeof item !== "object") {
      throw new Error(`child thread 协议项 ${index} 必须是对象`);
    }
    const child = item as Record<string, unknown>;
    return {
      ...child,
      status: parseChildThreadStatus(child.status),
    } as ChildThreadSummary;
  });
  const teams = record.teams.map((value, index) => {
    if (!value || typeof value !== "object") {
      throw new Error(`团队协议项 ${index} 必须是对象`);
    }
    const board = value as Record<string, unknown>;
    if (
      typeof board.team_id !== "string"
      || typeof board.name !== "string"
      || board.session_id !== record.parent_session_id
      || typeof board.coordinator_thread_id !== "string"
      || !Number.isInteger(board.version)
      || !Array.isArray(board.members)
      || !Array.isArray(board.tasks)
    ) {
      throw new Error(`团队协议项 ${index} 缺少权威面板字段或会话不匹配`);
    }
    return board as unknown as ChildThreadList["teams"][number];
  });
  return {
    parent_session_id: record.parent_session_id,
    items,
    total: record.total,
    teams,
  };
}

export async function listSessions(
  port: number,
  workspaceId?: string | null,
): Promise<CursorPage<Session>> {
  const data = await requestJson<APIResponse<CursorPage<Session>>>(
    port,
    "/api/v1/sessions",
    { headers: workspaceHeader(workspaceId) },
  );
  return normalizePageResult<Session>(unwrapApiData(data), "会话列表");
}

export async function getSession(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  options: { signal?: AbortSignal } = {},
): Promise<Session> {
  return unwrapApiData(
    await requestJson<APIResponse<Session>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}`,
      { ...(workspaceId ? { headers: workspaceHeader(workspaceId) } : {}), signal: options.signal },
    ),
  );
}

export async function getSessionMainThread(
  port: number,
  sessionId: string,
  workspaceTarget: GatewayWorkspaceRequestTarget,
): Promise<SessionMainThread> {
  const data = unwrapApiData(
    await requestJson<APIResponse<SessionMainThread>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/main-thread`,
      { headers: gatewayWorkspaceRequestHeaders(workspaceTarget) },
    ),
  );
  if (
    data.session_id !== sessionId
    || !/^thr_[0-9a-f]{12}7[0-9a-f]{3}[89ab][0-9a-f]{15}$/u.test(data.thread_id)
  ) {
    throw new Error("main thread 协议响应与请求会话不匹配或 thread_id 非 canonical");
  }
  return data;
}

export async function getSessionInformation(
  port: number,
  sessionId: string,
  workspaceId: string,
): Promise<SessionInformationSnapshot> {
  return unwrapApiData(
    await requestJson<APIResponse<SessionInformationSnapshot>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/information`,
      { headers: workspaceHeader(workspaceId) },
    ),
  );
}

/**
 * 读取 Session 内的 durable child thread 列表。
 * 404（Session 不存在）与 409（目录树异常）由 requestJson 透明抛出。
 */
export async function listChildThreads(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  teamsOnly = false,
  reportThreadId?: string,
): Promise<ChildThreadList> {
  const params = new URLSearchParams();
  if (teamsOnly) params.set("teams_only", "true");
  if (teamsOnly && reportThreadId) params.set("report_thread_id", reportThreadId);
  const query = params.size ? `?${params}` : "";
  return parseChildThreadList(
    unwrapApiData(
      await requestJson<APIResponse<unknown>>(
        port,
        `/api/v1/sessions/${encodeURIComponent(sessionId)}/child-threads${query}`,
        { headers: workspaceHeader(workspaceId) },
      ),
    ),
  );
}

export async function createSessionTeam(
  port: number, workspaceId: string, sessionId: string, payload: TeamCreateRequest,
): Promise<TeamBoardDTO> {
  return unwrapApiData(await requestJson<APIResponse<TeamBoardDTO>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams`,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) },
  ));
}

export async function changeChildThreadMembership(
  port: number, workspaceId: string, sessionId: string, threadId: string,
  teamId: string, action: "join" | "leave",
): Promise<void> {
  await requestJson<APIResponse<unknown>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(threadId)}/${action}`,
    { method: "POST", headers: workspaceHeader(workspaceId) },
  );
}

export type TeamTaskControlAction = "pause" | "resume" | "interrupt" | "cancel";

export async function controlTeamTask(
  port: number, workspaceId: string, sessionId: string, teamId: string,
  taskId: string, action: TeamTaskControlAction, executionId: string | null,
): Promise<void> {
  await requestJson<APIResponse<unknown>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams/${encodeURIComponent(teamId)}/tasks/${encodeURIComponent(taskId)}/control/${action}`,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify({ expected_execution_id: executionId }) },
  );
}

export async function listTeamMembershipChanges(
  port: number, workspaceId: string, sessionId: string, teamId: string, signal: AbortSignal,
) {
  const events = unwrapApiData(await requestJson<APIResponse<TeamEventDTO[]>>(
    port, `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams/${encodeURIComponent(teamId)}/membership-events`,
    { headers: workspaceHeader(workspaceId), signal },
  ));
  return events.slice().reverse().map(event => {
    const threadId: unknown = event.payload?.thread_id;
    if (event.session_id !== sessionId || event.team_id !== teamId || typeof threadId !== "string"
      || !event.created_at || (event.type !== "member.joined" && event.type !== "member.left")) {
      throw new Error("团队成员变更响应缺少事件身份或归属不匹配");
    }
    return { id: event.event_id, threadId, joined: event.type === "member.joined", at: event.created_at };
  });
}

export async function createSession(
  port: number,
  title: string = DEFAULT_SESSION_TITLE,
  workspaceId?: string | null,
  folderId?: string | null,
  options?: SessionCreationOptions,
): Promise<CreatedSession> {
  const created = unwrapApiData(
    await requestJson<APIResponse<SessionCreatedDTO>>(port, "/api/v1/sessions", {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ title, folder_id: folderId ?? null, ...options }),
    }),
  );
  if (!created.thread_id || !created.initial_thread_selection) throw new Error("会话创建缺少主 Thread 选择回执");
  parseThreadSelection(created.initial_thread_selection, created.session_id, created.thread_id);
  return created as CreatedSession;
}

export async function forkSessionContext(
  port: number,
  sessionId: string,
  payload: SessionForkRequest,
  workspaceId?: string | null,
): Promise<SessionForkResult> {
  return unwrapApiData(
    await requestJson<APIResponse<SessionForkResult>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/fork-context`,
      {
        method: "POST",
        headers: workspaceHeader(workspaceId),
        body: JSON.stringify(payload),
      },
    ),
  );
}

export async function getSessionForkSourcePoint(
  port: number,
  sessionId: string,
  selection: {
    threadId?: string; turnId?: string; itemId?: string;
    sourceViewId?: string; sourceViewRevision?: number;
    mode?: SessionForkRequest["mode"]; anchorMode?: SessionForkRequest["anchor_mode"];
    quick?: true;
  },
  workspaceId: string,
): Promise<SessionForkSourcePoint> {
  const query = new URLSearchParams();
  if (selection.threadId) query.set("thread_id", selection.threadId);
  if (selection.turnId) query.set("turn_id", selection.turnId);
  if (selection.itemId) query.set("item_id", selection.itemId);
  if (selection.sourceViewId) query.set("source_view_id", selection.sourceViewId);
  if (selection.sourceViewRevision !== undefined) query.set("source_view_revision", String(selection.sourceViewRevision));
  if (selection.mode) query.set("mode", selection.mode);
  if (selection.anchorMode) query.set("anchor_mode", selection.anchorMode);
  if (selection.quick) query.set("quick", "true");
  return unwrapApiData(await requestJson<APIResponse<SessionForkSourcePoint>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/fork-source-point?${query}`,
    { headers: workspaceHeader(workspaceId) },
  ));
}

export async function getSessionForkOrigin(workspaceId: string, sessionId: string, threadId: string, signal?: AbortSignal) {
  return unwrapApiDataOrNull(await requestJson<APIResponse<SessionForkOrigin | null>>(
    0, `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/fork-origin`,
    { headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function retrySessionForkTasks(workspaceId: string, sessionId: string, threadId: string) {
  return unwrapApiData(await requestJson<APIResponse<Record<string, string>>>(
    0, `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/fork-task-retry`,
    { method: "POST", headers: workspaceHeader(workspaceId) },
  ));
}

function parseThreadSelection(value: unknown, sessionId: string, threadId: string): ThreadSelectionDTO {
  const selection = value as Partial<ThreadSelectionDTO> | null;
  if (!selection || selection.session_id !== sessionId || selection.thread_id !== threadId
    || typeof selection.agent_id !== "string" || !selection.agent_id
    || typeof selection.model_plan_id !== "string" || !selection.model_plan_id
    || (selection.reasoning_effort != null && typeof selection.reasoning_effort !== "string")
    || typeof selection.revision !== "number" || !Number.isSafeInteger(selection.revision) || selection.revision < 1) {
    throw new RealtimeProtocolError("Thread 选择的版本或归属无效");
  }
  return selection as ThreadSelectionDTO;
}

const threadSelectionPath = (sessionId: string, threadId: string) =>
  `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/selection`;

export async function getThreadSelection(port: number, workspaceId: string, sessionId: string, threadId: string) {
  const data = unwrapApiData(await requestJson<APIResponse<ThreadSelectionDTO>>(port, threadSelectionPath(sessionId, threadId),
    { headers: workspaceHeader(workspaceId) }));
  return parseThreadSelection(data, sessionId, threadId);
}

export async function updateThreadSelection(port: number, workspaceId: string, sessionId: string, threadId: string,
  payload: ThreadSelectionUpdateRequest) {
  const data = unwrapApiData(await requestJson<APIResponse<ThreadSelectionDTO>>(port, threadSelectionPath(sessionId, threadId),
    { method: "PATCH", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) }));
  return parseThreadSelection(data, sessionId, threadId);
}

export async function listThreadDirectory(port: number, workspaceId: string, sessionId: string, options: {
  query?: string; cursor?: string; recent?: readonly string[]; limit?: number;
  scope?: "active" | "archived" | "all"; signal?: AbortSignal;
} = {}): Promise<SessionThreadDirectoryDTO> {
  const params = new URLSearchParams({ limit: String(options.limit ?? 24), scope: options.scope ?? "active" });
  if (options.query) params.set("query", options.query);
  if (options.cursor) params.set("cursor", options.cursor);
  for (const id of options.recent ?? []) params.append("recent", id);
  const page = unwrapApiData(await requestJson<APIResponse<SessionThreadDirectoryDTO>>(port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/thread-directory?${params}`,
    { headers: workspaceHeader(workspaceId), signal: options.signal }));
  if ([...page.items, ...page.recent].some(row => row.session_id !== sessionId)) {
    throw new Error("Thread 目录响应不属于请求会话");
  }
  return page;
}

export async function setThreadArchived(port: number, workspaceId: string, sessionId: string, threadId: string,
  payload: ThreadArchiveRequest) {
  const path = `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/archival`;
  const data = unwrapApiData(await requestJson<APIResponse<ThreadArchiveResultDTO>>(port, path,
    { method: "PUT", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) }));
  if (data.operation?.operation_id !== payload.operation_id) {
    throw new RealtimeProtocolError("Thread 归档回执不属于当前操作");
  }
  return { selection: parseThreadSelection(data.selection, sessionId, threadId), operation: data.operation };
}

function assertThreadDeletion(data: ThreadDeleteResultDTO, sessionId: string, threadId: string, operationId: string) {
  if (data.session_id !== sessionId || data.thread_id !== threadId || data.operation_id !== operationId) {
    throw new RealtimeProtocolError("Thread 删除回执不属于当前操作");
  }
  return data;
}

const threadDeletionPath = (sessionId: string, threadId: string) =>
  `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/deletion`;

export async function deleteThread(port: number, workspaceId: string, sessionId: string, threadId: string,
  payload: ThreadDeleteRequest): Promise<ThreadDeleteResultDTO> {
  const data = unwrapApiData(await requestJson<APIResponse<ThreadDeleteResultDTO>>(port, threadDeletionPath(sessionId, threadId),
    { method: "PUT", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) }));
  return assertThreadDeletion(data, sessionId, threadId, payload.operation_id);
}

export async function readThreadDeletion(port: number, workspaceId: string, sessionId: string, threadId: string,
  operationId: string, signal: AbortSignal): Promise<ThreadDeleteResultDTO | null> {
  const query = new URLSearchParams({ operation_id: operationId });
  const data = unwrapApiDataOrNull(await requestJson<APIResponse<ThreadDeleteResultDTO>>(
    port, `${threadDeletionPath(sessionId, threadId)}?${query}`, { headers: workspaceHeader(workspaceId), signal },
  ));
  return data && assertThreadDeletion(data, sessionId, threadId, operationId);
}

export function observeThreadSelection(port: number, workspaceId: string, sessionId: string, threadId: string,
  signal: AbortSignal, apply: (selection: ThreadSelectionDTO) => void, onDisconnected?: () => void) {
  return consumeRealtimeSubscription(port, () => ({
    path: `/api/v1/sessions/${encodeURIComponent(sessionId)}/child-threads/events?${new URLSearchParams({ thread_id: threadId })}`,
    headers: workspaceHeader(workspaceId),
  }), { signal, onDisconnected, events: { thread_selection: defineRealtimeEvent(
    data => parseThreadSelection(data, sessionId, threadId),
    apply,
  ) } });
}

export async function compactSessionContext(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  threadId?: string,
): Promise<SessionCompactResult> {
  const query = threadId === undefined ? "" : `?${new URLSearchParams({ thread_id: threadId })}`;
  return unwrapApiData(
    await requestJson<APIResponse<SessionCompactResult>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/compact${query}`,
      { method: "POST", headers: workspaceHeader(workspaceId) },
    ),
  );
}

/** 子 Thread 的观察只订阅控制库提交；清单继续沿原查询读取。 */
export async function observeChildThreads(port: number, workspaceId: string | null, sessionId: string,
  signal: AbortSignal, changed: () => void): Promise<void> {
  await consumeRealtimeSubscription(port, () => ({ path: `/api/v1/sessions/${encodeURIComponent(sessionId)}/child-threads/events`,
    headers: workspaceHeader(workspaceId) }), { signal, events: {
      children_changed: defineRealtimeEvent((data, frame) => {
        const value = data;
        if (!validateWorkspaceResourceChangesDTO(value)) throw new RealtimeProtocolError('子 Thread 通知格式无效');
      }, changed),
    } });
}

export async function observeThreadHistory(port: number, workspaceId: string | null, sessionId: string, threadId: string,
  signal: AbortSignal, changed: () => void): Promise<void> {
  await consumeRealtimeSubscription(port, () => ({ path: `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/history/events`,
    headers: workspaceHeader(workspaceId) }), { signal, events: {
      history_changed: defineRealtimeEvent((data, frame) => {
        const value = data;
        if (!validateWorkspaceResourceChangesDTO(value)) throw new RealtimeProtocolError('历史通知格式无效');
      }, changed),
    } });
}

export async function observeThreadCompaction(port: number, workspaceId: string, sessionId: string, threadId: string,
  signal: AbortSignal, onStatus: (value: ThreadCompactionStatusDTO) => void): Promise<void> {
  await consumeRealtimeSubscription(port, () => ({
    path: `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/compaction/events`,
    headers: workspaceHeader(workspaceId),
  }), { signal, events: {
    compaction_status: defineRealtimeEvent(data => {
      if (!validateThreadCompactionStatusDTO(data)) throw new RealtimeProtocolError("上下文压缩状态格式无效");
      const status = data as ThreadCompactionStatusDTO;
      if (status.session_id !== sessionId || status.thread_id !== threadId) throw new RealtimeProtocolError("上下文压缩状态归属不一致");
      return status;
    }, onStatus),
  } });
}
