import { ToolUi } from "@backyard/protocol/json/common/v1/tool_ui";
// 消息流状态构造与共享原语：缓存淘汰、生命周期、排序与值归一。
import type {
  MessageStreamActivity,
  MessageStreamBlock,
  MessageStreamEvent,
  MessageStreamLifecycle,
  MessageStreamState,
  MessageStreamToolExecution,
} from "./types";
import type { TurnResponseItem } from "../../types/backend";
import { isRecord } from "../../utils/jsonDisplay";

const MESSAGE_STREAM_PENDING_EVENT_LIMIT = 32;
const MESSAGE_STREAM_PENDING_BYTES = 256 * 1024;

const MESSAGE_STREAM_PROJECTION_BYTES = 2 * 1024 * 1024;
// 归约后的实体不可变。复用未改写分支的估算，避免每个字都重新遍历历史工具参数。
const retainedBytes = new WeakMap<object, number>();
function displayBytes(value: unknown): number {
  if (typeof value === "string") return 24 + 2 * value.length;
  if (value === null || typeof value !== "object") return 16;
  const cached = retainedBytes.get(value);
  if (cached !== undefined) return cached;
  let size = 48;
  if (Array.isArray(value)) {
    for (const child of value) size += 8 + displayBytes(child);
  } else if (isRecord(value)) {
    for (const key of Object.keys(value)) size += 16 + displayBytes(key) + displayBytes(value[key]);
  }
  retainedBytes.set(value, size);
  return size;
}

export function pendingEventsFit(events: MessageStreamEvent[]): boolean {
  return events.length <= MESSAGE_STREAM_PENDING_EVENT_LIMIT && displayBytes(events) <= MESSAGE_STREAM_PENDING_BYTES;
}

export function messageStreamProjectionFits(state: MessageStreamState): boolean {
  return displayBytes(state) - displayBytes(state.pendingEvents) <= MESSAGE_STREAM_PROJECTION_BYTES;
}

const TERMINAL_MESSAGE_STREAM_CACHE_LIMIT = 8;
export const MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS = 256 * 1024;
export const MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS = 64 * 1024;
const MESSAGE_STREAM_TEXT_TRUNCATION_MARKER =
  "\n\n…消息流展示已截断；Turn 完成后可从权威历史详情读取持久化内容…\n\n";

export function boundedMessageStreamText(value: string, maxChars: number): string {
  if (value.length <= maxChars) return value;
  const retainedChars = maxChars - MESSAGE_STREAM_TEXT_TRUNCATION_MARKER.length;
  let head = Math.floor(retainedChars / 2);
  let tail = value.length - (retainedChars - head);
  // UTF-16 切点落在代理对中间时，连同另一半一起省略。
  if (value.charCodeAt(head - 1) >= 0xd800 && value.charCodeAt(head - 1) <= 0xdbff) {
    head++;
    tail++;
  }
  if (value.charCodeAt(tail) >= 0xdc00 && value.charCodeAt(tail) <= 0xdfff) tail++;
  return `${value.slice(0, head)}${MESSAGE_STREAM_TEXT_TRUNCATION_MARKER}${value.slice(tail)}`;
}

export function writeMessageStreamCache(
  streams: Map<string, MessageStreamState>,
  key: string,
  state: MessageStreamState,
): Map<string, MessageStreamState> {
  const next = new Map(streams);
  for (const [existingKey, existing] of next.entries()) {
    if (
      existingKey !== key
      && existing.sessionCacheKey === state.sessionCacheKey
      && existing.threadId === state.threadId
      && existing.turnId === state.turnId
    ) {
      next.delete(existingKey);
    }
  }
  next.delete(key);
  next.set(key, state);

  const terminalKeys = [...next.entries()]
    .filter(([, value]) => isTerminalStatus(value.streamStatus))
    .map(([streamKey]) => streamKey);
  while (terminalKeys.length > TERMINAL_MESSAGE_STREAM_CACHE_LIMIT) {
    const oldestKey = terminalKeys.shift();
    if (oldestKey !== undefined && oldestKey !== key) {
      next.delete(oldestKey);
    }
  }
  return next;
}

export function committedItemAnchor(point: unknown) {
  if (isRecord(point) && typeof point.item_id === "string" && point.item_id
    && typeof point.view_id === "string" && point.view_id
    && typeof point.view_revision === "number" && Number.isSafeInteger(point.view_revision) && point.view_revision >= 0) {
    return {
      item_id: point.item_id, view_id: point.view_id, view_revision: point.view_revision,
      ...(point.carrier_type === "image" ? { carrier_type: point.carrier_type } : {}),
      ...(typeof point.tool_attempt_id === "string" ? { tool_attempt_id: point.tool_attempt_id } : {}),
    };
  }
}

