import type { ConversationView } from "../../types/frontend";
import type { ComposerInputAccepted } from "../../types/backend";
import type { FrozenMessageSubmission } from "./storage";

export type ObservedSubmission = Pick<ComposerInputAccepted, "message_id" | "disposition">;

/** 只按后端公布的操作身份交接，正文相同的两次发送仍是不同操作。 */
export function observedSubmissions(conversations: readonly ConversationView[] | undefined,
  sessionId: string | null, threadId: string | undefined): ReadonlyMap<string, ObservedSubmission> {
  const received = new Map<string, ObservedSubmission>();
  for (const item of conversations ?? []) {
    if (item.sessionId !== sessionId || item.threadId !== threadId) continue;
    if (item.queueOperationId && item.userMessage && item.userMessage.message_id !== item.pendingSubmissionId) {
      received.set(item.queueOperationId, {
        message_id: item.userMessage.message_id,
        disposition: item.steeringNotApplied ? "not_applied" : item.pendingSteering ? "pending_steering"
          : item.pending && item.status === "queued" && !item.activeJobOverlay ? "queued" : "opened",
      });
    }
    for (const input of item.supplementalInputs ?? []) {
      if (input.steer?.status === "applied") received.set(input.steer.operation_id, {
        message_id: input.message_id, disposition: "applied",
      });
    }
  }
  return received;
}

/** 本地只展示尚未确认的输入；一旦受理由权威队列和历史接管。 */
export function submissionConversation(record: FrozenMessageSubmission): ConversationView | null {
  const { request, owner, createdAt } = record;
  const operationId = request.operation_id;
  return {
    conversationId: operationId, displayMode: "live", sessionId: owner.sessionId, threadId: owner.threadId,
    userMessage: {
      message_id: operationId, session_id: owner.sessionId, thread_id: owner.threadId,
      role: "user", content: request.message.content, attachments: request.message.attachments ?? [],
      metadata: { ...request.message.metadata, source: "submission", pending_submission_id: operationId,
        ...(request.message.skill_selection ? { skill_selection: request.message.skill_selection } : {}),
        ...(record.error ? { submission_error: record.error } : {}) },
      created_at: createdAt, updated_at: createdAt,
    },
    assistantMessages: [], events: [], jobId: null,
    status: record.state === "rejected" ? "error" : "queued",
    pending: record.state !== "rejected", pendingSteering: request.run.delivery === "start_or_steer_turn", pendingSubmissionId: operationId, source: "pending",
  };
}

export function mergeSubmissionConversation(existing: ConversationView[], conversation: ConversationView | null) {
  if (!conversation || existing.some(item => item.queueOperationId === conversation.pendingSubmissionId)) return existing;
  return [...existing.filter(item => item.pendingSubmissionId !== conversation.pendingSubmissionId), conversation];
}

/** 活动中的本机纯文本已有预览。附件、Skill 和引导仍需读取权威投影。 */
export function hasLocalTurnText(row: ConversationView) {
  const operation = row.pendingSubmissionId ?? row.queueOperationId;
  const message = row.userMessage;
  return Boolean(operation && row.pending && !row.pendingSteering && message?.role === "user"
    && (message.metadata?.source === "optimistic" || message.metadata?.source === "submission")
    && !message.metadata.skill_selection && message.metadata.pending_submission_id === operation
    && !message.attachments?.length);
}

/** 只交接同一个操作。回执和实时控制可能以任意顺序到达。 */
export function localTurnInput(rows: readonly ConversationView[], operation: string | null | undefined,
  sessionId: string, threadId: string, turnId: string, jobId: string, executionId: string) {
  if (!operation) return undefined;
  return rows.find(row => row.sessionId === sessionId && row.threadId === threadId
    && (row.pendingSubmissionId ?? row.queueOperationId) === operation
    && (!row.jobId || row.jobId === jobId) && (!row.turnId || row.turnId === turnId)
    && (!row.executionId || row.executionId === executionId)
    && hasLocalTurnText(row));
}

export function acceptLocalTurn(rows: ConversationView[], accepted: ComposerInputAccepted): ConversationView[] {
  const { operation_id: operation, session_id: session, thread_id: thread,
    turn_id: turn, job_id: job, execution_id: execution } = accepted;
  const remaining = rows.filter(item => item.pendingSubmissionId !== operation);
  if (accepted.disposition !== "opened" || !turn || !job || !execution) return remaining;
  const row = localTurnInput(rows, operation, session, thread, turn, job, execution);
  if (!row?.userMessage || !row.pendingSubmissionId || remaining.some(item => item.turnId === turn || item.jobId === job)) {
    return remaining;
  }
  return [...remaining, {
    ...row, conversationId: turn, turnId: turn, jobId: job, executionId: execution,
    queueOperationId: operation, pendingSubmissionId: undefined, pendingPosition: undefined,
    userMessage: { ...row.userMessage, message_id: accepted.message_id },
  }];
}
