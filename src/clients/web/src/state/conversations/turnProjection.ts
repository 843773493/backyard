import { mergeCanonicalItems } from "../timeline/responseItems";
import type { Message, TraceEvent } from "../../types/backend";
import type { AppState, ConversationView } from "../../types/frontend";
import { isTurnDetail, type TurnRecord } from "../session/turnTimeline";

function turnConversationStatus(
  turn: TurnRecord,
): ConversationView["status"] {
  if (turn.status === "accepted" || turn.status === "queued") {
    return "queued";
  }
  if (turn.status === "completed" || turn.status === "succeeded" || turn.status === "truncated") {
    return "done";
  }
  if (
    turn.status === "failed"
    || turn.status === "cancelled"
    || turn.status === "timed_out"
  ) {
    return "error";
  }
  return "running";
}

export function conversationFromTurn(turn: TurnRecord, threadId: string): ConversationView {
  const userMessages = turn.user_messages ?? [];
  const missing = turn.history_gaps?.length ? new Set(turn.history_gaps.map(gap => gap.item_id)) : undefined;
  const firstUserMessage = turn.root_input_item_id && missing?.has(turn.root_input_item_id)
    ? undefined : userMessages.find(message => !message.supplement_item_id);
  const userContent = firstUserMessage
    ? "content" in firstUserMessage ? firstUserMessage.content : firstUserMessage.preview ?? ""
    : "";
  const attachments = firstUserMessage && "attachments" in firstUserMessage
    ? firstUserMessage.attachments ?? [] : [];
  const userMessage: Message | null = firstUserMessage
    ? {
        message_id: firstUserMessage.message_id,
        session_id: turn.session_id,
        thread_id: threadId,
        role: "user",
        content: userContent,
        attachments,
        metadata: {
          ...("metadata" in firstUserMessage
            ? firstUserMessage.metadata ?? {}
            : {}),
          source: "turn_projection",
          last_item_message_id: firstUserMessage.message_id,
          job_id: turn.job_id,
          turn_id: turn.turn_id,
          turn_revision: turn.revision,
          summary: !isTurnDetail(turn),
        },
        created_at: firstUserMessage.created_at,
        updated_at: turn.updated_at,
      }
    : null;
  const assistantContent = isTurnDetail(turn)
    ? turn.final_response ?? turn.response_preview ?? ""
    : turn.response_preview ?? "";
  const assistantMessages: Message[] = assistantContent
    ? [{
        message_id: `${turn.turn_id}:assistant`,
        session_id: turn.session_id,
        thread_id: threadId,
        role: "assistant",
        content: assistantContent,
        attachments: [],
        metadata: {
          source: "turn_projection",
          job_id: turn.job_id,
          turn_id: turn.turn_id,
          turn_revision: turn.revision,
          summary: !isTurnDetail(turn),
        },
        created_at: turn.completed_at ?? turn.updated_at,
        updated_at: turn.updated_at,
      }]
    : [];
  const thinkingBlocks = (turn.thinking_blocks ?? []).map((block) => ({
    kind: block.kind,
    text: block.text ?? "",
  }));
  const toolSummary = turn.tool_summary ?? [];

  return {
    conversationId: turn.turn_id,
    threadId,
    displayMode: "history",
    turnId: turn.turn_id,
    queueOperationId: turn.composer_operation_id ?? undefined,
    executionId: turn.execution_id ?? undefined,
    turnStartedAt: turn.started_at ?? undefined,
    taskTrigger: turn.task_trigger ?? undefined,
    turnRevision: turn.revision,
    bodyEvicted: turn.bodyEvicted,
    sourceViewId: turn.source_view_id,
    activityOutline: turn.activityOutline,
    historyTruncated: isTurnDetail(turn) && turn.detail_truncated,
    historyGaps: turn.history_gaps,
    rootInputItemId: turn.root_input_item_id,
    sourceViewRevision: turn.source_view_revision,
    turnOrdinal: turn.ordinal,
    turnItemsView: isTurnDetail(turn) ? "full" : "summary",
    rootLogicalItemOrdinal: turn.root_logical_item_ordinal ?? undefined,
    turnStatus: turn.status as ConversationView["turnStatus"],
    turnFailure: turn.failure,
    firstModelRequest: turn.first_model_request,
    lastModelRequest: turn.last_model_request,
    activityStats: turn.activity_stats
      ? {
          ...(turn.handoffItems && { awaitingOutline: true }),
          duration_ms: turn.activity_stats.duration_ms ?? null,
          ...(turn.activity_stats.counts && { counts: turn.activity_stats.counts }),
          ...(turn.activity_stats.groups && { groups: turn.activity_stats.groups }),
          item_count: turn.activity_stats.item_count ?? 0,
          ...(turn.activity_stats.first_item_sequence !== undefined
            ? {
                first_item_sequence:
                  turn.activity_stats.first_item_sequence ?? null,
              }
            : {}),
          ...(turn.activity_stats.last_item_sequence !== undefined
            ? {
                last_item_sequence:
                  turn.activity_stats.last_item_sequence ?? null,
              }
            : {}),
        }
      : undefined,
    sessionId: turn.session_id,
    userMessage,
    supplementalInputs: userMessages.flatMap(message => message.supplement_item_id && !missing?.has(message.supplement_item_id)
      ? [{ ...message, supplement_item_id: message.supplement_item_id }] : []),
    assistantMessages,
    thinkingBlocks,
    toolSummary,
    responseItems: turn.handoffItems ? mergeCanonicalItems(turn.handoffItems, turn.response_items ?? []) : turn.response_items ?? [],
    events: isTurnDetail(turn) ? (turn.items ?? []) as TraceEvent[] : [],
    status: turnConversationStatus(turn),
    jobId: turn.job_id,
    pending: turn.root_logical_item_ordinal == null && (turn.status === "accepted" || turn.status === "queued"),
    source: "turn",
  };
}

const turnConversationCache = new WeakMap<TurnRecord, ConversationView>();

export function turnTimelineConversations(
  state: AppState,
  sessionCacheKey: string,
  sessionId: string,
): ConversationView[] {
  const timeline = state.turnTimelinesByThreadScope?.get(sessionCacheKey);
  if (!timeline) {
    return [];
  }
  if (timeline.scopeKey !== sessionCacheKey) {
    throw new Error("Turn timeline 与当前会话视图的范围不一致");
  }
  const conversations: ConversationView[] = [];
  for (const turnId of timeline.orderedTurnIds) {
    const turn = timeline.turnsById[turnId];
    if (turn?.session_id !== sessionId) {
      continue;
    }
    if (!timeline.threadId) throw new Error("Turn 消息投影缺少已读取的 thread owner");
    const cached = turnConversationCache.get(turn);
    if (cached?.threadId === timeline.threadId) {
      conversations.push(cached);
      continue;
    }
    const conversation = conversationFromTurn(turn, timeline.threadId);
    turnConversationCache.set(turn, conversation);
    conversations.push(conversation);
  }
  return conversations;
}
