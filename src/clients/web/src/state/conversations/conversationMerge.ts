import type { ConversationView } from "../../types/frontend";
import { dedupeTraceEvents } from "../traceEvents";

/** 已结算或截断的历史不能被迟到的事件改回运行态。 */
export const TERMINAL_TURN_STATUSES = new Set([
  "completed",
  "succeeded",
  "failed",
  "cancelled",
  "timed_out",
  "truncated",
]);

function conversationStartTimeMs(conversation: ConversationView): number {
  const messageTime = conversation.userMessage?.created_at;
  if (messageTime) {
    return new Date(messageTime).getTime();
  }
  const firstEvent = conversation.events[0];
  return firstEvent ? new Date(firstEvent.timestamp).getTime() : 0;
}

export function sortConversationViews(
  conversations: ConversationView[],
): ConversationView[] {
  const startTimeMsByConversation = new WeakMap<ConversationView, number>();
  const startTimeMsForSort = (conversation: ConversationView): number => {
    const cached = startTimeMsByConversation.get(conversation);
    if (cached !== undefined) {
      return cached;
    }
    const startTimeMs = conversationStartTimeMs(conversation);
    startTimeMsByConversation.set(conversation, startTimeMs);
    return startTimeMs;
  };
  return [...conversations].sort((left, right) => {
    if (left.pending !== right.pending) {
      return left.pending ? 1 : -1;
    }
    if (left.pending && right.pending) {
      return (
        (left.pendingPosition ?? left.enqueueSequence ?? Number.MAX_SAFE_INTEGER)
        - (right.pendingPosition ?? right.enqueueSequence ?? Number.MAX_SAFE_INTEGER)
      );
    }
    if (left.sessionId === right.sessionId && left.threadId === right.threadId
      && left.turnOrdinal !== undefined && right.turnOrdinal !== undefined) {
      return left.turnOrdinal - right.turnOrdinal;
    }
    return startTimeMsForSort(left) - startTimeMsForSort(right);
  });
}

function conversationIdentityKey(conversation: ConversationView): string | null {
  const owner = JSON.stringify([conversation.sessionId, conversation.threadId]);
  if (conversation.turnId) return `${owner}:turn:${conversation.turnId}`;
  const messageId = conversation.userMessage?.message_id ?? "";
  if (messageId) {
    return `${owner}:message:${messageId}`;
  }

  const jobId = conversation.jobId ?? "";
  if (jobId) {
    return `${owner}:job:${jobId}`;
  }

  return null;
}

export function conversationsMatch(
  left: ConversationView,
  right: ConversationView,
): boolean {
  if (left.sessionId !== right.sessionId || left.threadId !== right.threadId) return false;
  if (left.turnId && right.turnId) return left.turnId === right.turnId;
  if (left.queueOperationId && right.queueOperationId && (!left.jobId || !right.jobId)) {
    return left.queueOperationId === right.queueOperationId;
  }
  const leftMessageId = left.userMessage?.message_id ?? "";
  const rightMessageId = right.userMessage?.message_id ?? "";
  if (leftMessageId && rightMessageId && leftMessageId === rightMessageId) {
    return true;
  }

  const leftJobId = left.jobId ?? "";
  const rightJobId = right.jobId ?? "";
  return Boolean(leftJobId && rightJobId && leftJobId === rightJobId);
}

export function conversationMatchKeys(conversation: ConversationView): string[] {
  const keys: string[] = conversation.turnId
    ? [JSON.stringify([conversation.sessionId, conversation.threadId, "turn", conversation.turnId])]
    : [];
  if (conversation.queueOperationId) {
    keys.push(JSON.stringify([conversation.sessionId, conversation.threadId, "operation", conversation.queueOperationId]));
  }
  const messageId = conversation.userMessage?.message_id ?? "";
  if (messageId) {
    keys.push(JSON.stringify([
      conversation.sessionId,
      conversation.threadId,
      "message",
      messageId,
    ]));
  }

  const jobId = conversation.jobId ?? "";
  if (jobId) {
    keys.push(JSON.stringify([
      conversation.sessionId,
      conversation.threadId,
      "job",
      jobId,
    ]));
  }
  return keys;
}