export function committedToolAnchor(call: Record<string, unknown> | undefined, field: "arguments_anchor" | "result_anchor",
  attempt?: string) {
  if (field === "arguments_anchor" && lifecycleSequence(call, "completed_seq") === null) return;
  const anchor = committedItemAnchor(call?.[field]);
  if (attempt && anchor?.tool_attempt_id && anchor.tool_attempt_id !== attempt) return;
  return anchor;
}

export function committedBlockSource(block: Pick<MessageStreamBlock, "block_index" | "model_call_id">,
  point: ReturnType<typeof committedItemAnchor>): TurnResponseItem["source"] | undefined {
  return point && { message_sequence: 0, model_call_id: block.model_call_id ?? undefined,
    content_block_index: block.block_index, item_id: point.item_id,
    fork_point: { view_id: point.view_id, view_revision: point.view_revision } };
}

export function createMessageStreamState(
  sessionId: string,
  turnId: string,
  turnStreamId: string,
  sessionCacheKey: string,
  threadId: string,
): MessageStreamState {
  if (!threadId) throw new Error("消息流状态缺少权威 thread owner");
  return {
    sessionCacheKey,
    workspaceId: null,
    sessionId,
    threadId,
    turnId,
    turnStreamId,
    lastEventSeq: 0,
    streamStatus: "open",
    agentLoopStatus: "running",
    currentModelCallId: null,
    currentAttempt: 0,
    blocks: [],
    toolExecutions: [],
    toolCalls: {},
    interruptState: null,
    failure: null,
    activeState: null,
    activities: [],
    modelCalls: {},
    resourceRefs: {},
    recovery: null,
    pendingEvents: [],
    resumable: true,
    connectionStatus: "connecting",
    protocolError: null,
  };
}

export function findBlock(state: MessageStreamState, blockId: string | null): MessageStreamBlock | undefined {
  return blockId ? state.blocks.find((block) => block.block_id === blockId) : undefined;
}

export function lifecycleFromValue(value: unknown): MessageStreamLifecycle {
  if (!isRecord(value)) return {};
  const lifecycle: MessageStreamLifecycle = {};
  if (isRecord(value.activity_timing) && typeof value.activity_timing.elapsed_ms === "number"
    && Number.isFinite(value.activity_timing.elapsed_ms) && value.activity_timing.elapsed_ms >= 0) {
    lifecycle.activity_timing = {elapsed_ms: value.activity_timing.elapsed_ms};
  }
  const startedSeq = lifecycleSequence(value, "started_seq");
  const lastEventSeq = lifecycleSequence(value, "last_event_seq");
  const completedSeq = lifecycleSequence(value, "completed_seq");
  if (startedSeq !== null) lifecycle.started_seq = startedSeq;
  if (lastEventSeq !== null) lifecycle.last_event_seq = lastEventSeq;
  if (completedSeq !== null) lifecycle.completed_seq = completedSeq;
  const startedAt = stringValue(value.started_at);
  const updatedAt = stringValue(value.updated_at);
  const completedAt = stringValue(value.completed_at);
  if (startedAt) lifecycle.started_at = startedAt;
  if (updatedAt) lifecycle.updated_at = updatedAt;
  if (completedAt) lifecycle.completed_at = completedAt;
  return lifecycle;
}

export function lifecycleSequence(value: unknown, field: string): number | null {
  if (!isRecord(value)) return null;
  const sequence = numberValue(value[field]);
  return sequence !== null && sequence >= 0 ? sequence : null;
}

export function applyLifecycle(
  entity: MessageStreamLifecycle | Record<string, unknown>,
  event: MessageStreamEvent,
  completed = false,
): void {
  const mutableEntity = entity as Record<string, unknown>;
  const eventSeq = event.event_seq;
  if (!Number.isFinite(eventSeq) || eventSeq < 0) return;
  const timestamp = event.emitted_at;
  if (lifecycleSequence(mutableEntity, "started_seq") === null) {
    mutableEntity.started_seq = eventSeq;
    if (timestamp) mutableEntity.started_at = timestamp;
  }
  const lastEventSeq = lifecycleSequence(mutableEntity, "last_event_seq");
  if (lastEventSeq === null || eventSeq >= lastEventSeq) {
    mutableEntity.last_event_seq = eventSeq;
    if (timestamp) mutableEntity.updated_at = timestamp;
  }
  if (completed && lifecycleSequence(mutableEntity, "completed_seq") === null) {
    mutableEntity.completed_seq = eventSeq;
    if (timestamp) mutableEntity.completed_at = timestamp;
  }
}

export function sortBlocks(blocks: readonly MessageStreamBlock[]): MessageStreamBlock[] {
  return sortByLifecycle(blocks, (block) => block.block_index, (block) => block.block_id);
}

