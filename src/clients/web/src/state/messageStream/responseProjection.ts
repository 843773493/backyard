// 消息流展示投影：把消息流状态折叠成 TurnResponseItem 响应片段。
import type { TurnResponseItem } from "../../types/backend";
import {
  compareLifecycleEntities,
  committedToolAnchor,
  isRecord,
  stringValue,
} from "./state";
import type {
  MessageStreamBlock,
  MessageStreamState,
  MessageStreamToolExecution,
} from "./types";

// reducer 和快照水合只替换参数对象；正文增量无需再次编码历史参数。
// 弱引用随原参数释放，不额外保留历史消息流。
const argumentJson = new WeakMap<object, string>();

function toolArgumentsText(value: unknown): string {
  if (typeof value === "string") return value;
  if (!value) return "";
  if (typeof value !== "object") return JSON.stringify(value);
  const cached = argumentJson.get(value);
  if (cached !== undefined) return cached;
  const text = JSON.stringify(value);
  argumentJson.set(value, text);
  return text;
}

type MessageStreamResponseEntity =
  | {
    kind: "block";
    value: MessageStreamBlock;
    fallback: number;
    id: string;
  }
  | {
    kind: "tool_execution";
    value: MessageStreamToolExecution;
    fallback: number;
    id: string;
  }
  | {
    kind: "tool_call";
    value: Record<string, unknown>;
    fallback: number;
    id: string;
  };

function responseBlockKind(block: MessageStreamBlock): TurnResponseItem["kind"] {
  return block.redacted || block.carrier_type === "redacted_thinking"
    ? "reasoning_encrypted"
    : ["text", "output_text", "refusal"].includes(block.carrier_type)
      ? "text"
      : block.carrier_type === "reasoning_items"
        ? "reasoning_summary"
        : ["reasoning", "reasoning_content", "thinking"].includes(block.carrier_type)
          ? "reasoning" : "content";
}

/**
 * 展示层的工具状态，语义与 state 层 `toolExecutionStatusValue` 有意不同：
 * state 层把 outcome_unknown/provider_error 收敛为 `completed`，以便与后端
 * tool.completed 的归一结果保持一致（那是权威状态事实，不得改）；而展示层
 * 要告诉用户"结果未知/提供方出错，不能当作成功"，故降为 `failed`。
 * 二者不是同一原语，禁止合并趋同。
 */
function toolExecutionDisplayStatus(
  execution: MessageStreamToolExecution,
): "running" | "completed" | "failed" | "cancelled" {
  if (execution.outcome === "cancelled") return "cancelled";
  if (execution.status === "failed") return "failed";
  if (execution.outcome === "outcome_unknown" || execution.outcome === "provider_error") {
    return "failed";
  }
  return execution.status === "completed" ? "completed" : "running";
}

/** 沿原流身份投影已知执行证据，不从完成镜像时间补造真实停止边界。 */
function toolExecutionSummary(state: MessageStreamState, execution: MessageStreamToolExecution): TurnResponseItem["tool_execution"] {
  if (!execution.tool_invocation_id || !execution.tool_attempt_id
    || execution.started_seq === undefined) return undefined;
  return {
    session_id: state.sessionId, thread_id: state.threadId, turn_stream_id: state.turnStreamId,
    tool_invocation_id: execution.tool_invocation_id, tool_attempt_id: execution.tool_attempt_id,
    tool_execution_id: execution.tool_execution_id, status: execution.status, outcome: execution.outcome,
    started_seq: execution.started_seq, started_at: execution.started_at,
    execution_completed_at: execution.execution_completed_at,
  };
}

