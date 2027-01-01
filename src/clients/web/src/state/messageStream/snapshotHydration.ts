// 快照 hydration：把后端权威 snapshot 反序列化为完整消息流状态，并重放已缓冲的乱序事件。
import type { MessageStreamSnapshot } from "../../api/stream/messageStreamSnapshot";
import { messageStreamToResponseItems } from "./responseProjection";
import { mergeToolCall, releaseToolResult } from "./toolReducer";
import {
  MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS,
  MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS,
  activityStatusValue,
  blockStatusValue,
  boundedMessageStreamText,
  committedBlockSource,
  committedItemAnchor,
  committedToolAnchor,
  createMessageStreamState,
  defaultedTextValue,
  failureFromValue,
  isTerminalStatus,
  messageStreamProjectionFits,
  optionalTextValue,
  toolUiFromValue,
  sortActivities,
  sortBlocks,
  sortToolExecutions,
  toolExecutionOutcomeValue,
  toolExecutionStatusValue,
} from "./state";
import type {
  MessageStreamActiveState,
  MessageStreamActivity,
  MessageStreamBlock,
  MessageStreamEvent,
  MessageStreamLifecycle,
  MessageStreamState,
  MessageStreamToolExecution,
} from "./types";

type SnapshotBlock = MessageStreamSnapshot["blocks"][number];

type SnapshotToolExecution = MessageStreamSnapshot["tool_executions"][number];

type SnapshotActivity = MessageStreamSnapshot["activities"][number];

type SnapshotActiveState = NonNullable<MessageStreamSnapshot["active_state"]>;

export function applySnapshotState(
  current: MessageStreamState,
  snapshot: MessageStreamSnapshot,
  identity: Pick<MessageStreamEvent, "turn_stream_id" | "workspace_id">,
): MessageStreamState {
  const next = createMessageStreamState(current.sessionId, current.turnId, identity.turn_stream_id, current.sessionCacheKey, current.threadId);
  next.executionId = snapshot.execution_id;
  next.startedAt = snapshot.started_at;
  next.workspaceId = snapshot.workspace_id ?? identity.workspace_id ?? current.workspaceId;
  next.lastEventSeq = snapshot.snapshot_seq;
  next.historyHandoff = snapshot.history_handoff;
  next.terminalCommitId = snapshot.terminal_commit_id ?? null;
  next.terminalOutcome = snapshot.terminal_outcome ?? null;
  next.streamStatus = snapshot.stream_status;
  next.agentLoopStatus = snapshot.agent_loop_status;
  next.currentModelCallId = snapshot.current_model_call_id ?? null;
  next.currentAttempt = snapshot.current_attempt;
  next.blocks = sortBlocks(
    snapshot.blocks.map(blockFromSnapshot),
  );
  next.toolCalls = toolCallsFromSnapshot(snapshot.tool_calls);
  const active = new Map(current.toolExecutions.filter(tool => tool.status === "running" && tool.sampleReceivedAt != null)
    .map(tool => [tool.tool_execution_id, tool]));
  next.toolExecutions = sortToolExecutions(snapshot.tool_executions.map(value => {
    const tool = toolFromSnapshot(value);
    const previous = active.get(tool.tool_execution_id);
    if (tool.status === "running" && previous && previous.tool_attempt_id === tool.tool_attempt_id
      && previous.tool_call_id === tool.tool_call_id && previous.started_at === tool.started_at) {
      tool.activity_timing = previous.activity_timing;
      tool.sampleReceivedAt = previous.sampleReceivedAt;
    }
    return releaseToolResult(tool, committedToolAnchor(next.toolCalls[tool.tool_call_id], "result_anchor"));
  }));
  next.activeState = activeStateFromSnapshot(snapshot.active_state);
  next.activities = sortActivities(snapshot.activities.map(activityFromSnapshot));
  next.modelCalls = modelCallsFromSnapshot(snapshot.model_calls);
  next.resourceRefs = resourceRefsFromSnapshot(snapshot.resource_refs);
  next.recovery = snapshot.recovery ? { ...snapshot.recovery } : null;
  next.interruptState = snapshot.interrupt_state
    ? {
      requestId: snapshot.interrupt_state.request_id,
      status: snapshot.interrupt_state.status,
      reason: optionalTextValue(snapshot.interrupt_state.reason),
      factConfirmed: snapshot.interrupt_state.fact_confirmed,
    }
    : null;
  next.failure = failureFromSnapshot(snapshot.failure);
  next.resumable = snapshot.resumable;
  next.pendingEvents = current.pendingEvents.filter(
    (pending) => pending.event_seq > next.lastEventSeq,
  );
  const firstPendingSeq = next.pendingEvents[0]?.event_seq;
  const hasPendingGap = firstPendingSeq !== undefined
    && firstPendingSeq > next.lastEventSeq + 1;
  next.connectionStatus = isTerminalStatus(next.streamStatus)
    ? "terminal"
    : hasPendingGap ? "gap" : "connected";
  next.protocolError = hasPendingGap
    ? `消息流 event_seq 不连续: expected=${next.lastEventSeq + 1} actual=${firstPendingSeq}`
    : null;
  const handoff = next.historyHandoff;
  if (handoff && current.executionId && current.executionId === next.executionId
    && current.turnStreamId === next.turnStreamId && current.workspaceId === next.workspaceId
    && !isTerminalStatus(next.streamStatus) && handoff.view_revision >= (current.historyHandoff?.view_revision ?? 0)) {
    // 快照省掉的旧片段只能留在两页展示窗口内。交接引用同样计入原页面字节预算。
    const remaining = new Set(messageStreamToResponseItems(next).map(part => part.id));
    const omitted = [...(current.handoffItems ?? []), ...messageStreamToResponseItems(current)]
      .filter(part => !remaining.has(part.id)).slice(-200);
    if (omitted.length) {
      const visible = { ...next, handoffItems: omitted };
      if (messageStreamProjectionFits(visible)) return visible;
    }
  }
  return next;
}

