import { getSession } from "../../api";
import { listThreadPendingRequests } from "../../pendingRequestsApi";
import {
  preservePendingTerminalConversation,
  writePendingSnapshot,
} from "../../state/conversations";
import {
  terminalStatusTextForEvent,
} from "../../state/traceEvents";
import { cloneMaps } from "../../state/appStateMaps";
import { hasSessionOwner, replaceSessionMetadata } from "../../state/session/sessions";
import type {
  Job,
  JobStatus,
  PendingRequestList,
  TraceEvent,
} from "../../types/backend";
import type { AppState } from "../../types/frontend";
import type { SetAppState } from "../contentViewLoaderTypes";
import { TERMINAL_JOB_STATUSES } from "./sessionEventStreamPolicy";

const terminalRefreshesByInstance = new WeakMap<SetAppState, Map<string, Promise<void>>>();

function terminalStatusTextForJob(job: Job | undefined): string {
  if (!job) {
    throw new Error("缺少终态 Job，无法更新会话状态");
  }
  if (!TERMINAL_JOB_STATUSES.has(job.status)) {
    throw new Error(`Job 尚未终止: job_id=${job.job_id} status=${job.status}`);
  }
  if (job.status === "timed_out") {
    return job.error_message
      ? `任务超时: ${job.error_message}`
      : "任务超时";
  }
  if (job.status === "failed") {
    return job.error_message
      ? `任务失败: ${job.error_message}`
      : `任务已终止: ${job.status}`;
  }
  if (job.status === "cancelled") {
    return "任务已取消";
  }
  return "任务已完成";
}

function terminalTurnStatusForJob(
  job: Job,
): Extract<JobStatus, "completed" | "failed" | "cancelled" | "timed_out"> {
  if (job.status === "completed" || job.status === "succeeded") return "completed";
  if (job.status === "cancelled") return "cancelled";
  if (job.status === "timed_out") return "timed_out";
  if (job.status === "failed") return "failed";
  throw new Error(`Job 尚未终止: job_id=${job.job_id} status=${job.status}`);
}

function isJobTimeoutEvent(event: TraceEvent): boolean {
  if (event.type !== "job_failed") return false;
  if (event.payload?.code === "job_timeout") return true;
  return typeof event.payload?.error === "string"
    && event.payload.error.includes("超过总超时上限");
}

function terminalEventForJob(job: Job): TraceEvent {
  const turnStatus = terminalTurnStatusForJob(job);
  const eventType = turnStatus === "completed"
    ? "job_completed"
    : turnStatus === "cancelled"
      ? "job_cancelled"
      : "job_failed";
  const error = job.error_message
    ?? (turnStatus === "timed_out" ? "任务执行超过总超时上限" : "任务失败");
  return {
    event_id: `reconciled:${job.job_id}:${eventType}`,
    session_id: job.session_id,
    thread_id: job.thread_id,
    job_id: job.job_id,
    type: eventType,
    phase: "job",
    title: turnStatus === "timed_out" ? "任务超时" : "任务已结束",
    content: error,
    status: turnStatus === "completed" ? "completed" : "failed",
    timestamp: job.ended_at ?? job.updated_at,
    skill_names: [],
    payload: {
      ...(turnStatus === "timed_out" ? { code: "job_timeout" } : {}),
      ...(turnStatus === "cancelled" ? {} : { error }),
    },
  };
}

function turnStatusForEvent(
  event: TraceEvent,
): Extract<JobStatus, "completed" | "failed" | "cancelled" | "timed_out"> {
  if (event.type === "job_completed") return "completed";
  if (event.type === "job_cancelled" || event.type === "session_interrupted") {
    return "cancelled";
  }
  if (event.type === "job_failed") {
    return isJobTimeoutEvent(event) ? "timed_out" : "failed";
  }
  throw new Error(`不是 Job 终态事件: ${event.type}`);
}

function preserveTerminalJobView(
  state: AppState,
  sessionId: string,
  sessionCacheKey: string,
  terminalEvent: TraceEvent,
  turnStatus: Extract<JobStatus, "completed" | "failed" | "cancelled" | "timed_out">,
): AppState {
  const next = cloneMaps(state);
  preservePendingTerminalConversation(
    next.pendingConversations,
    sessionId,
    terminalEvent,
    turnStatus,
    sessionCacheKey,
  );
  // Job API 已确认终态后，实时镜像不再代表可运行任务，但要保留它作为
  // 当前视图的已完成回合；下一次 bootstrap 会用 canonical 历史替换它。
  if (next.activeJobIdsByThreadScope.get(sessionCacheKey) === terminalEvent.job_id) {
    next.activeJobIdsByThreadScope.delete(sessionCacheKey);
  }
  if (latestSessionMatches(next, sessionId)) {
    next.status = turnStatus === "completed"
      ? "任务已完成"
      : turnStatus === "cancelled"
        ? "任务已取消"
        : turnStatus === "timed_out"
          ? terminalEvent.content
            ? `任务超时: ${terminalEvent.content}`
            : "任务超时"
        : terminalEvent.content
          ? `任务失败: ${terminalEvent.content}`
          : "任务失败";
  }
  return next;
}