export function messageStreamToResponseItems(
  state: MessageStreamState,
): TurnResponseItem[] {
  const parts: TurnResponseItem[] = [];
  const executionCallIds = new Set(
    state.toolExecutions.map((execution) => execution.tool_call_id),
  );
  if (executionCallIds.size !== state.toolExecutions.length) throw new Error("同一工具调用存在多个attempt");
  const entities: MessageStreamResponseEntity[] = [
    ...state.blocks.map((block) => ({
      kind: "block" as const,
      value: block,
      fallback: block.block_index,
      id: block.block_id,
    })),
    ...state.toolExecutions.map((execution) => ({
      kind: "tool_execution" as const,
      value: execution,
      fallback: 0,
      id: execution.tool_execution_id,
    })),
    ...Object.entries(state.toolCalls)
      .filter(([toolCallId]) => !executionCallIds.has(toolCallId))
      .map(([id, value]) => ({
        kind: "tool_call" as const,
        value,
        fallback: 0,
        id,
      })),
  ];
  entities.sort((left, right) => compareLifecycleEntities(
    { ...left, value: left.kind === "tool_execution"
      ? { ...left.value, ...state.toolCalls[left.value.tool_call_id] } : left.value },
    { ...right, value: right.kind === "tool_execution"
      ? { ...right.value, ...state.toolCalls[right.value.tool_call_id] } : right.value },
  ));

  // 流中只重排工具槽。完整响应由原消息按 content、tool_calls 两段封存，
  // 此时同一调用的正文也进入排序，避免晚到的说明文字在刷新后跨组。
  const callGroups = new Map<string, { positions: number[]; members: MessageStreamResponseEntity[] }>();
  const declaration = (entity: MessageStreamResponseEntity) => entity.kind === "tool_execution"
    ? state.toolCalls[entity.value.tool_call_id] : entity.kind === "tool_call" ? entity.value : undefined;
  for (const [position, entity] of entities.entries()) {
    const id = entity.kind === "block" ? entity.value.model_call_id : declaration(entity)?.model_call_id;
    if (typeof id !== "string" || entity.kind === "block" && state.modelCalls[id]?.status !== "completed") continue;
    const group = callGroups.get(id) ?? { positions: [], members: [] };
    group.positions.push(position);
    group.members.push(entity);
    callGroups.set(id, group);
  }
  for (const { positions, members } of callGroups.values()) {
    const calls = members.filter(member => member.kind !== "block");
    if (!calls.length) continue;
    if (calls.every(call => typeof declaration(call)?.provider_call_index === "number")) {
      calls.sort((a, b) => Number(declaration(a)?.provider_call_index) - Number(declaration(b)?.provider_call_index));
    }
    const ordered = [...members.filter(member => member.kind === "block"), ...calls];
    positions.forEach((position, index) => { entities[position] = ordered[index]; });
  }

  for (const entity of entities) {
    if (entity.kind === "block") {
      const block = entity.value;
      if (block.projection === "intermediate" || block.projection === "superseded") continue;
      const kind = responseBlockKind(block);
      const structuredText = block.items
        .map((item) => stringValue(item.text) ?? stringValue(item.content) ?? stringValue(item.summary) ?? "")
        .filter(Boolean)
        .join("\n");
      const text = block.redacted ? "" : block.text || structuredText;
      if (block.historySource || text || block.redacted || block.items.length > 0 || kind.startsWith("reasoning") && block.status === "running") {
        parts.push({
          started_at: block.started_at,
          activity_timing: block.activity_timing,
          id: block.block_id,
          kind,
          projection: block.historySource ? "summary" : "streaming",
          ...(block.historySource && !text && !block.items.length ? { bodyEvicted: true } : {}),
          status: block.status === "completed" || block.status === "running"
            ? block.status
            : "failed",
          source: block.historySource ?? {
            message_sequence: 0,
            content_block_index: block.block_index,
            model_call_id: block.model_call_id ?? undefined,
          },
          text,
          content: kind === "content" ? block.items[0] : undefined,
          carrier_type: block.carrier_type,
          completion_reason: block.completion_reason,
          partial: block.partial ?? false,
          // block完成仅表示该块封存，最终回答由权威Turn输出身份确认。
          final: false,
        });
      }
      continue;
    }
    if (entity.kind === "tool_execution") {
      const execution = entity.value;
      const toolCall = state.toolCalls[execution.tool_call_id];
      const argumentsValue = toolCall?.arguments;
      const status = toolExecutionDisplayStatus(execution);
      const outcomeUnknown = execution.outcome === "outcome_unknown";
      const tool_execution = toolExecutionSummary(state, execution);
      const attempt = execution.tool_attempt_id ?? execution.tool_execution_id;
      const resultAnchor = committedToolAnchor(toolCall, "result_anchor", attempt);
      parts.push({
        id: execution.tool_call_id,
        kind: "tool_call",
        projection: inputProjection(toolCall),
        status,
        source: toolItemSource(toolCall, "arguments_anchor"),
        text: "",
        tool_call_id: execution.tool_call_id,
        tool_name: execution.tool_name,
        ui: execution.ui,
        activity_timing: execution.status === "running" || execution.execution_completed_at ? execution.activity_timing : undefined,
        tool_execution,
        arguments: toolArgumentsText(argumentsValue),
        outcome_unknown: outcomeUnknown,
        completion_reason: execution.completion_reason,
        final: status === "completed",
      });
      if (
        execution.result
        || execution.error
        || execution.status === "completed"
        || execution.status === "failed"
      ) {
        parts.push({
          id: `${execution.tool_call_id}:result`,
          kind: "tool_result",
          projection: resultAnchor ? "summary" : "streaming",
          ui: execution.ui,
          status,
          source: toolItemSource(toolCall, "result_anchor", attempt),
          carrier_type: resultAnchor?.carrier_type,
          text: execution.result ?? execution.error ?? "",
          result: execution.result ?? execution.error ?? "",
          tool_call_id: execution.tool_call_id,
          tool_name: execution.tool_name,
          tool_execution,
          outcome_unknown: outcomeUnknown,
          completion_reason: execution.completion_reason,
          final: status === "completed",
        });
      }
      continue;
    }
    const toolCallId = entity.id;
    const toolCall = entity.value;
    const callStatus = stringValue(toolCall.status);
    const argumentsValue = toolCall.arguments;
    parts.push({
      id: toolCallId,
      kind: "tool_call",
      projection: inputProjection(toolCall),
      status: callStatus === "cancelled" ? "cancelled"
        : callStatus === "incomplete" ? "failed"
          : toolCall.adopted === true ? "pending" : "running",
      source: toolItemSource(toolCall, "arguments_anchor"),
      text: "",
      tool_call_id: toolCallId,
      tool_name: stringValue(toolCall.tool_name) ?? "tool",
      arguments: typeof argumentsValue === "string" || isRecord(argumentsValue)
        ? toolArgumentsText(argumentsValue)
        : "",
      outcome_unknown: false,
      final: callStatus === "cancelled" || callStatus === "incomplete",
    });
  }
  return parts;
}

