// 按 event_seq 推进消息流状态，维护实体 upsert 与终态收口。
// 与 snapshotHydration 互为递归：乱序事件需要快照兜底，快照恢复后需要重放缓冲事件。
import {
  finishRunningActivities,
  finishRunningModelCalls,
  interruptingActiveState,
  modelOutputPhase,
  terminalActiveState,
  upsertActivity,
  upsertModelCall,
} from "./activityReducer";
import { applySnapshotState } from "./snapshotHydration";
import {
  MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS,
  pendingEventsFit,
  applyLifecycle,
  blockStatusValue,
  booleanValue,
  boundedMessageStreamText,
  committedBlockSource,
  committedItemAnchor,
  committedToolAnchor,
  defaultedTextValue,
  failureFromValue,
  findBlock,
  isRecord,
  isTerminalStatus,
  lifecycleFromValue,
  numberValue,
  optionalTextValue,
  stringValue,
  toolExecutionOutcomeValue,
  toolExecutionStatusValue,
} from "./state";
import {
  commitToolItems,
  finishRunningToolCalls,
  markRunningToolsUnknown,
  mergeToolCall,
  upsertTool,
  withToolIdentityFallback,
} from "./toolReducer";
import type {
  MessageStreamBlock,
  MessageStreamEvent,
  MessageStreamEventType,
  MessageStreamState,
} from "./types";