export function mergeConversation(
  persisted: ConversationView,
  pending: ConversationView,
): ConversationView {
  if (persisted.bodyEvicted) return persisted;
  // 未领取的队列帧没有 Job／Turn。领取后只沿原操作交接输入，不能把排队状态写回活动执行。
  if (persisted.queueOperationId && persisted.queueOperationId === pending.queueOperationId
    && Boolean(persisted.jobId) !== Boolean(pending.jobId)) {
    const [claimed, queued] = persisted.jobId ? [persisted, pending] : [pending, persisted];
    return claimed.source === "turn" || claimed.userMessage ? claimed : { ...claimed, userMessage: queued.userMessage };
  }
  const userMessage = persisted.userMessage && pending.userMessage
    ? {
        ...persisted.userMessage,
        ...pending.userMessage,
        // 摘要不替换已展示的完整输入；详情到达后采用后端正文及正式附件引用。
        ...(persisted.source === "turn" && !persisted.userMessage.metadata?.summary
          ? persisted.userMessage : pending.userMessage),
        // Turn 详情/摘要可能先于 live 状态到达；保留乐观 replay
        // 的操作元数据，否则回退提示会在新 Job 运行期间消失。
        metadata: {
          ...persisted.userMessage.metadata,
          ...pending.userMessage.metadata,
        },
      }
    : persisted.historyGaps?.some(gap => gap.item_id === persisted.rootInputItemId)
      ? null : persisted.userMessage ?? pending.userMessage;
  const changedExecution = persisted.turnId && persisted.turnId === pending.turnId
    && persisted.jobId && pending.jobId && persisted.jobId !== pending.jobId;
  if (changedExecution) {
    // 当前控制面已确认新执行时保留历史成员，旧终态只属于前一执行。
    return pending.activeJobOverlay
      ? { ...persisted, ...pending, queueOperationId: persisted.queueOperationId ?? pending.queueOperationId,
          userMessage: persisted.userMessage, responseItems: persisted.responseItems,
          turnStartedAt: persisted.turnStartedAt, taskTrigger: persisted.taskTrigger,
          turnStatus: pending.turnStatus ?? "running" }
      : persisted;
  }
  const persistedTerminal = persisted.displayMode === "history"
    && Boolean(persisted.turnStatus)
    && TERMINAL_TURN_STATUSES.has(persisted.turnStatus!);
  if (persistedTerminal) {
    // terminal Turn 已经由后端 projection 确认后，完整替换 live 业务镜像；
    // pending 只贡献诊断事件和乐观操作元数据，不能重新暴露流式思考正文。
    return {
      ...pending,
      ...persisted,
      displayMode: "history",
      userMessage,
      events: dedupeTraceEvents([...persisted.events, ...pending.events]),
      pending: false,
      activeJobOverlay: false,
      source: "turn",
    };
  }
  if (persisted.source === "turn" && pending.displayMode === "live") {
    if (persisted.sessionId !== pending.sessionId
      || persisted.jobId !== pending.jobId
      || (pending.turnId && persisted.turnId !== pending.turnId)) {
      throw new Error("当前 Turn 投影与 live 对话的 Session/Job/Turn 归属不一致");
    }
    // 已可读成员与仍在生成的正文在消息流投影处按来源交接。
    return {
      ...pending,
      userMessage,
      turnId: persisted.turnId,
      queueOperationId: persisted.queueOperationId ?? pending.queueOperationId,
      executionId: persisted.executionId ?? pending.executionId,
      turnStartedAt: persisted.turnStartedAt ?? pending.turnStartedAt,
      taskTrigger: persisted.taskTrigger ?? pending.taskTrigger,
      turnRevision: persisted.turnRevision,
      turnOrdinal: persisted.turnOrdinal,
      turnItemsView: persisted.turnItemsView,
      sourceViewId: persisted.sourceViewId,
      sourceViewRevision: persisted.sourceViewRevision,
      activityOutline: persisted.activityOutline,
      historyGaps: persisted.historyGaps,
      rootInputItemId: persisted.rootInputItemId,
      activityStats: persisted.activityStats,
      supplementalInputs: persisted.supplementalInputs,
      rootLogicalItemOrdinal: persisted.rootLogicalItemOrdinal,
      responseItems: persisted.responseItems ?? pending.responseItems,
      turnStatus: TERMINAL_TURN_STATUSES.has(pending.turnStatus ?? "")
        ? pending.turnStatus : persisted.turnStatus,
    };
  }
  const assistantMessages: NonNullable<ConversationView["assistantMessages"]> = [];
  const seenAssistantMessageIds = new Set<string>();
  for (const messages of [persisted.assistantMessages, pending.assistantMessages]) {
    for (const message of messages ?? []) {
      if (seenAssistantMessageIds.has(message.message_id)) {
        continue;
      }
      seenAssistantMessageIds.add(message.message_id);
      assistantMessages.push(message);
    }
  }
  return {
    ...persisted,
    ...pending,
    displayMode: pending.displayMode,
    userMessage,
    assistantMessages,
    events: dedupeTraceEvents([...persisted.events, ...pending.events]),
    source: pending.source === "pending" ? "pending" : persisted.source,
  };
}

export function dedupeConversationViews(
  conversations: ConversationView[],
): ConversationView[] {
  const merged: ConversationView[] = [];
  const seen = new Map<string, number>();

  for (const conversation of conversations) {
    const identityKey = conversationIdentityKey(conversation);
    if (!identityKey) {
      merged.push(conversation);
      continue;
    }

    const existingIndex = seen.get(identityKey);
    if (existingIndex === undefined) {
      seen.set(identityKey, merged.length);
      merged.push(conversation);
      continue;
    }

    merged[existingIndex] = mergeConversation(
      merged[existingIndex],
      conversation,
    );
  }

  return merged;
}
