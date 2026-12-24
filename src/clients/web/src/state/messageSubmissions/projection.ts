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
    if (item.queueOperationId && item.userMessage) {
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
        ...(record.error ? { submission_error: record.error } : {}) },
      created_at: createdAt, updated_at: createdAt,
    },
    assistantMessages: [], events: [], jobId: null,
    status: record.state === "rejected" ? "error" : "queued",
    pending: record.state !== "rejected", pendingSubmissionId: operationId, source: "pending",
  };
}

export function mergeSubmissionConversation(existing: ConversationView[], conversation: ConversationView | null) {
  if (!conversation || existing.some(item => item.queueOperationId === conversation.pendingSubmissionId)) return existing;
  return [...existing.filter(item => item.pendingSubmissionId !== conversation.pendingSubmissionId), conversation];
}