function inputProjection(call: Record<string, unknown> | undefined) {
  return committedToolAnchor(call, "arguments_anchor") ? "summary" : "streaming";
}

function toolItemSource(toolCall: Record<string, unknown> | undefined, field: "arguments_anchor" | "result_anchor",
  attempt?: string): TurnResponseItem["source"] {
  const anchor = committedToolAnchor(toolCall, field, attempt);
  const part = { message_sequence: 0, model_call_id: stringValue(toolCall?.model_call_id) ?? undefined };
  return anchor
    ? { ...part, item_id: anchor.item_id, fork_point: { view_id: anchor.view_id, view_revision: anchor.view_revision } }
    : part;
}

/** 活动轻摘要与正文窗口分离，直接读取同一个实体镜像。 */
export function messageStreamActivityItems(stream: MessageStreamState): import("./types").LiveActivityItem[] {
  return [
    ...stream.toolExecutions.filter(item => item.status === "running" && !item.execution_completed_at)
      .map(item => ({
        id: item.tool_attempt_id ?? item.tool_execution_id, kind: "tool" as const,
        toolName: item.tool_name, ui: item.ui, startedAt: item.started_at, elapsed: item.activity_timing,
        sampleCurrent: item.sampleReceivedAt !== undefined,
        receivedAt: item.sampleReceivedAt,
        modelCall: typeof stream.toolCalls[item.tool_call_id]?.model_call_id === "string"
          ? String(stream.toolCalls[item.tool_call_id].model_call_id) : undefined,
        callId: item.tool_call_id,
      })),
    ...stream.blocks.filter(item => item.status === "running" && item.projection !== "intermediate"
      && item.projection !== "superseded"
      && ["reasoning", "reasoning_content", "reasoning_items", "thinking", "redacted_thinking"].includes(item.carrier_type))
      .map(item => ({
        id: item.block_id, kind: "thinking" as const, startedAt: item.started_at,
        elapsed: item.activity_timing, sampleCurrent: item.last_event_seq === stream.lastEventSeq,
        receivedAt: item.last_event_seq === stream.lastEventSeq ? stream.lastEventReceivedAt : undefined,
        modelCall: item.model_call_id ?? undefined,
      })),
  ];
}
