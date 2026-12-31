import type {
  Activity,
  MessageBlockSnapshot,
  ModelCallSnapshot,
  ResourceRef,
  StreamSnapshot,
  ToolCall,
  ToolExecutionSnapshot,
} from "@backyard/protocol/json/workspace/message/v1/message_stream";
import type { JsonObject } from "@bufbuild/protobuf";
// 复用全前端共享的对象判定权威实现，不在 api 层维护第三份同源 isJsonObject。
import { isRecord } from "../../utils/jsonDisplay";

type WireToolExecutionStatus = "running" | "completed" | "failed";
type WireToolExecutionOutcome = "success" | "provider_error" | "execution_lost" | "outcome_unknown" | "cancelled";
type WireActivityStatus = "running" | "waiting" | "stopping" | "completed" | "failed" | "unknown";
type WireActivityOutcome = "success" | "user_interrupt" | "provider_error" | "execution_lost" | "outcome_unknown";

type WireBlockSnapshot = Omit<Partial<MessageBlockSnapshot>, "block_id" | "history_anchor"> &
  Pick<MessageBlockSnapshot, "block_id"> & { items: JsonObject[];
    history_anchor?: { item_id: string; view_id: string; view_revision: number } };
type WireToolExecutionSnapshot = Omit<Partial<ToolExecutionSnapshot>, "tool_execution_id" | "tool_call_id" | "tool_name" | "status" | "outcome"> &
  Pick<ToolExecutionSnapshot, "tool_execution_id" | "tool_call_id" | "tool_name"> & {
    status: WireToolExecutionStatus;
    outcome?: WireToolExecutionOutcome;
  };
type WireToolCall = Omit<Partial<ToolCall>, "tool_call_id" | "tool_name" | "arguments"> &
  Pick<ToolCall, "tool_call_id" | "tool_name"> & { arguments?: JsonObject };
type WireModelCallSnapshot = Omit<Partial<ModelCallSnapshot>, "model_call_id"> &
  Pick<ModelCallSnapshot, "model_call_id">;
type WireResourceRef = Omit<Partial<ResourceRef>, "resource_id"> &
  Pick<ResourceRef, "resource_id">;
type WireActivity = Omit<Partial<Activity>, "activity_id" | "kind" | "status" | "outcome" | "resource_refs" | "detail"> &
  Pick<Activity, "activity_id" | "kind"> & {
    status: WireActivityStatus;
    outcome?: WireActivityOutcome;
    resource_refs: string[];
    detail?: JsonObject;
  };
type WireStreamSnapshot = Omit<Partial<StreamSnapshot>,
  | "snapshot_seq"
  | "stream_status"
  | "agent_loop_status"
  | "current_attempt"
  | "blocks"
  | "tool_executions"
  | "tool_calls"
  | "model_calls"
  | "activities"
  | "resource_refs"
  | "resumable"
  | "interrupt_request_id"
  | "interrupt_status"
> & {
  snapshot_seq: number;
  stream_status: "open" | "interrupting" | "completed" | "interrupted" | "failed";
  agent_loop_status: string;
  current_attempt: number;
  blocks: WireBlockSnapshot[];
  tool_executions: WireToolExecutionSnapshot[];
  tool_calls: WireToolCall[];
  model_calls: WireModelCallSnapshot[];
  activities: WireActivity[];
  resource_refs: WireResourceRef[];
  resumable: boolean;
};

export type MessageStreamSnapshot = WireStreamSnapshot;

const SNAPSHOT_FIELDS = new Set([
  "workspace_id",
  "snapshot_seq",
  "stream_epoch",
  "history_handoff",
  "terminal_commit_id",
  "terminal_outcome",
  "execution_id",
  "started_at",
  "stream_status",
  "agent_loop_status",
  "current_model_call_id",
  "current_attempt",
  "blocks",
  "tool_executions",
  "failure",
  "resumable",
  "tool_calls",
  "model_calls",
  "activities",
  "resource_refs",
  "active_state",
  "interrupt_state",
  "recovery",
]);

export function validateHistoryHandoff(handoff: unknown, sequence: number): MessageStreamSnapshot["history_handoff"] {
  if (handoff !== undefined && (!isRecord(handoff) || typeof handoff.view_id !== "string" || !handoff.view_id
    || !isNonNegativeInteger(handoff.view_revision) || !isNonNegativeInteger(handoff.snapshot_seq)
    || handoff.snapshot_seq === 0 || handoff.snapshot_seq > sequence
    || !isNonNegativeInteger(handoff.tool_count) || !isNonNegativeInteger(handoff.reasoning_count)
    || !isNonNegativeInteger(handoff.subcall_count) || !isNonNegativeInteger(handoff.item_count))) {
    throw new Error("消息流快照历史交接范围无效");
  }
  return handoff as MessageStreamSnapshot["history_handoff"];
}

export function validateMessageStreamSnapshotPayload(value: unknown): MessageStreamSnapshot {
  if (!isRecord(value)) throw new Error("消息流快照必须是对象");
  for (const field of Object.keys(value)) {
    if (!SNAPSHOT_FIELDS.has(field)) {
      throw new Error(`消息流快照包含未知字段: ${field}`);
    }
  }
  if (typeof value.stream_epoch !== "string" || !value.stream_epoch || value.stream_epoch.length > 64) {
    throw new Error("消息流快照 stream_epoch 无效");
  }
  if (typeof value.agent_loop_status !== "string" || value.agent_loop_status.length === 0) {
    throw new Error("消息流快照 agent_loop_status 必须是非空字符串");
  }
  if (!isStreamStatus(value.stream_status)) {
    throw new Error("消息流快照 stream_status 非法");
  }
  if (!isNonNegativeInteger(value.snapshot_seq) || !isNonNegativeInteger(value.current_attempt)) {
    throw new Error("消息流快照序号字段必须是非负整数");
  }
  validateHistoryHandoff(value.history_handoff, value.snapshot_seq);
  if (typeof value.resumable !== "boolean") throw new Error("消息流快照 resumable 必须是布尔值");
  for (const field of [
    "blocks",
    "tool_calls",
    "tool_executions",
    "model_calls",
    "activities",
    "resource_refs",
  ] as const) {
    if (!Array.isArray(value[field])) throw new Error(`消息流快照 ${field} 必须是数组`);
  }
  if (value.workspace_id !== undefined && typeof value.workspace_id !== "string") {
    throw new Error("消息流快照 workspace_id 必须是字符串");
  }
  return value as unknown as MessageStreamSnapshot;
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

function isStreamStatus(value: unknown): value is MessageStreamSnapshot["stream_status"] {
  return value === "open"
    || value === "interrupting"
    || value === "completed"
    || value === "interrupted"
    || value === "failed";
}
