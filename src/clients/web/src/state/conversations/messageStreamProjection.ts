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
  const { model_call_id, content_block_index, message_group } = part.source;
  // 整条 AIMessage 先按 content 顺序拆分，再追加工具声明，正文的组内序号即原块位置。
  const index = content_block_index ?? message_group?.ordinal;
  if (!model_call_id || index == null || part.kind === "tool_call" || part.kind === "tool_result") return;
  return JSON.stringify([model_call_id, index, part.kind === "final_text" ? "text" : part.kind]);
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
    || turn.source_view_revision == null) return stream;
  if (stream.handoffItems && (turn.history_gaps?.length || turn.activityOutline
    && turn.source_view_revision >= (stream.historyHandoff?.view_revision ?? 0))) {
    stream = { ...stream, handoffItems: undefined };
  }
  if (!turn.response_items?.length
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
    // 交接的是声明正文。即使历史声明已完整，是否在等待执行仍由活动流的采用事件决定。
    if (part.kind === "tool_call" && !tool.tool_execution && !tool.tool_outcome
      && !isTerminalStatus(stream.streamStatus) && tool.status !== "failed" && tool.status !== "cancelled") {
      tool.status = part.status;
    }
    if (!tool.activity_timing && part.tool_execution?.execution_completed_at) tool.activity_timing = part.activity_timing;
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

/** 整轮与分组的统计各有自己的覆盖范围。历史与流不能靠快照序号比大小。 */
function messageStreamActivityStats(
  conversation: ConversationView, stream: MessageStreamState, parts: TurnResponseItem[],
): NonNullable<ConversationView["activityStats"]> {
  const history = conversation.activityStats;
  const transferred = stream.historyHandoff;
  const historyCurrent = history?.counts && (!transferred || (conversation.sourceViewRevision ?? -1) > transferred.view_revision
    || conversation.sourceViewRevision === transferred.view_revision && conversation.sourceViewId === transferred.view_id);
  if (!historyCurrent && !transferred) {
    const visible = parts.filter(part => ACTIVITY_PART_KINDS.has(part.kind)).length;
    return { duration_ms: null, ...history, item_count: Math.max(history?.item_count ?? 0, visible) };
  }

  // 旧历史窗口只帮助匹配身份。新增量只来自当前流，历史中缺少 fork_point 的工具不再重复相加。
  const active = liveProjection(stream);
  const canonical = historyMatches(conversation.responseItems ?? [], active);
  const baseline = historyCurrent ? history!.counts! : transferred!;
  const counts = { tool_count: baseline.tool_count, reasoning_count: baseline.reasoning_count, subcall_count: baseline.subcall_count };
  let itemCount = historyCurrent ? history!.item_count : transferred!.item_count;
  // 声明先移交时，活跃结果仍与它属于同一行。只有整对释放后才进入流的累计数。
  const closed = new Set<string>();
  if (!historyCurrent) {
    for (const part of active) {
      if (part.kind === "tool_result" && part.tool_call_id && part.source.item_id && part.status !== "running"
          && part.source.fork_point && part.source.fork_point.view_revision <= transferred!.view_revision) {
        closed.add(modelToolAssociationKey(part) ?? part.tool_call_id);
      }
    }
  }
  const pending = new Set<string>();
  const represented = new Set<string>();
  for (const part of active) {
    if (!ACTIVITY_PART_KINDS.has(part.kind) || part.kind === "reasoning_encrypted") continue;
    const key = part.tool_call_id && (modelToolAssociationKey(part) ?? part.tool_call_id);
    const point = part.source.fork_point;
    const covered = historyCurrent
      ? canonical(part)?.source.activity_group_item_id || part.source.activity_group_item_id || point && point.view_revision <= (conversation.sourceViewRevision ?? -1)
      : part.source.item_id && (!key || closed.has(key));
    if (covered) {
      if (key) represented.add(key);
      continue;
    }
    itemCount++;
    if (key) pending.add(key);
    else if (part.kind === "tool_call" || part.kind === "tool_result") counts.tool_count++;
    else counts.reasoning_count++;
  }
  for (const key of pending) if (!represented.has(key)) counts.tool_count++;
  return { duration_ms: null, ...history, item_count: itemCount, counts };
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
    const live = liveProjection(stream);
    const pending = stream.handoffItems && !conversation.historyGaps?.length && !terminalTurn
      && (!conversation.activityOutline || (conversation.sourceViewRevision ?? -1) < (stream.historyHandoff?.view_revision ?? 0));
    const responseItems = joinResponses(conversation, pending ? [...stream.handoffItems!, ...live] : live, stream);
    const activityStats = messageStreamActivityStats(conversation, stream, responseItems);
    if (pending) {
      // 旧组的成员和新组的统计不能拼接。轮廓到达后同一帧切回权威成员和分组数。
      activityStats.awaitingOutline = true;
      activityStats.groups = undefined;
    }
    const started = new Set(stream.toolExecutions.map(tool => tool.tool_call_id));
    const messageStream = {
      waitingToolCount: stream.requiresSnapshot || stream.pendingEvents.length ? undefined
        : Object.entries(stream.toolCalls).filter(([id, call]) =>
          call.adopted === true && call.completed_seq == null && !started.has(id)).length,
      turnStreamId: stream.turnStreamId,
      connectionStatus: stream.connectionStatus,
      streamStatus: stream.streamStatus,
      terminalOutcome: stream.terminalOutcome,
      lastEventSeq: stream.lastEventSeq,
      failure: stream.failure,
      protocolError: stream.protocolError,
      recovery: stream.recovery,
      activeState: stream.activeState,
      agentLoopStatus: stream.agentLoopStatus,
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