export function sortToolExecutions(
  executions: readonly MessageStreamToolExecution[],
): MessageStreamToolExecution[] {
  return sortByLifecycle(executions, () => 0, (execution) => execution.tool_execution_id);
}

export function sortActivities(activities: readonly MessageStreamActivity[]): MessageStreamActivity[] {
  return sortByLifecycle(activities, () => 0, (activity) => activity.activity_id);
}

export function sortedToolCallEntries(
  toolCalls: Record<string, Record<string, unknown>>,
): Array<[string, Record<string, unknown>]> {
  return [...Object.entries(toolCalls)].sort(([leftId, left], [rightId, right]) =>
    compareLifecycleEntities(
      { value: left, fallback: 0, id: leftId },
      { value: right, fallback: 0, id: rightId },
    ));
}

function sortByLifecycle<T>(
  values: readonly T[],
  fallback: (value: T) => number,
  id: (value: T) => string,
): T[] {
  return [...values].sort((left, right) => compareLifecycleEntities(
    { value: left, fallback: fallback(left), id: id(left) },
    { value: right, fallback: fallback(right), id: id(right) },
  ));
}

export function compareLifecycleEntities(
  left: { value: unknown; fallback: number; id: string },
  right: { value: unknown; fallback: number; id: string },
): number {
  const leftSeq = lifecycleSequence(left.value, "started_seq");
  const rightSeq = lifecycleSequence(right.value, "started_seq");
  if (leftSeq !== null && rightSeq !== null && leftSeq !== rightSeq) {
    return leftSeq - rightSeq;
  }
  if (leftSeq !== null && rightSeq === null) return -1;
  if (leftSeq === null && rightSeq !== null) return 1;
  return left.fallback - right.fallback || left.id.localeCompare(right.id);
}

export function isTerminalStatus(status: MessageStreamState["streamStatus"]): boolean {
  return status === "completed" || status === "interrupted" || status === "failed";
}

export function blockStatusValue(value: unknown): MessageStreamBlock["status"] {
  return value === "completed" || value === "failed" || value === "interrupted"
    ? value
    : "running";
}

export function activityStatusValue(value: unknown): MessageStreamActivity["status"] {
  return value === "running"
    || value === "waiting"
    || value === "stopping"
    || value === "completed"
    || value === "failed"
    || value === "unknown"
    ? value
    : "unknown";
}

export function toolExecutionStatusValue(value: unknown): MessageStreamToolExecution["status"] {
  if (value === "failed") return "failed";
  if (value === "completed" || value === "succeeded" || value === "outcome_unknown") {
    return "completed";
  }
  return "running";
}

/** 未识别取值收敛为 undefined：outcome 是结果分类，宁缺勿造。 */
export function toolExecutionOutcomeValue(value: unknown): MessageStreamToolExecution["outcome"] {
  return value === "success"
    || value === "provider_error"
    || value === "execution_lost"
    || value === "outcome_unknown"
    || value === "cancelled"
    ? value
    : undefined;
}

/**
 * 可选文本字段归一：非字符串或空串一律收敛为 undefined，与事件路径既有
 * `stringValue(...) ?? undefined` 语义完全一致，不伪造文案。
 */
export function optionalTextValue(value: unknown): string | undefined {
  return stringValue(value) ?? undefined;
}

/** 带兜底文案的文本字段归一：非字符串或空串收敛为 fallback。 */
export function defaultedTextValue(value: unknown, fallback: string): string {
  return stringValue(value) ?? fallback;
}

/**
 * failure 归一：快照与事件两条链路共用的唯一实现。message 是失败详情的主体，
 * 非字符串或空串一律判定为无效 failure 并收敛为 null；后端 HTTP 快照 DTO 也以
 * `message` 非空为契约，不伪造文案。
 */
export function failureFromValue(value: unknown): MessageStreamState["failure"] {
  if (!isRecord(value)) return null;
  const message = stringValue(value.message);
  if (!message) return null;
  return {
    code: stringValue(value.code) ?? "message_stream_failure",
    message,
    ...(isRecord(value.details) ? { details: value.details } : {}),
    afterInterruptRequested: booleanValue(value.after_interrupt_requested) ?? false,
    resumable: booleanValue(value.resumable) ?? false,
  };
}

// isRecord 统一由 utils/jsonDisplay 提供权威共享实现；此处仅转发，避免第二份同源实现并存。
export { isRecord };

export function stringValue(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

export function numberValue(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function booleanValue(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

/** 事件与快照共用协议解码；调用侧不读取工具声明的字段路径。 */
export function toolUiFromValue(value: unknown): import("../../types/backend").TurnResponseItem["ui"] {
  return isRecord(value) ? ToolUi.fromJSON(value) : undefined;
}