function latestSessionMatches(state: AppState, sessionId: string): boolean {
  return state.currentSession?.session_id === sessionId;
}

async function refreshTerminalSessionInternal(
  apiPort: number,
  sessionId: string,
  workspaceId: string | null,
  sessionCacheKey: string,
  terminalTraceEvent: TraceEvent | null,
  setState: SetAppState,
  knownPendingSnapshot?: PendingRequestList,
  knownTerminalJob?: Job,
  threadId?: string,
) {
  const terminalJobId = terminalTraceEvent?.job_id ?? knownTerminalJob?.job_id;
  const effectiveTerminalEvent = terminalTraceEvent
    ?? (knownTerminalJob ? terminalEventForJob(knownTerminalJob) : null);
  const terminalTurnStatus = effectiveTerminalEvent
    ? turnStatusForEvent(effectiveTerminalEvent)
    : null;

  // 终态先把 live 镜像标记为完成，避免继续显示“正在生成”。
  // 当前视图保留这个回合，下一次 bootstrap 再用 canonical 历史替换它。
  setState((latest) => {
    if (!hasSessionOwner(latest, sessionId, workspaceId)) return latest;
    if (workspaceId && latest.currentSessionWorkspaceId !== workspaceId) {
      return latest;
    }
    if (!effectiveTerminalEvent || !terminalTurnStatus) return latest;
    return preserveTerminalJobView(
      latest,
      sessionId,
      sessionCacheKey,
      effectiveTerminalEvent,
      terminalTurnStatus,
    );
  });

  const [updatedSession, fetchedPendingSnapshot] = await Promise.all([
    getSession(apiPort, sessionId, workspaceId),
    knownPendingSnapshot
      ? Promise.resolve(knownPendingSnapshot)
      : listThreadPendingRequests(apiPort, sessionId, workspaceId, undefined, threadId),
  ]);
  const pendingSnapshot = fetchedPendingSnapshot.active_job_id === terminalJobId
    ? { ...fetchedPendingSnapshot, active_job_id: null }
    : fetchedPendingSnapshot;
  setState((latest) => {
    if (!hasSessionOwner(latest, sessionId, workspaceId)) return latest;
    if (workspaceId && latest.currentSessionWorkspaceId !== workspaceId) {
      return latest;
    }
    let latestNext = cloneMaps(replaceSessionMetadata(latest, updatedSession, workspaceId));
    latestNext.currentSessionWorkspaceId =
      workspaceId ?? latestNext.currentSessionWorkspaceId;
    if (effectiveTerminalEvent && terminalTurnStatus) {
      latestNext = preserveTerminalJobView(
        latestNext,
        sessionId,
        sessionCacheKey,
        effectiveTerminalEvent,
        terminalTurnStatus,
      );
    }
    writePendingSnapshot(
      latestNext.pendingConversations,
      latestNext.activeJobIdsByThreadScope,
      pendingSnapshot,
      sessionCacheKey,
      latestNext.pendingQueueVersions,
    );
    if (latest.currentSession?.session_id !== sessionId) {
      return latestNext;
    }
    latestNext.status = terminalTraceEvent
      ? isJobTimeoutEvent(terminalTraceEvent)
        ? "任务超时"
        : terminalStatusTextForEvent(terminalTraceEvent.type)
      : terminalStatusTextForJob(knownTerminalJob);
    return latestNext;
  });
}

export function refreshTerminalSession(
  apiPort: number,
  sessionId: string,
  workspaceId: string | null,
  sessionCacheKey: string,
  terminalTraceEvent: TraceEvent | null,
  setState: SetAppState,
  knownPendingSnapshot?: PendingRequestList,
  knownTerminalJob?: Job,
  threadId?: string,
): Promise<void> {
  // 同实例消息流与 Trace 可以合并收尾；不同 Editor 各自更新展示镜像。
  const jobId = terminalTraceEvent?.job_id ?? knownTerminalJob?.job_id;
  const refresh = () => refreshTerminalSessionInternal(
    apiPort, sessionId, workspaceId, sessionCacheKey, terminalTraceEvent,
    setState, knownPendingSnapshot, knownTerminalJob, threadId,
  );
  if (!jobId) return refresh();
  let requests = terminalRefreshesByInstance.get(setState);
  if (!requests) {
    requests = new Map();
    terminalRefreshesByInstance.set(setState, requests);
  }
  const key = JSON.stringify([apiPort, workspaceId, sessionId, threadId, jobId]);
  const existing = requests.get(key);
  if (existing) return existing;
  const pending = requests;
  const request = refresh().finally(() => {
    if (pending.get(key) === request) pending.delete(key);
  });
  pending.set(key, request);
  return request;
}
