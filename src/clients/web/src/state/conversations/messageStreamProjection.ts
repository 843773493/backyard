import type { TurnResponseItem } from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import {
  messageStreamToResponseItems,
  messageStreamActivityItems,
  type MessageStreamState,
} from "../messageStream/index";
import { isTerminalStatus } from "../messageStream/state";
import { TERMINAL_TURN_STATUSES } from "./conversationMerge";

const ACTIVITY_PART_KINDS = new Set([
  "reasoning",
  "reasoning_summary",
  "reasoning_encrypted",
  "tool_call",
  "tool_result",
]);

// 消息流版本不可变；弱引用只复用展示派生值，不延长历史流的缓存生命周期。
const streamProjections = new WeakMap<MessageStreamState, TurnResponseItem[]>();

function messageStreamActivityStats(
  parts: TurnResponseItem[],
): NonNullable<ConversationView["activityStats"]> {
  let itemCount = 0;
  for (const part of parts) {
    if (ACTIVITY_PART_KINDS.has(part.kind)) itemCount += 1;
  }
  return {
    duration_ms: null,
    item_count: itemCount,
  };
}

function streamsForSession(
  streams: Map<string, MessageStreamState>,
  sessionCacheKey: string,
  executionIds?: ReadonlyMap<string, string>,
): Map<string, Map<string, Map<string, MessageStreamState>>> {
  const bySession = new Map<string, Map<string, Map<string, MessageStreamState>>>();
  for (const candidate of streams.values()) {
    if (candidate.sessionCacheKey !== sessionCacheKey) continue;
    const executionId = executionIds?.get(candidate.turnId);
    if (executionId && candidate.executionId !== executionId) continue;
    let byThread = bySession.get(candidate.sessionId);
    if (!byThread) {
      byThread = new Map();
      bySession.set(candidate.sessionId, byThread);
    }
    let byTurn = byThread.get(candidate.threadId);
    if (!byTurn) {
      byTurn = new Map();
      byThread.set(candidate.threadId, byTurn);
    }
    // 消息流缓存已按 Thread／Turn 保留最新一条流，序号只用于该流内部。
    byTurn.set(candidate.turnId, candidate);
  }
  return bySession;
}

export function applyMessageStreamProjection(
  conversations: ConversationView[],
  streams: Map<string, MessageStreamState>,
  sessionCacheKey: string,
): ConversationView[] {
  const executionIds = new Map<string, string>();
  for (const conversation of conversations) {
    if (conversation.turnId && conversation.executionId) executionIds.set(conversation.turnId, conversation.executionId);
  }
  const streamsBySession = streamsForSession(streams, sessionCacheKey, executionIds);
  return conversations.map((conversation) => {
    if (conversation.threadId === undefined || conversation.turnId === undefined) {
      return conversation;
    }
    const stream = streamsBySession.get(conversation.sessionId)
      ?.get(conversation.threadId)
      ?.get(conversation.turnId);
    if (!stream) return conversation;
    const terminalTurn = conversation.turnStatus
      && TERMINAL_TURN_STATUSES.has(conversation.turnStatus);
    const startedAt = stream.startedAt ?? conversation.turnStartedAt;
    let liveResponseItems = streamProjections.get(stream);
    if (!liveResponseItems) {
      liveResponseItems = messageStreamToResponseItems(stream);
      streamProjections.set(stream, liveResponseItems);
    }
    // 一次消息流只包含当前 attempt。此前已提交的过程继续使用原 canonical Item。
    const historicalProcess = (conversation.responseItems ?? []).filter(part =>
      part.kind !== "context_notice" && !part.final && part.source?.execution_id
      && stream.executionId && part.source.execution_id !== stream.executionId);
    const notices = (conversation.responseItems ?? []).filter(part => part.kind === "context_notice");
    const knownNotices = new Set(notices.map(part => part.id));
    const liveNotices = stream.contextNotices?.filter(part => !knownNotices.has(part.id)) ?? [];
    const responseItems = [...historicalProcess, ...liveResponseItems, ...notices, ...liveNotices];
    const activityStats = messageStreamActivityStats(responseItems);
    if (terminalTurn) {
      // Job API/Turn projection 已经确认终态时，任何旧 stream（包括错误的
      // completed）只能作为诊断镜像保留，不能重新驱动聊天状态或活动遮罩。
      const terminalConversationStatus =
        conversation.turnStatus === "completed"
        || conversation.turnStatus === "succeeded"
          ? "done"
          : "error";
      return {
        ...conversation,
        ...(conversation.displayMode === "live"
          && isTerminalStatus(stream.streamStatus)
          ? {
              responseItems,
              activityStats,
            }
          : {}),
        status: terminalConversationStatus,
        activeJobOverlay: false,
        pending: false,
        activityItems: messageStreamActivityItems(stream),
        messageStream: {
          connectionStatus: stream.connectionStatus,
          streamStatus: stream.streamStatus,
          lastEventSeq: stream.lastEventSeq,
          failure: stream.failure,
          protocolError: stream.protocolError,
          recovery: stream.recovery,
          activeState: stream.activeState,
          currentModelCallId: stream.currentModelCallId,
          modelCalls: stream.modelCalls,
          activities: stream.activities,
          resumable: stream.resumable,
        },
      };
    }
    const terminalStatus = stream.streamStatus === "completed"
      ? "done"
      : stream.streamStatus === "interrupted" || stream.streamStatus === "failed"
        ? "error"
        : "running";
    return {
      ...conversation,
      turnStartedAt: startedAt,
      executionId: stream.executionId ?? conversation.executionId,
      responseItems,
      activityStats,
      status: terminalStatus,
      activeJobOverlay: !isTerminalStatus(stream.streamStatus),
      activityItems: messageStreamActivityItems(stream),
      messageStream: {
        connectionStatus: stream.connectionStatus,
        streamStatus: stream.streamStatus,
        lastEventSeq: stream.lastEventSeq,
        failure: stream.failure,
        protocolError: stream.protocolError,
        recovery: stream.recovery,
        activeState: stream.activeState,
        currentModelCallId: stream.currentModelCallId,
        modelCalls: stream.modelCalls,
        activities: stream.activities,
        resumable: stream.resumable,
      },
    };
  });
}