export function applyMessageStreamEvent(
  current: MessageStreamState,
  event: MessageStreamEvent,
): MessageStreamState {
  if (current.sessionId !== event.session_id || current.turnId !== event.turn_id
    || current.threadId !== event.thread_id) {
    return {
      ...current,
      connectionStatus: "gap",
      protocolError: "消息流关联键与当前 Turn 不一致",
    };
  }
  if (current.workspaceId && event.workspace_id && current.workspaceId !== event.workspace_id) {
    return {
      ...current,
      connectionStatus: "gap",
      protocolError: "消息流 workspace_id 与当前工作区不一致",
    };
  }
  if (current.turnStreamId && current.turnStreamId !== event.turn_stream_id) {
    return {
      ...current,
      connectionStatus: "gap",
      protocolError: "消息流 turn_stream_id 在同一 Turn 内发生变化",
    };
  }
  // 终态互斥且幂等：completed/interrupted/failed 一旦确定，后续业务事件一律不得
  // 改写 streamStatus、failure 或连接镜像，否则第二个终态会覆盖第一个，乱序或重复
  // 闭合后仅接收原 rollout 允许的 execution_lost 控制修正，引用必须前进。
  const controlCorrection = current.streamStatus === "failed"
    && current.terminalOutcome === "execution_lost"
    && event.type === "stream.interrupted"
    && (event.payload.terminal_outcome === "cancelled" || event.payload.terminal_outcome === "interrupted")
    && typeof current.terminalCommitId === "number"
    && typeof event.payload.terminal_commit_id === "number"
    && event.payload.terminal_commit_id > current.terminalCommitId;
  if (
    isTerminalStatus(current.streamStatus)
    && !controlCorrection
    && event.type !== "interrupt.rejected"
    && event.type !== "stream.snapshot"
  ) {
    return current;
  }
  if (event.type === "stream.snapshot") {
    if (event.payload.snapshot_seq < current.lastEventSeq
      || isTerminalStatus(current.streamStatus) && !isTerminalStatus(event.payload.stream_status)) return current;
    const previous = current.historyHandoff;
    const next = event.payload.history_handoff;
    if (previous && event.payload.snapshot_seq === current.lastEventSeq && (!next
      || next.view_revision < previous.view_revision || next.snapshot_seq < previous.snapshot_seq
      || (next.view_revision === previous.view_revision && next.view_id !== previous.view_id))) return current;
    // 同一水位的历史覆盖推进不重放临时正文或重启计时。缺口重建仍使用完整基线。
    if (current.lastEventSeq > 0 && event.payload.snapshot_seq === current.lastEventSeq && next
      && !current.requiresSnapshot && !current.pendingEvents.length
      && event.payload.stream_status === current.streamStatus && event.payload.execution_id === current.executionId
      && (!previous || next.view_revision > previous.view_revision || next.snapshot_seq > previous.snapshot_seq)) {
      return { ...current, historyHandoff: next, connectionStatus: isTerminalStatus(current.streamStatus) ? "terminal" : "connected",
        protocolError: null };
    }
    return drainPendingEvents(applySnapshotState(current, event.payload, event));
  }
  if (current.requiresSnapshot || event.event_seq <= current.lastEventSeq) return current;

  // 集合与实体由各自的写入点复制；新文本不再复制已结束的工具和模型历史。
  const state = { ...current };
  if (event.event_seq !== state.lastEventSeq + 1) {
    const pendingEvents = state.pendingEvents.filter(
      (pending) => pending.event_id !== event.event_id,
    );
    pendingEvents.push(event);
    pendingEvents.sort((left, right) => left.event_seq - right.event_seq);
    const overflowed = !pendingEventsFit(pendingEvents);
    return {
      ...state,
      connectionStatus: "gap",
      pendingEvents: overflowed ? [] : pendingEvents,
      requiresSnapshot: overflowed,
      protocolError: overflowed
        ? "消息流乱序事件超过接收上限，必须通过 snapshot 恢复"
        : `消息流 event_seq 不连续: expected=${state.lastEventSeq + 1} actual=${event.event_seq}`,
    };
  }

  if (event.type === "stream.completed" || event.type === "stream.interrupted" || event.type === "stream.failed") {
    state.terminalCommitId = typeof event.payload.terminal_commit_id === "number" ? event.payload.terminal_commit_id : null;
    state.terminalOutcome = typeof event.payload.terminal_outcome === "string" ? event.payload.terminal_outcome : null;
  }
  state.lastEventSeq = event.event_seq;
  state.workspaceId = event.workspace_id ?? state.workspaceId;
  state.turnStreamId = event.turn_stream_id;
  state.executionId = event.execution_id ?? state.executionId;
  // 连接镜像同样只由终态决定：上一步放行的 interrupt.rejected 落在已终态的消息流上
  // 时，不得把连接状态重开。
  state.connectionStatus = isTerminalStatus(state.streamStatus) || isTerminalEvent(event.type)
    ? "terminal"
    : "connected";
  state.protocolError = null;
  const payload = event.payload;
  switch (event.type) {
    case "stream.opened":
      state.streamStatus = "open";
      state.startedAt = stringValue(payload.started_at) ?? undefined;
      break;
    case "model.started":
      state.currentModelCallId = stringValue(payload.model_call_id) ?? event.model_call_id ?? null;
      state.currentAttempt = numberValue(payload.attempt) ?? state.currentAttempt;
      state.agentLoopStatus = "model_running";
      state.failure = null;
      upsertModelCall(
        state,
        event.model_call_id && !payload.model_call_id
          ? { ...payload, model_call_id: event.model_call_id }
          : payload,
        "running",
        event,
      );
      state.activeState = {
        kind: "model_output",
        phase: "reasoning",
        entity_id: state.currentModelCallId ?? "",
        status: "running",
      };
      break;
    case "model.usage": {
      const id = stringValue(payload.model_call_id);
      const call = id ? state.modelCalls[id] : undefined;
      if (call) upsertModelCall(state, payload, stringValue(call.status) ?? "running", event);
      break;
    }
    case "model.completed":
      state.agentLoopStatus = "validating";
      upsertModelCall(
        state,
        event.model_call_id && !payload.model_call_id
          ? { ...payload, model_call_id: event.model_call_id }
          : payload,
        "completed",
        event,
      );
      // 后端 model.completed 分支不回写 active_state（store.py:1317-1325），快照侧
      // 因此保留 model.started 的取值；事件侧同样不得发明 validating 阶段。
      break;
    case "model.retrying":
      state.agentLoopStatus = "retrying";
      state.failure = null;
      state.activeState = null;
      state.blocks = state.blocks.map((block) => block.model_call_id === state.currentModelCallId
        ? { ...block, projection: "intermediate" } : block);
      break;
    case "model.failed":
      if (payload.outcome === "interrupted" &&
          (payload.completion_reason === "steer" || payload.completion_reason === "source_changed")) {
        state.agentLoopStatus = "validating";
        state.activeState = null;
      } else {
        state.agentLoopStatus = "failed";
        state.failure = failureFromPayload(payload);
      }
      upsertModelCall(
        state,
        event.model_call_id && !payload.model_call_id
          ? { ...payload, model_call_id: event.model_call_id }
          : payload,
        "failed",
        event,
      );
      break;
    case "block.started":
      {
        const blockPayload = { ...payload };
        if (event.block_id && !blockPayload.block_id) {
          blockPayload.block_id = event.block_id;
        }
        if (event.model_call_id && !blockPayload.model_call_id) {
          blockPayload.model_call_id = event.model_call_id;
        }
        const block = upsertBlock(
          state,
          blockPayload,
          "running",
          event,
        );
        if (block) {
          state.activeState = {
            kind: "model_output",
            phase: modelOutputPhase(block.carrier_type),
            entity_id: block.block_id,
            block_id: block.block_id,
            carrier_type: block.carrier_type,
            status: "running",
          };
        }
      }
      break;
    case "block.delta":
      applyBlockDelta(
        state,
        event.block_id && !payload.block_id
          ? { ...payload, block_id: event.block_id }
          : payload,
        event,
      );
      break;
    case "block.completed": {
      const blockId = stringValue(payload.block_id) ?? event.block_id ?? null;
      const existing = findBlock(state, blockId);
      state.blocks = state.blocks.map((block) => {
        if (block !== existing) return block;
        const completed = { ...block, status: blockStatusValue(payload.status),
          completion_reason: defaultedTextValue(payload.completion_reason, "upstream_completed"),
          partial: booleanValue(payload.partial) ?? false };
        applyLifecycle(completed, event, true);
        if (!completed.pendingAnchor) return completed;
        const { pendingAnchor, ...rest } = completed;
        return { ...rest, text: "", items: [], historySource: pendingAnchor };
      });
      break;
    }
    case "tool_call":
    case "tool_call.delta": {
      const toolCallId = stringValue(payload.tool_call_id) ?? event.tool_call_id;
      if (toolCallId) {
        const toolCallPayload = withToolIdentityFallback(payload, event);
        state.toolCalls = { ...state.toolCalls,
          [toolCallId]: mergeToolCall(state.toolCalls[toolCallId], toolCallPayload) };
        applyLifecycle(state.toolCalls[toolCallId], event);
        // 逐字段对齐后端 tool_call / tool_call.delta 分支：phase 恒为 accumulating，
        // status 取 payload（tool_call.delta 的公共线格式刻意剥离 status，缺失时
        // 按 accumulating 归一），归属身份只取 payload，不额外补信封身份。
        state.activeState = {
          kind: "tool_call",
          phase: "accumulating",
          entity_id: toolCallId,
          tool_call_id: toolCallId,
          tool_invocation_id: stringValue(payload.tool_invocation_id) ?? undefined,
          tool_attempt_id: stringValue(payload.tool_attempt_id) ?? undefined,
          status: stringValue(payload.status) ?? "accumulating",
        };
      }
      break;
    }
    case "block.items_committed": {
      if (!Array.isArray(payload.items)) break;
      const anchors = new Map(payload.items.filter(isRecord).map(item => [item.block_id, item]));
      state.blocks = state.blocks.map(block => {
        const item = anchors.get(block.block_id);
        if (!item
          || item.model_call_id !== block.model_call_id || item.block_index !== block.block_index) return block;
        const historySource = committedBlockSource(block, committedItemAnchor({ ...payload, item_id: item.item_id }));
        if (!historySource) return block;
        return block.status === "running" ? { ...block, pendingAnchor: historySource }
          : { ...block, text: "", items: [], historySource };
      });
      break;
    }
    case "tool.items_committed": {
      commitToolItems(state, payload);
      break;
    }
    case "tool_call.completed": {
      const toolCallId = stringValue(payload.tool_call_id) ?? event.tool_call_id;
      if (toolCallId) {
        const toolCallPayload = withToolIdentityFallback(payload, event);
        state.toolCalls = { ...state.toolCalls,
          [toolCallId]: mergeToolCall(state.toolCalls[toolCallId], { ...toolCallPayload, completed_seq: event.event_seq }) };
        applyLifecycle(state.toolCalls[toolCallId], event, true);
        // 后端 tool_call.completed 用 phase "stopping"，缺省 status "incomplete"；
        // 归属身份同样只取 payload，不额外补信封身份。
        state.activeState = {
          kind: "tool_call",
          phase: "stopping",
          entity_id: toolCallId,
          tool_call_id: toolCallId,
          tool_invocation_id: stringValue(payload.tool_invocation_id) ?? undefined,
          tool_attempt_id: stringValue(payload.tool_attempt_id) ?? undefined,
          status: stringValue(payload.status) ?? "incomplete",
        };
      }
      break;
    }
    case "tool.started":
      {
        // 身份归一只有一处：实体与 active_state 共用同一份补全结果，避免
        // 同一个「payload 缺失时补信封身份」的表达式在前端出现第二份实现。
        const toolPayload = withToolIdentityFallback(payload, event);
        upsertTool(state, toolPayload, "running", event);
        state.agentLoopStatus = "tool_running";
        state.activeState = {
          kind: "tool_execution",
          phase: "running",
          entity_id: stringValue(toolPayload.tool_execution_id) ?? "",
          tool_call_id: stringValue(toolPayload.tool_call_id) ?? undefined,
          tool_invocation_id: stringValue(toolPayload.tool_invocation_id) ?? undefined,
          tool_attempt_id: stringValue(toolPayload.tool_attempt_id) ?? undefined,
          tool_execution_id: stringValue(toolPayload.tool_execution_id) ?? undefined,
          status: "running",
        };
      }
      break;
    case "tool.completed":
      {
        const toolPayload = withToolIdentityFallback(payload, event);
        upsertTool(
          state,
          toolPayload,
          toolExecutionStatusValue(payload.status),
          event,
        );
        // 后端 tool.completed 用 phase "stopping"，并带上执行的三个归属身份。
        state.activeState = {
          kind: "tool_execution",
          phase: "stopping",
          entity_id: stringValue(toolPayload.tool_execution_id) ?? "",
          tool_execution_id: stringValue(toolPayload.tool_execution_id) ?? undefined,
          tool_call_id: stringValue(toolPayload.tool_call_id) ?? undefined,
          tool_invocation_id: stringValue(toolPayload.tool_invocation_id) ?? undefined,
          tool_attempt_id: stringValue(toolPayload.tool_attempt_id) ?? undefined,
          status: toolExecutionStatusValue(payload.status),
          outcome: toolExecutionOutcomeValue(payload.outcome),
        };
      }
      break;
    case "activity.started":
    case "activity.updated":
    case "activity.completed":
    case "activity.failed":
      upsertActivity(state, payload, event);
      break;
    case "interrupt.requested":
      state.streamStatus = "interrupting";
      state.activeState = interruptingActiveState(
        state.activeState,
        stringValue(payload.interrupt_request_id) ?? "",
        optionalTextValue(payload.reason),
      );
      state.interruptState = {
        requestId: stringValue(payload.interrupt_request_id),
        status: "requested",
        reason: optionalTextValue(payload.reason),
        factConfirmed: false,
      };
      break;
    case "interrupt.rejected":
      state.interruptState = {
        requestId: stringValue(payload.interrupt_request_id),
        status: "rejected",
        reason: optionalTextValue(payload.reason),
        factConfirmed: false,
      };
      break;
    case "stream.completed":
      state.interruptState = null;
      state.failure = null;
      state.recovery = null;
      state.streamStatus = "completed";
      state.agentLoopStatus = "completed";
      state.resumable = false;
      state.activeState = terminalActiveState(
        state.activeState,
        state.turnStreamId,
        "completed",
        terminalReason(payload, "completed"),
      );
      break;
    case "stream.interrupted":
      state.failure = null;
      state.recovery = null;
      state.streamStatus = "interrupted";
      state.agentLoopStatus = "interrupted";
      state.resumable = false;
      finishRunningModelCalls(state, event, "user_interrupt");
      finishRunningBlocks(state, "interrupted", event);
      finishRunningToolCalls(state, event, "user_interrupt");
      markRunningToolsUnknown(state, event);
      finishRunningActivities(state, event, "user_interrupt");
      state.interruptState = {
        requestId: stringValue(payload.interrupt_request_id),
        status: "confirmed",
        factConfirmed: true,
      };
      state.activeState = terminalActiveState(
        state.activeState,
        state.turnStreamId,
        "interrupted",
        terminalReason(payload, "interrupted"),
      );
      break;
    case "stream.failed":
      state.streamStatus = "failed";
      state.agentLoopStatus = "failed";
      state.failure = failureFromPayload(payload);
      state.resumable = booleanValue(payload.resumable) ?? false;
      finishRunningModelCalls(state, event, "execution_lost");
      finishRunningBlocks(state, "failed", event);
      finishRunningToolCalls(state, event, "execution_lost");
      markRunningToolsUnknown(state, event);
      finishRunningActivities(state, event, "execution_lost");
      state.activeState = terminalActiveState(
        state.activeState,
        state.turnStreamId,
        "failed",
        terminalReason(payload, "failed"),
      );
      break;
  }
  if (event.history_handoff) {
    state.historyHandoff = event.history_handoff;
    trimCommittedWindow(state);
  }
  if (event.history_handoff || event.type === "model.started") {
    const owners = new Set([...state.blocks.map(block => block.model_call_id),
      ...Object.values(state.toolCalls).map(call => call.model_call_id), state.currentModelCallId]);
    state.modelCalls = Object.fromEntries(Object.entries(state.modelCalls).filter(([id, model]) =>
      model.status === "running" || model.attempt === 1 || owners.has(id)));
  }
  return drainPendingEvents(state);
}

