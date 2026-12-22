import type { Session, ThreadSelectionDTO } from "../../types/backend";
import type { AppState } from "../../types/frontend";
import { sessionScopeKey } from "./sessionScope";

/** 首页只能替换已返回的完整对象；缺席节点只有在完整列表中才表示已移除。 */
export function mergeSessionListPage(
  knownSessions: readonly Session[],
  page: readonly Session[],
  complete: boolean,
): Session[] {
  if (complete) return [...page];
  const returnedIds = new Set(page.map((session) => session.session_id));
  return [...page, ...knownSessions.filter((session) => !returnedIds.has(session.session_id))];
}

/** 异步补读只更新仍在会话镜像中的精确 owner，删除后的迟到结果不得复活会话。 */
export function hasSessionOwner(
  state: AppState,
  sessionId: string,
  workspaceId: string | null,
): boolean {
  if (state.currentSession?.session_id === sessionId
    && (state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId) === workspaceId) {
    return true;
  }
  const sessions = workspaceId
    ? state.sessionsByWorkspace.get(workspaceId)
      ?? (state.activeGatewayWorkspaceId === workspaceId ? state.sessions : [])
    : state.sessions;
  return sessions?.some((session) => session.session_id === sessionId) ?? false;
}

/** 权威列表收敛时，统一清除已消失 owner 的所有会话级缓存。 */
export function applySessionListConvergence(
  state: AppState,
  workspaceId: string,
  remainingSessions: Session[],
): AppState {
  const previousSessions = state.sessionsByWorkspace.get(workspaceId)
    ?? (state.activeGatewayWorkspaceId === workspaceId ? state.sessions : []);
  const remainingIds = new Set(remainingSessions.map((session) => session.session_id));
  const removedCacheKeys = new Set<string>();
  for (const removed of previousSessions) {
    if (remainingIds.has(removed.session_id)) continue;
    removedCacheKeys.add(sessionScopeKey(workspaceId, removed.session_id));
  }
  const next: AppState = {
    ...state,
    sessionsByWorkspace: new Map(state.sessionsByWorkspace),
    ...(removedCacheKeys.size > 0
      ? {
          sessionAttachmentSummaries: new Map(state.sessionAttachmentSummaries),
          eventQueuesByThreadScope: new Map(state.eventQueuesByThreadScope),
          sessionTraceHistoryByThreadScope: new Map(state.sessionTraceHistoryByThreadScope),
          pendingConversations: new Map(state.pendingConversations),
          pendingQueueVersions: new Map(state.pendingQueueVersions),
          activeJobIdsByThreadScope: new Map(state.activeJobIdsByThreadScope),
          sessionGatewayWorkspaceById: new Map(state.sessionGatewayWorkspaceById),
          turnTimelinesByThreadScope: new Map(state.turnTimelinesByThreadScope ?? []),
          messageStreamsByTurnStream: new Map(state.messageStreamsByTurnStream ?? []),
        }
      : {}),
  };
  if (state.activeGatewayWorkspaceId === workspaceId) {
    next.sessions = remainingSessions;
  }
  next.sessionsByWorkspace.set(workspaceId, remainingSessions);
  for (const cacheKey of removedCacheKeys) {
    next.sessionAttachmentSummaries.delete(cacheKey);
    next.eventQueuesByThreadScope.delete(cacheKey);
    next.sessionTraceHistoryByThreadScope.delete(cacheKey);
    next.pendingConversations.delete(cacheKey);
    next.pendingQueueVersions.delete(cacheKey);
    next.activeJobIdsByThreadScope.delete(cacheKey);
    next.sessionGatewayWorkspaceById.delete(cacheKey);
    next.turnTimelinesByThreadScope?.delete(cacheKey);
  }
  if (removedCacheKeys.size > 0) {
    for (const [streamKey, stream] of next.messageStreamsByTurnStream ?? []) {
      if (removedCacheKeys.has(stream.sessionCacheKey)) {
        next.messageStreamsByTurnStream?.delete(streamKey);
      }
    }
  }
  return next;
}

export function compareSessionMetadata(left: Session, right: Session): number {
  const revision = (left.node_revision ?? -1) - (right.node_revision ?? -1);
  if (revision !== 0) return revision;
  if (left.updated_at === right.updated_at) return 0;
  return left.updated_at < right.updated_at ? -1 : 1;
}

