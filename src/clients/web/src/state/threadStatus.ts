import { t } from "../../../shared/core/i18n/index.js";
import { conversationFromTurn } from "./conversations/turnProjection";
import type { ObservationFailure } from "../api/stream/realtime";
import type { AppState, ConversationView } from "../types/frontend";
import type { SessionTurnTimeline } from "./session/turnTimeline";
import type { TranscriptNodeKey } from "./timeline/transcriptNodes";

export type ThreadSyncSource = "execution" | "queue" | "events" | "transcript" | "history" | "inputs" | "control";
export type ThreadSyncIssues = Partial<Record<ThreadSyncSource, ObservationFailure>>;

/** 每个编辑器的观察只结清自己的问题。旧观察释放时不能撤下后继观察的提示。 */
export function threadSyncReporter(setState: (change: (state: AppState) => AppState) => void,
  signal: AbortSignal, source: ThreadSyncSource) {
  let current: ObservationFailure | undefined;
  const report = (issue?: ObservationFailure) => {
    if (current === issue || issue && signal.aborted) return;
    const prior = current;
    current = issue;
    setState(state => {
      if (issue && signal.aborted || !issue && state.threadSyncIssues?.[source] !== prior) return state;
      const threadSyncIssues = { ...state.threadSyncIssues };
      if (issue) threadSyncIssues[source] = issue;
      else delete threadSyncIssues[source];
      return { ...state, threadSyncIssues };
    });
  };
  signal.addEventListener("abort", () => report(), { once: true });
  return report;
}

export function syncNotices(issues?: ThreadSyncIssues): ThreadSystemNotice[] {
  if (!issues) return [];
  return (Object.keys(issues) as ThreadSyncSource[]).map(source => {
    const issue = issues[source]!;
    return { id: source + ":" + issue.id, kind: "execution-sync",
      title: t("thread.sync.title", t(`thread.sync.${source}`)),
      message: issue.message, diagnostic: issue.diagnostic, onRetry: issue.retry,
      hint: issue.recovering ? t("thread.sync.recovering") : undefined };
  });
}

export interface ThreadSystemNotice {
  title?: string;
  id: string;
  sharedId?: string;
  kind: "submission" | "execution" | "execution-control" | "navigation" | "feedback" | "compaction" | "activity" | "execution-sync" | "composer-operation";
  message: string;
  diagnostic?: string;
  jobId?: string;
  onDismiss?: () => void;
  onRetry?: () => void;
  hint?: string;
  details?: Record<string, unknown> | null;
  location?: TranscriptNodeKey;
  recovery?: true;
}

const RECOVERY_CODES = ["execution_lost", "execution_cancelled", "tool_dispatch_timeout"];

export function threadExecutionNotice(conversation: ConversationView): ThreadSystemNotice | null {
  const historical = conversation.displayMode === "history";
  const failed = historical ? conversation.turnStatus === "failed" || conversation.turnStatus === "timed_out"
    : conversation.messageStream?.streamStatus === "failed";
  const failure = historical ? conversation.turnFailure : conversation.messageStream?.failure;
  const interrupted = !conversation.pending && (failed || conversation.status === "error") && conversation.events.findLast(event => {
    if (event.type !== "session_interrupted") return false;
    const payload = event.raw?.payload ?? event.payload ?? {};
    return payload.phase === "process_exit" || RECOVERY_CODES.some(code => code === payload.code);
  });
  const recovery = !conversation.pending && (Boolean(interrupted) || failed && RECOVERY_CODES.some(code => code === failure?.code));
  if (!failed && !recovery) return null;
  const payload = interrupted ? interrupted.raw?.payload ?? interrupted.payload : undefined;
  const sharedId = conversation.executionId ? `execution:${conversation.executionId}` : undefined;
  return {
    id: sharedId ?? conversation.turnId ?? conversation.conversationId,
    sharedId,
    kind: "execution", message: failure?.message || (typeof payload?.message === "string" ? payload.message : ""),
    details: failure?.details, jobId: conversation.jobId ?? undefined, recovery: recovery ? true : undefined,
    location: conversation.turnId ? { source_ref: { kind: "turn", id: conversation.turnId }, slot: "header" } : undefined,
  };
}

/** 当前提示随最近一次执行状态更新，排队和接收结果未知各自留在原入口。 */
export function latestThreadExecution(conversations: readonly ConversationView[], timeline?: SessionTurnTimeline | null): ConversationView | undefined {
  const current = conversations.findLast(item => item.displayMode === "history"
    ? !timeline?.hasAfter : Boolean(item.jobId && item.status !== "queued"));
  if (current || timeline?.restoredFromCache || !timeline?.latestTurn || !timeline.threadId) return current;
  return conversationFromTurn(timeline.latestTurn, timeline.threadId);
}

export interface ThreadStatusInput {
  conversations: readonly ConversationView[];
  timeline: SessionTurnTimeline | null;
  activeJobId: string | null;
  active: boolean;
  syncIssues?: ThreadSyncIssues;
}

export interface ThreadStatusAvailability {
  kind: "initializing" | "cached" | "connection" | "archived" | "history-sync";
  message: string;
  action?: { label: string; run: () => void };
}

export function threadHistoryAvailability({ cached, initializing = false, error, retry, retryLabel }: {
  cached: boolean; initializing?: boolean; error?: string | null; retry: () => void; retryLabel?: string;
}): ThreadStatusAvailability | undefined {
  if (!initializing && !cached && !error) return undefined;
  return {
    kind: cached ? "cached" : initializing ? "initializing" : "history-sync",
    message: error ? t(initializing && !cached ? "thread.host.initializeFailed" : "thread.host.syncFailed", error)
      : t(cached ? "thread.status.cached" : "thread.host.restoring"),
    action: error ? { label: retryLabel ?? t("thread.connection.retry"), run: retry } : undefined,
  };
}

/** 只统计后端已接受的队列；提交结果未知不能冒充已排队。 */
export function queuedThreadMessages(conversations: readonly ConversationView[]): ConversationView[] {
  return conversations.filter(item => item.source === "pending" && item.pending && item.status === "queued"
    && (item.jobId || item.queueOperationId) && !item.activeJobOverlay && !item.steeringNotApplied
    && (item.userMessage || item.queueSourcePreview))
    .sort((a, b) => (a.pendingPosition ?? Number.MAX_SAFE_INTEGER) - (b.pendingPosition ?? Number.MAX_SAFE_INTEGER));
}

/** 原始同步错误交给输出；已完成轮次的旧连接状态不产生新错误。 */
export function threadStatusSyncError({ conversations, timeline, activeJobId }: ThreadStatusInput): string | null {
  const historyError = timeline?.error;
  if (historyError) return historyError;
  const current = activeJobId ? conversations.find(item => item.jobId === activeJobId)
    : [...conversations].reverse().find(item => item.jobId && item.status !== "queued");
  const stream = current?.messageStream;
  const terminal = Boolean(stream && stream.streamStatus !== "open" && stream.streamStatus !== "interrupting")
    || current?.status === "done" || current?.status === "error" && !current.pending;
  return !terminal && stream && ["disconnected", "gap", "retry_exhausted"].includes(stream.connectionStatus)
    ? stream.protocolError ?? null : null;
}