/** 已交接的条目只保留两页定位。仍在运行或尚未核对的 attempt 不参与淘汰。 */
function trimCommittedWindow(state: MessageStreamState): void {
  const history: { seq: number; block?: string; call?: string }[] = [];
  for (const block of state.blocks) {
    if (block.historySource && block.completed_seq) history.push({ seq: block.completed_seq, block: block.block_id });
  }
  const running = new Set(state.activities.filter(a => a.kind === "program.call" && !a.completed_seq).map(a => a.scope_ref));
  for (const tool of state.toolExecutions) {
    const call = state.toolCalls[tool.tool_call_id];
    const attempt = tool.tool_attempt_id ?? tool.tool_execution_id;
    if (!tool.completed_seq || running.has(attempt) || !committedToolAnchor(call, "arguments_anchor")
      || committedToolAnchor(call, "result_anchor", attempt)?.tool_attempt_id !== attempt) continue;
    history.push({ seq: tool.completed_seq, call: tool.tool_call_id });
  }
  if (history.length <= 200) return;
  const expired = history.sort((a, b) => b.seq - a.seq).slice(200);
  const blocks = new Set(expired.flatMap(item => item.block ? [item.block] : []));
  const calls = new Set(expired.flatMap(item => item.call ? [item.call] : []));
  const attempts = new Set(state.toolExecutions.filter(tool => calls.has(tool.tool_call_id))
    .map(tool => tool.tool_attempt_id ?? tool.tool_execution_id));
  state.blocks = state.blocks.filter(block => !blocks.has(block.block_id));
  state.toolCalls = Object.fromEntries(Object.entries(state.toolCalls).filter(([id]) => !calls.has(id)));
  state.toolExecutions = state.toolExecutions.filter(tool => !calls.has(tool.tool_call_id));
  state.activities = state.activities.filter(activity => activity.kind !== "program.call" || !attempts.has(activity.scope_ref));
}

