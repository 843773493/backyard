// 工具事件归约：ToolCall 参数累积、ToolExecution upsert 与执行终态收口。
// 由 eventReducer 的事件 switch 调用，保持纯函数、不持有独立状态。
import {
  MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS,
  applyLifecycle,
  boundedMessageStreamText,
  committedItemAnchor,
  committedToolAnchor,
  defaultedTextValue,
  isRecord,
  lifecycleFromValue,
  toolUiFromValue,
  optionalTextValue,
  stringValue,
  toolExecutionOutcomeValue,
} from "./state";
import type {
  MessageStreamEvent,
  MessageStreamState,
  MessageStreamToolExecution,
} from "./types";

/** 与正文快照一致：已有权威定位的已结束结果可按需读取。 */
export function releaseToolResult(execution: MessageStreamToolExecution,
  anchor: ReturnType<typeof committedToolAnchor>): MessageStreamToolExecution {
  if (!anchor || (anchor.tool_attempt_id && anchor.tool_attempt_id !== (execution.tool_attempt_id ?? execution.tool_execution_id))
    || execution.status === "running"
    || (execution.result === undefined && execution.error === undefined)) return execution;
  const { result: _result, error: _error, ...metadata } = execution;
  return metadata;
}

export function commitToolItems(state: MessageStreamState, payload: Record<string, unknown>): void {
  if (!Array.isArray(payload.items)) return;
  const calls = { ...state.toolCalls };
  const committedResults = new Set<string>();
  for (const item of payload.items) {
    if (!isRecord(item) || typeof item.tool_call_id !== "string") continue;
    const call = calls[item.tool_call_id];
    const anchor = committedItemAnchor({ ...payload, ...item });
    if (!call || !anchor) continue;
    if (item.is_result) {
      calls[item.tool_call_id] = { ...call, result_anchor: anchor };
      committedResults.add(item.tool_call_id);
    } else {
      calls[item.tool_call_id] = mergeToolCall(call, { arguments_anchor: anchor });
    }
  }
  state.toolCalls = calls;
  if (committedResults.size) state.toolExecutions = state.toolExecutions.map(execution =>
    committedResults.has(execution.tool_call_id)
      ? releaseToolResult(execution, committedToolAnchor(calls[execution.tool_call_id], "result_anchor")) : execution);
}

export function upsertTool(
  state: MessageStreamState,
  payload: Record<string, unknown>,
  status: MessageStreamToolExecution["status"],
  event: MessageStreamEvent,
): void {
  const executionId = stringValue(payload.tool_execution_id);
  if (!executionId) throw new Error("工具执行事件缺少 tool_execution_id");
  const existingExecution = state.toolExecutions.find(
    (tool) => tool.tool_execution_id === executionId,
  );
  const execution = { ...existingExecution, ...toolFromPayload(payload, status, executionId) };
  execution.ui ??= existingExecution?.ui;
  if (event.type === "tool.started" && execution.activity_timing) execution.sampleReceivedAt = event.receivedAt;
  if (status !== "running") {
    delete execution.sampleReceivedAt;
    if (!execution.execution_completed_at) delete execution.activity_timing;
  }
  applyLifecycle(execution, event, status !== "running");
  // 工具开始是源端观察；信封时间只记录镜像发布，不补造执行边界。
  execution.started_at = stringValue(payload.started_at) ?? existingExecution?.started_at;
  const updated = releaseToolResult(execution, committedToolAnchor(state.toolCalls[execution.tool_call_id], "result_anchor"));
  state.toolExecutions = existingExecution
    ? state.toolExecutions.map((item) => item === existingExecution ? updated : item)
    : [...state.toolExecutions, updated];
}

export function withToolIdentityFallback(
  payload: Record<string, unknown>,
  event: MessageStreamEvent,
): Record<string, unknown> {
  const identityFields = [
    "model_call_id",
    "tool_execution_id",
    "tool_call_id",
    "tool_invocation_id",
    "tool_attempt_id",
  ] as const;
  const fallback = { ...payload };
  for (const field of identityFields) {
    if (!fallback[field] && event[field]) fallback[field] = event[field];
  }
  return fallback;
}

