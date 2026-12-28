import type { TurnResponseItem } from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import {
  messageStreamToResponseItems,
  messageStreamActivityItems,
  type MessageStreamState,
} from "../messageStream/index";
import { isTerminalStatus } from "../messageStream/state";
import { TERMINAL_TURN_STATUSES } from "./conversationMerge";
import type { TurnRecord } from "../session/turnTimeline";
import { mergeCanonicalItem, modelToolAssociationKey } from "../timeline/responseItems";

const ACTIVITY_PART_KINDS = new Set([
  "reasoning",
  "reasoning_summary",
  "reasoning_encrypted",
  "tool_call",
  "tool_result",
]);

// 消息流版本不可变；弱引用只复用展示派生值，不延长历史流的缓存生命周期。
const streamProjections = new WeakMap<MessageStreamState, TurnResponseItem[]>();

function liveProjection(stream: MessageStreamState) {
  const cached = streamProjections.get(stream);
  if (cached) return cached;
  const parts = messageStreamToResponseItems(stream);
  streamProjections.set(stream, parts);
  return parts;
}

function blockCoordinate(part: TurnResponseItem): string | undefined {
  const { model_call_id, content_block_index } = part.source;
  if (!model_call_id || content_block_index == null || part.kind === "tool_call" || part.kind === "tool_result") return;
  return JSON.stringify([model_call_id, content_block_index, part.kind === "final_text" ? "text" : part.kind]);
}

function historyAlias(part: TurnResponseItem): string | undefined {
  if (part.kind !== "tool_call" && part.kind !== "tool_result") return blockCoordinate(part);
  const call = modelToolAssociationKey(part);
  return call && `${part.kind}:${call}`;
}

function textCall(part: TurnResponseItem) {
  return part.kind === "text" || part.kind === "final_text" ? part.source.model_call_id : undefined;
}

function historyMatches(historical: readonly TurnResponseItem[], live: readonly TurnResponseItem[]) {
  const byId = new Map(historical.flatMap(part => part.source.item_id ? [[part.source.item_id, part] as const] : []));
  const byAlias = new Map<string, TurnResponseItem | null>();
  const liveAliases = new Map<string, number>();
  // 整条纯文本消息没有块序号。仅当同一次调用的两侧各有一份正文时，才按调用交接。
  const wholeTexts = new Map<string, TurnResponseItem | null>();
  for (const part of historical) {
    const call = textCall(part);
    if (call) {
      const whole = part.source.item_id && part.source.content_block_index == null && !part.source.message_group;
      wholeTexts.set(call, whole && !wholeTexts.has(call) ? part : null);
    }
    const alias = part.source.item_id && historyAlias(part);
    if (alias) byAlias.set(alias, byAlias.has(alias) ? null : part);
  }
  const singleLiveText = new Set<string>();
  for (const part of live) {
    const call = textCall(part);
    if (call && wholeTexts.get(call)) {
      if (singleLiveText.has(call)) wholeTexts.delete(call);
      else singleLiveText.add(call);
    }
    const alias = historyAlias(part);
    if (alias) liveAliases.set(alias, (liveAliases.get(alias) ?? 0) + 1);
  }
  return (part: TurnResponseItem) => {
    const exact = part.source.item_id && byId.get(part.source.item_id);
    if (exact) return exact;
    const tool = part.kind === "tool_call" || part.kind === "tool_result";
    // 历史可采用同一工具的请求载体，实时已保存的 attempt Item 仍可按原 ID 补读。
    if (!tool && (part.source.item_id || part.status !== "completed")) return undefined;
    const call = textCall(part);
    if (call && wholeTexts.get(call)) return wholeTexts.get(call);
    const alias = historyAlias(part);
    return alias && liveAliases.get(alias) === 1 ? byAlias.get(alias) : undefined;
  };
}

/** 历史真正交付同一块的正文后，实时侧只留下可按原来源补读的定位。 */
export function releaseHistoricalBlocks(stream: MessageStreamState, turn: TurnRecord): MessageStreamState {
  if (!stream.executionId || stream.executionId !== turn.execution_id || !turn.source_view_id
    || turn.source_view_revision == null || !turn.response_items?.length
    || !stream.blocks.some(block => block.status === "completed" && !block.historySource)) return stream;
  const live = liveProjection(stream);
  const match = historyMatches(turn.response_items, live);
  const sources = new Map<string, TurnResponseItem["source"]>();
  for (const part of live) {
    if (part.status !== "completed" || part.source.item_id || !blockCoordinate(part)) continue;
    const canonical = match(part);
    if (canonical?.projection !== "detail") continue;
    sources.set(part.id, { ...canonical.source,
      fork_point: canonical.source.fork_point ?? { view_id: turn.source_view_id, view_revision: turn.source_view_revision } });
  }
  if (!sources.size) return stream;
  return { ...stream, blocks: stream.blocks.map(block => {
    const historySource = sources.get(block.block_id);
    return historySource && block.status === "completed"
      ? { ...block, text: "", items: [], historySource } : block;
  }) };
}

/** 仅按历史身份或唯一的同模型块坐标交接，保留仍未写入历史的实时部件。 */
function joinResponses(conversation: ConversationView, live: TurnResponseItem[], stream: MessageStreamState): TurnResponseItem[] {
  const historical = conversation.responseItems ?? [];
  const find = historyMatches(historical, live);
  const replacements = new Set<string>();
  const merged = live.map(part => {
    const match = find(part);
    if (!match || match.kind === "context_notice") return part;
    replacements.add(match.id);
    const combined = match.projection === "detail" || part.projection === "summary" ? match : {
      ...part, ...match, projection: part.projection, text: part.text || match.text,
      content: part.content ?? match.content, arguments: part.arguments ?? match.arguments,
      result: part.result ?? match.result,
    };
    if (part.kind !== "tool_call" && part.kind !== "tool_result") return combined;
    const tool = mergeCanonicalItem(part, combined);
    // 补读正文不改变同一 Item 已提交的分支位置。按调用配对的不同载体不能沿用该位置。
    const point = part.source.fork_point;
    return point && !tool.source.fork_point && part.source.item_id === tool.source.item_id
      ? { ...tool, source: { ...tool.source, fork_point: point } } : tool;
  });
  const previous = historical.filter(part => !replacements.has(part.id) && part.kind !== "context_notice");
  const notices = historical.filter(part => part.kind === "context_notice");
  const knownNotices = new Set(notices.map(part => part.id));
  return [...previous, ...merged, ...notices, ...(stream.contextNotices?.filter(part => !knownNotices.has(part.id)) ?? [])];
}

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
    const responseItems = joinResponses(conversation, liveProjection(stream), stream);
    const streamedStats = messageStreamActivityStats(responseItems);
    const activityStats = conversation.activityStats
      ? { ...conversation.activityStats, item_count: Math.max(conversation.activityStats.item_count, streamedStats.item_count) }
      : streamedStats;
    const messageStream = {
      turnStreamId: stream.turnStreamId,
      connectionStatus: stream.connectionStatus,
      streamStatus: stream.streamStatus,
      terminalOutcome: stream.terminalOutcome,
      lastEventSeq: stream.lastEventSeq,
      failure: stream.failure,
      protocolError: stream.protocolError,
      recovery: stream.recovery,
      activeState: stream.activeState,
      currentModelCallId: stream.currentModelCallId,
      modelCalls: stream.modelCalls,
      activities: stream.activities,
      resumable: stream.resumable,
    };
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
        messageStream,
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
      messageStream,
    };
  });
}
