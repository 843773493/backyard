import type { ConversationView } from "../../types/frontend";
import type { FrozenMessageSubmission } from "./storage";

/** 本地只展示尚未确认的输入；一旦受理由权威队列和历史接管。 */
export function submissionConversation(record: FrozenMessageSubmission): ConversationView | null {
  if (record.executionId !== undefined) return null;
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
