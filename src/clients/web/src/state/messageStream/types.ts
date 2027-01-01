// 消息流协议派生类型：事件信封、实体结构、状态结构与连接状态。
import type { TurnResponseItem } from "../../types/backend";
import type { MessageStreamSnapshot } from "../../api/stream/messageStreamSnapshot";

export type MessageStreamEventType =
  | "stream.opened"
  | "model.started"
  | "model.usage"
  | "model.completed"
  | "model.retrying"
  | "model.failed"
  | "block.started"
  | "block.delta"
  | "block.completed"
  | "tool_call"
  | "tool_call.delta"
  | "tool_call.completed"
  | "tool.started"
  | "tool.completed"
  | "tool.items_committed"
  | "block.items_committed"
  | "activity.started"
  | "activity.updated"
  | "activity.completed"
  | "activity.failed"
  | "interrupt.requested"
  | "interrupt.rejected"
  | "stream.completed"
  | "stream.interrupted"
  | "stream.failed"
  | "stream.snapshot";

interface MessageStreamEventEnvelope {
  event_id: string;
  session_id: string;
  thread_id: string;
  turn_id: string;
  turn_stream_id: string;
  event_seq: number;
  history_handoff?: MessageStreamSnapshot["history_handoff"];
  emitted_at?: string;
  workspace_id?: string;
  model_call_id?: string;
  block_id?: string;
  tool_execution_id?: string;
  tool_call_id?: string;
  tool_invocation_id?: string;
  tool_attempt_id?: string;
  job_id?: string;
  execution_id?: string;
}

export interface MessageStreamDataEvent extends MessageStreamEventEnvelope {
  /** 本次真实开始样本在当前页面的接收时刻，不能由快照重建。 */
  receivedAt?: number;
  type: Exclude<MessageStreamEventType, "stream.snapshot">;
  payload: Record<string, unknown>;
}

export interface MessageStreamSnapshotEvent extends MessageStreamEventEnvelope {
  type: "stream.snapshot";
  payload: MessageStreamSnapshot;
}

export type MessageStreamEvent = MessageStreamDataEvent | MessageStreamSnapshotEvent;

export interface MessageStreamLifecycle {
  activity_timing?: TurnResponseItem["activity_timing"];
  started_seq?: number;
  last_event_seq?: number;
  completed_seq?: number;
  started_at?: string;
  updated_at?: string;
  completed_at?: string;
}

export interface MessageStreamBlock extends MessageStreamLifecycle {
  block_id: string;
  model_call_id: string | null;
  block_index: number;
  carrier_type: string;
  status: "running" | "completed" | "failed" | "interrupted";
  text: string;
  items: Record<string, unknown>[];
  redacted: boolean;
  projection: string;
  completion_reason?: string;
  partial?: boolean;
  historySource?: TurnResponseItem["source"];
  pendingAnchor?: TurnResponseItem["source"];
}

export interface MessageStreamToolExecution extends MessageStreamLifecycle {
  sampleReceivedAt?: number;
  ui?: TurnResponseItem["ui"];
  /** 真实完成观察；completed_at 仍是事件镜像发布时间。 */
  execution_completed_at?: string;
  tool_execution_id: string;
  tool_call_id: string;
  tool_invocation_id?: string;
  tool_attempt_id?: string;
  tool_name: string;
  status: "running" | "completed" | "failed";
  outcome?: "success" | "provider_error" | "execution_lost" | "outcome_unknown" | "cancelled";
  completion_reason?: string;
  result?: string;
  error?: string;
}

export interface MessageStreamActivity extends MessageStreamLifecycle {
  activity_id: string;
  kind: string;
  parent_activity_id?: string;
  scope_ref: string;
  status: "running" | "waiting" | "stopping" | "completed" | "failed" | "unknown";
  outcome?: string;
  summary?: string;
  cancellable: boolean;
  resumable: boolean;
  side_effect_policy: string;
  resource_refs: string[];
  detail?: Record<string, unknown>;
  detail_ref?: string;
  detail_available: boolean;
  detail_error?: string;
  settled_by_stream_failure?: boolean;
}

export interface MessageStreamActiveState {
  kind: string;
  phase: string;
  entity_id: string;
  carrier_type?: string;
  block_id?: string;
  tool_call_id?: string;
  tool_invocation_id?: string;
  tool_attempt_id?: string;
  tool_execution_id?: string;
  activity_id?: string;
  activity_kind?: string;
  status: string;
  outcome?: MessageStreamToolExecution["outcome"];
  last_kind?: string;
  last_phase?: string;
  reason?: string;
  detail_ref?: string;
}

export interface MessageStreamState {
  /** 活动流的可重建展示投影，不单独保存来源正文。 */
  contextNotices?: TurnResponseItem[];
  sessionCacheKey: string;
  workspaceId: string | null;
  sessionId: string;
  threadId: string;
  turnId: string;
  turnStreamId: string;
  streamEpoch?: string;
  projectionEpoch?: number;
  /** 仅供绘制的交接窗口，不回放为事件，也不参与活动和计数。 */
  handoffItems?: TurnResponseItem[];
  historyHandoff?: MessageStreamSnapshot["history_handoff"];
  executionId?: string;
  startedAt?: string;
  lastEventSeq: number;
  terminalCommitId?: number | null;
  terminalOutcome?: string | null;
  streamStatus: "open" | "interrupting" | "completed" | "interrupted" | "failed";
  agentLoopStatus: string;
  currentModelCallId: string | null;
  currentAttempt: number;
  blocks: MessageStreamBlock[];
  toolExecutions: MessageStreamToolExecution[];
  toolCalls: Record<string, Record<string, unknown>>;
  interruptState: {
    requestId: string | null;
    status: string;
    reason?: string;
    factConfirmed?: boolean;
  } | null;
  failure: {
    code: string;
    message: string;
    details?: Record<string, unknown>;
    afterInterruptRequested: boolean;
    resumable: boolean;
  } | null;
  activeState: MessageStreamActiveState | null;
  activities: MessageStreamActivity[];
  modelCalls: Record<string, Record<string, unknown>>;
  resourceRefs: Record<string, Record<string, unknown>>;
  recovery: Record<string, unknown> | null;
  pendingEvents: MessageStreamEvent[];
  requiresSnapshot?: boolean;
  resumable: boolean;
  connectionStatus:
    | "connecting"
    | "connected"
    | "disconnected"
    | "gap"
    | "terminal"
    | "retry_exhausted";
  protocolError: string | null;
  /** 原接收入口最近一次已接受事件的单调时刻；不持久化、不逐 Item 记账。 */
  lastEventReceivedAt?: number;
}

/** 当前镜像的轻量展示投影，不保存选择、正文或成员的本地计时基线。 */
export type LiveActivityItem = {
  id: string;
  kind: "tool" | "thinking";
  toolName?: string;
  ui?: TurnResponseItem["ui"];
  startedAt?: string;
  elapsed?: TurnResponseItem["activity_timing"];
  sampleCurrent: boolean;
  receivedAt?: number;
  status?: string;
  modelCall?: string;
  callId?: string;
  groupId?: string;
};