export function markRunningToolsUnknown(
  state: MessageStreamState,
  event: MessageStreamEvent,
): void {
  state.toolExecutions = state.toolExecutions.map((execution) => {
    if (execution.status !== "running") return execution;
    const completed: MessageStreamToolExecution = { ...execution, status: "completed",
      outcome: "outcome_unknown", completion_reason: "execution_lost" };
    applyLifecycle(completed, event, true);
    return completed;
  });
}

export function finishRunningToolCalls(
  state: MessageStreamState,
  event: MessageStreamEvent,
  reason: "user_interrupt" | "execution_lost",
): void {
  state.toolCalls = Object.fromEntries(Object.entries(state.toolCalls).map(([id, toolCall]) => {
    const status = stringValue(toolCall.status);
    if (status !== "accumulating" && status !== "streaming" && status !== "running") return [id, toolCall];
    const completed = { ...toolCall,
      status: reason === "user_interrupt" && toolCall.arguments_complete === true ? "cancelled" : "incomplete",
      completion_reason: reason };
    applyLifecycle(completed, event, true);
    return [id, completed];
  }));
}

function toolFromPayload(
  payload: Record<string, unknown>,
  status: MessageStreamToolExecution["status"],
  executionId: string,
): MessageStreamToolExecution {
  const toolCallId = stringValue(payload.tool_call_id);
  if (!toolCallId) throw new Error("工具执行事件缺少 tool_call_id");
  return {
    ui: toolUiFromValue(payload.ui),
    tool_execution_id: executionId,
    tool_call_id: toolCallId,
    tool_invocation_id: optionalTextValue(payload.tool_invocation_id),
    tool_attempt_id: optionalTextValue(payload.tool_attempt_id),
    tool_name: defaultedTextValue(payload.tool_name, "tool"),
    status,
    outcome: toolExecutionOutcomeValue(payload.outcome),
    execution_completed_at: optionalTextValue(payload.execution_completed_at),
    completion_reason: optionalTextValue(payload.completion_reason),
    result: typeof payload.result === "string"
      ? boundedMessageStreamText(payload.result, MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS)
      : undefined,
    error: typeof payload.error === "string"
      ? boundedMessageStreamText(payload.error, MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS)
      : undefined,
    ...lifecycleFromValue(payload),
  };
}

export function mergeToolCall(
  previous: Record<string, unknown> | undefined,
  incoming: Record<string, unknown>,
): Record<string, unknown> {
  const { arguments_delta: argumentsDelta, ...fields } = incoming;
  const merged = { ...previous, ...fields };
  if (typeof argumentsDelta === "string" && incoming.arguments === undefined) {
    const raw = isRecord(previous?.arguments) && typeof previous.arguments.raw === "string"
      ? previous.arguments.raw : "";
    merged.arguments = { raw: raw + argumentsDelta };
  }
  if (previous && stringValue(previous.tool_name) && !stringValue(incoming.tool_name)) {
    merged.tool_name = previous.tool_name;
  }
  if (previous && incoming.arguments_complete !== true
    && hasArguments(previous.arguments) && !hasArguments(merged.arguments)) {
    merged.arguments = previous.arguments;
  }
  if (committedToolAnchor(merged, "arguments_anchor")) {
    delete merged.arguments;
    delete merged.argumentsTruncated;
    return merged;
  }
  // 完整替换可以结束截断状态。仅收到闭合信号时，已省略的原文仍然不可用。
  if (incoming.arguments !== undefined && merged.arguments === incoming.arguments) delete merged.argumentsTruncated;
  const args = merged.arguments;
  if (isRecord(args) && typeof args.raw === "string" && Object.keys(args).length === 1
    && args.raw.length > MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS) {
    merged.arguments = { raw: boundedMessageStreamText(args.raw, MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS) };
    merged.argumentsTruncated = true;
  }
  if (merged.argumentsTruncated) merged.arguments_complete = false;
  return merged;
}

function hasArguments(value: unknown): boolean {
  if (typeof value === "string") return value.length > 0;
  return isRecord(value) ? Object.keys(value).length > 0 : value != null;
}