function lifecycleFromSnapshot(value: MessageStreamLifecycle): MessageStreamLifecycle {
  return {
    activity_timing: value.activity_timing,
    started_seq: value.started_seq,
    last_event_seq: value.last_event_seq,
    completed_seq: value.completed_seq,
    started_at: value.started_at,
    updated_at: value.updated_at,
    completed_at: value.completed_at,
  };
}

function blockFromSnapshot(value: SnapshotBlock): MessageStreamBlock {
  const block: MessageStreamBlock = {
    block_id: value.block_id,
    model_call_id: optionalTextValue(value.model_call_id) ?? null,
    block_index: value.block_index ?? 0,
    carrier_type: defaultedTextValue(value.carrier_type, "text"),
    status: blockStatusValue(value.status),
    text: value.text
      ? boundedMessageStreamText(value.text, MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS)
      : "",
    items: value.items.map((item) => ({ ...item })),
    redacted: value.redacted ?? false,
    projection: defaultedTextValue(value.projection, "streaming"),
    completion_reason: blockCompletionReason(value),
    partial: value.partial ?? false,
    ...lifecycleFromSnapshot(value),
  };
  const historySource = committedBlockSource(block, committedItemAnchor(value.history_anchor));
  if (!historySource) return block;
  return block.status === "running" ? { ...block, pendingAnchor: historySource }
    : { ...block, text: "", items: [], historySource };
}

/**
 * 快照 block 的 completion_reason 归一，必须与事件路径逐字一致：
 * 运行中 block 事件路径用 optionalTextValue（undefined），仅 block.completed 分支
 * 才兜底 "upstream_completed"；后端也只在 block.completed、stream.completed 自动收尾
 * 和 interrupted/failed 强制收尾时写入该字段，运行中快照必然缺失。
 * 终态兜底沿用 "upstream_completed"：interrupted/failed 收尾由后端无条件写入
 * "user_interrupt"/"execution_lost"，不会走到这里。
 * 判定必须基于 status 而非 projection：model.retrying 会把运行中 block 的
 * projection 置为 "intermediate"，据 projection 判定会伪造完成原因。
 */
function blockCompletionReason(value: SnapshotBlock): string | undefined {
  const reason = optionalTextValue(value.completion_reason);
  if (reason !== undefined) return reason;
  return blockStatusValue(value.status) === "running"
    ? undefined
    : "upstream_completed";
}