export function drainPendingEvents(state: MessageStreamState): MessageStreamState {
  if (state.pendingEvents.length === 0) return state;
  let next: MessageStreamState = { ...state, pendingEvents: [] };
  for (const pending of [...state.pendingEvents].sort((left, right) => left.event_seq - right.event_seq)) {
    // 缓冲按 event_seq 回放时，终态仍是硬边界：后端拒绝终态后的新业务事件，
    // 因此回放中一旦收口，剩余的更高序号事件在协议上不可达，既不能再应用，
    // 也不能留在 pendingEvents 里假装还有待补齐的缺口。
    if (isTerminalStatus(next.streamStatus)) {
      break;
    }
    if (pending.event_seq === next.lastEventSeq + 1) {
      next = applyMessageStreamEvent(next, pending);
    } else if (pending.event_seq > next.lastEventSeq) {
      next.pendingEvents.push(pending);
    }
  }
  if (next.pendingEvents.length === 0 && next.connectionStatus === "gap") {
    next.connectionStatus = isTerminalStatus(next.streamStatus) ? "terminal" : "connected";
    next.protocolError = null;
  }
  return next;
}

function upsertBlock(
  state: MessageStreamState,
  payload: Record<string, unknown>,
  status: MessageStreamBlock["status"],
  event: MessageStreamEvent,
): MessageStreamBlock | null {
  const blockId = stringValue(payload.block_id);
  if (!blockId) return null;
  const existing = findBlock(state, blockId);
  if (existing) {
    const block = { ...existing, status };
    applyLifecycle(block, event);
    state.blocks = state.blocks.map((item) => item === existing ? block : item);
    return block;
  }
  const block: MessageStreamBlock = {
    block_id: blockId,
    model_call_id: stringValue(payload.model_call_id) ?? event.model_call_id ?? null,
    // Protobuf 缺省值为 0。块序号归属单次模型请求，与其它请求仍在等待交接的块数无关。
    block_index: numberValue(payload.block_index) ?? 0,
    carrier_type: defaultedTextValue(payload.carrier_type, "text"),
    status,
    text: "",
    items: [],
    redacted: booleanValue(payload.redacted) ?? false,
    projection: defaultedTextValue(payload.projection, "streaming"),
    completion_reason: optionalTextValue(payload.completion_reason),
    partial: booleanValue(payload.partial) ?? false,
    ...lifecycleFromValue(payload),
  };
  state.blocks = [...state.blocks, block];
  applyLifecycle(block, event);
  return block;
}