export function replaceSessionMetadata(
  state: AppState,
  updatedSession: Session,
  workspaceIdOverride?: string | null,
): AppState {
  const workspaceId = workspaceIdOverride ?? state.activeGatewayWorkspaceId;
  if (!workspaceId) throw new Error("更新会话元数据缺少 Gateway／UUID 归属");
  const visible = (state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId) === workspaceId
    && state.currentSession?.session_id === updatedSession.session_id ? state.currentSession : undefined;
  const cached = state.sessionsByWorkspace.get(workspaceId)?.find(session => session.session_id === updatedSession.session_id);
  if ([visible, cached].some(session => session && compareSessionMetadata(session, updatedSession) > 0)) return state;
  const next: AppState = {
    ...state,
    sessionsByWorkspace: new Map(state.sessionsByWorkspace),
    sessionGatewayWorkspaceById: new Map(state.sessionGatewayWorkspaceById),
  };
  if (workspaceId === state.activeGatewayWorkspaceId) {
    next.sessions = state.sessions.map((session) =>
      session.session_id === updatedSession.session_id ? updatedSession : session,
    );
    if (updatedSession.archived_at) {
      next.sessions = next.sessions.filter(session => session.session_id !== updatedSession.session_id);
    } else if (!next.sessions.some((session) => session.session_id === updatedSession.session_id)) {
      next.sessions = [updatedSession, ...next.sessions];
    }
  }
  if (state.currentSession?.session_id === updatedSession.session_id
    && (state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId) === workspaceId) {
    next.currentSession = updatedSession;
    next.currentSessionWorkspaceId = workspaceId;
  }
  next.sessionGatewayWorkspaceById.set(
    sessionScopeKey(workspaceId, updatedSession.session_id),
    workspaceId,
  );
  const workspaceSessions = next.sessionsByWorkspace.get(workspaceId) ?? [];
  const updatedWorkspaceSessions = workspaceSessions.map((session) =>
    session.session_id === updatedSession.session_id ? updatedSession : session,
  );
  if (
    !updatedWorkspaceSessions.some(
      (session) => session.session_id === updatedSession.session_id,
    )
  ) {
    updatedWorkspaceSessions.unshift(updatedSession);
  }
  next.sessionsByWorkspace.set(workspaceId, updatedSession.archived_at
    ? updatedWorkspaceSessions.filter(session => session.session_id !== updatedSession.session_id)
    : updatedWorkspaceSessions);
  return next;
}


/** 设置版本、Session 归档状态与 Thread 归档状态分别由原 owner 确认。 */
export function mergeThreadSelection(current: ThreadSelectionDTO | null, incoming: ThreadSelectionDTO): ThreadSelectionDTO {
  if (!current || current.thread_id !== incoming.thread_id || current.session_id !== incoming.session_id) return incoming;
  const newerSettings = incoming.revision > current.revision;
  const idleTimingSource = current.idle_timing_source === "agent" ? "agent"
    : incoming.idle_timing_source ?? current.idle_timing_source;
  const newerSession = (incoming.session_node_revision ?? -1) > (current.session_node_revision ?? -1);
  const newerThread = (incoming.thread_catalog_revision ?? -1) > (current.thread_catalog_revision ?? -1);
  const newerOperation = (a: ThreadSelectionDTO["thread_archive_operation"], b: ThreadSelectionDTO["thread_archive_operation"]) =>
    a != null && (b == null || a.sequence > b.sequence
      || (a.sequence === b.sequence && a.receipt_revision > b.receipt_revision));
  const newerSessionOperation = newerOperation(incoming.session_archive_operation, current.session_archive_operation);
  const newerThreadOperation = newerOperation(incoming.thread_archive_operation, current.thread_archive_operation);
  const deleted = incoming.thread_delete_operation;
  const previousDelete = current.thread_delete_operation;
  const newerDelete = deleted?.thread_id === incoming.thread_id && deleted.session_id === incoming.session_id
    && deleted.committed_revision != null && deleted.committed_revision <= (incoming.thread_catalog_revision ?? -1)
    && (!previousDelete || (previousDelete.operation_id === deleted.operation_id
      && previousDelete.committed_revision === deleted.committed_revision
      && previousDelete.receipt_revision < deleted.receipt_revision));
  if (!newerSettings && !newerSession && !newerThread && !newerSessionOperation && !newerThreadOperation
    && !newerDelete && idleTimingSource === current.idle_timing_source) return current;
  return {
    ...(newerSettings ? incoming : current),
    idle_timing_source: idleTimingSource,
    session_node_revision: newerSession ? incoming.session_node_revision : current.session_node_revision,
    session_archived_at: newerSession ? incoming.session_archived_at : current.session_archived_at,
    thread_catalog_revision: newerThread ? incoming.thread_catalog_revision : current.thread_catalog_revision,
    archived_at: newerThread ? incoming.archived_at : current.archived_at,
    display_title: newerThread ? incoming.display_title : current.display_title,
    session_archive_operation: newerSessionOperation ? incoming.session_archive_operation : current.session_archive_operation,
    thread_archive_operation: newerThreadOperation ? incoming.thread_archive_operation : current.thread_archive_operation,
    thread_delete_operation: newerDelete ? deleted : previousDelete,
  };
}