function toolFromSnapshot(value: SnapshotToolExecution): MessageStreamToolExecution {
  return {
    ui: toolUiFromValue(value.ui),
    tool_execution_id: value.tool_execution_id,
    tool_call_id: value.tool_call_id,
    tool_invocation_id: optionalTextValue(value.tool_invocation_id),
    tool_attempt_id: optionalTextValue(value.tool_attempt_id),
    tool_name: defaultedTextValue(value.tool_name, "tool"),
    status: toolExecutionStatusValue(value.status),
    outcome: toolExecutionOutcomeValue(value.outcome),
    execution_completed_at: optionalTextValue(value.execution_completed_at),
    completion_reason: optionalTextValue(value.completion_reason),
    result: value.result
      ? boundedMessageStreamText(value.result, MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS)
      : value.result,
    error: value.error
      ? boundedMessageStreamText(value.error, MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS)
      : value.error,
    ...lifecycleFromSnapshot(value),
  };
}

function toolCallsFromSnapshot(value: MessageStreamSnapshot["tool_calls"]): Record<string, Record<string, unknown>> {
  const calls: Record<string, Record<string, unknown>> = {};
  for (const item of value) calls[item.tool_call_id] = mergeToolCall(undefined, item);
  return calls;
}

function activeStateFromSnapshot(value: SnapshotActiveState | undefined): MessageStreamActiveState | null {
  if (!value) return null;
  return {
    kind: value.kind,
    phase: value.phase,
    entity_id: value.entity_id,
    carrier_type: value.carrier_type,
    block_id: value.block_id,
    tool_call_id: value.tool_call_id,
    tool_execution_id: value.tool_execution_id,
    tool_invocation_id: value.tool_invocation_id,
    tool_attempt_id: value.tool_attempt_id,
    activity_id: value.activity_id,
    activity_kind: value.activity_kind,
    status: value.status,
    outcome: toolExecutionOutcomeValue(value.outcome),
    last_kind: value.last_kind,
    last_phase: value.last_phase,
    reason: value.reason,
    detail_ref: value.detail_ref,
  };
}

function activityFromSnapshot(value: SnapshotActivity): MessageStreamActivity {
  return {
    activity_id: value.activity_id,
    kind: value.kind,
    parent_activity_id: optionalTextValue(value.parent_activity_id),
    scope_ref: defaultedTextValue(value.scope_ref, "turn"),
    status: activityStatusValue(value.status),
    outcome: optionalTextValue(value.outcome),
    summary: optionalTextValue(value.summary),
    cancellable: value.cancellable ?? false,
    resumable: value.resumable ?? false,
    side_effect_policy: defaultedTextValue(value.side_effect_policy, "unknown"),
    resource_refs: [...value.resource_refs],
    detail: value.detail ? { ...value.detail } : undefined,
    detail_ref: optionalTextValue(value.detail_ref),
    detail_available: value.detail_available ?? false,
    detail_error: optionalTextValue(value.detail_error),
    settled_by_stream_failure: value.settled_by_stream_failure,
    ...lifecycleFromSnapshot(value),
  };
}

function failureFromSnapshot(
  value: MessageStreamSnapshot["failure"] | undefined,
): MessageStreamState["failure"] {
  // 必须与事件路径逐字段一致：message 是失败详情主体，缺失或空串都判定为无效
  // failure（事件路径返回 null）。proto3 string 无 presence，空 message 会在
  // stream.snapshot 控制帧里被省略，透传会伪造 message=undefined 的假 failure。
  return failureFromValue(value);
}

function modelCallsFromSnapshot(value: MessageStreamSnapshot["model_calls"]): Record<string, Record<string, unknown>> {
  const calls: Record<string, Record<string, unknown>> = {};
  for (const item of value) calls[item.model_call_id] = { ...item };
  return calls;
}

function resourceRefsFromSnapshot(value: MessageStreamSnapshot["resource_refs"]): Record<string, Record<string, unknown>> {
  const refs: Record<string, Record<string, unknown>> = {};
  for (const item of value) refs[item.resource_id] = { ...item };
  return refs;
}