function applyBlockDelta(
  state: MessageStreamState,
  payload: Record<string, unknown>,
  event: MessageStreamEvent,
): void {
  const block = upsertBlock(state, payload, "running", event);
  if (!block) return;
  // block.delta 不改写 active_state：后端 store.py 的 block.delta 分支只调
  // _apply_block_delta，只有 block.started 才写 active_state。若这里覆写，
  // 一条迟到的 block.delta（provider 在同一 model call 内于 on_tool_start 之后
  // 继续吐正文）会把 active_state 从 tool_call/tool_execution 拉回 model_output，
  // 而同一时点的后端快照仍是 tool_call/tool_execution，两条链路给出不同 UI。
  const operation = stringValue(payload.operation) ?? "append";
  if (operation === "append" && typeof payload.text === "string") {
    block.text = boundedMessageStreamText(
      block.text + payload.text,
      MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS,
    );
  }
  if (operation === "redacted" || payload.redacted === true) block.redacted = true;
  if (operation === "item_upsert" || operation === "item_patch") {
    const item = isRecord(payload.item) ? payload.item : null;
    if (!item) return;
    const itemId = stringValue(item.id);
    const index = itemId
      ? block.items.findIndex((existing) => existing.id === itemId)
      : -1;
    block.items = index === -1 ? [...block.items, { ...item }]
      : block.items.map((existing, itemIndex) => itemIndex !== index ? existing
        : operation === "item_patch" ? { ...existing, ...item } : { ...item });
  }
}

function finishRunningBlocks(
  state: MessageStreamState,
  status: "failed" | "interrupted",
  event: MessageStreamEvent,
): void {
  state.blocks = state.blocks.map((block) => {
    if (block.status !== "running") return block;
    const completed = { ...block, status,
      completion_reason: status === "interrupted" ? "user_interrupt" : "execution_lost", partial: true };
    applyLifecycle(completed, event, true);
    return completed;
  });
}

function failureFromPayload(payload: Record<string, unknown>): MessageStreamState["failure"] {
  // 与快照 hydration 共用唯一归一实现，从结构上杜绝两条链路再次分叉。
  return failureFromValue(payload);
}

// 与后端 _set_terminal_active_state 一致：reason 依次取 completion_reason、code，最后落到 status。
function terminalReason(payload: Record<string, unknown>, status: string): string {
  return stringValue(payload.completion_reason) ?? stringValue(payload.code) ?? status;
}

function isTerminalEvent(type: MessageStreamEventType): boolean {
  return type === "stream.completed" || type === "stream.interrupted" || type === "stream.failed";
}
