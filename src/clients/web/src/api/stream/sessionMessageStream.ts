import { defineRealtimeEvent, RealtimeDisconnectedError, RealtimeProtocolError } from "../../../../../shared/realtime.js";
import { validateTranscriptContextNoticesDTO, validateTranscriptPositionDTO, validateTranscriptSettledDTO, validateTranscriptSnapshotReferenceDTO } from "../../../../../shared/sseRuntimeValidators.js";
import { HttpRequestError, isTransientNetworkError, requestJson, unwrapApiData, workspaceHeader } from "../http";
import type { APIResponse } from "../../types/backend";
import type { MessageStreamEvent, MessageStreamEventType } from "../../state/messageStream/index";
import { stringValue } from "../../state/messageStream/state";
import { isRecord } from "../../utils/jsonDisplay";
import { validateHistoryHandoff, validateMessageStreamSnapshotPayload } from "./messageStreamSnapshot";
import { consumeRealtimeSubscription } from "./realtime";

import type { TurnResponseItem } from "../../types/backend";

export type TranscriptContextNotices = {
  turn_id: string;
  turn_stream_id: string;
  event_seq: number;
  projection_epoch: number;
  items: TurnResponseItem[];
};

export type TranscriptHistoryVersion = {
  projection_epoch: number;
  history_view_revision: number;
  active_turn_stream_id: string | null;
  stream_epoch: string | null;
  internal_execution_id?: string | null;
};

export async function streamThreadTranscript(
  port: number,
  owner: { workspaceRequestKey: string | null; sessionId: string; threadId: string },
  options: {
    signal: AbortSignal;
    cursor: () => { turnStreamId: string; streamEpoch: string; afterSeq: number } | null;
    onHistoryVersion: (version: TranscriptHistoryVersion) => void;
    onSettled: (jobId: string, predictionEventId?: string) => void;
    onEvent: (event: MessageStreamEvent, notices?: TranscriptContextNotices) => void;
    onDisconnected: (error: unknown) => void;
  },
): Promise<void> {
  let position: TranscriptHistoryVersion | undefined;
  let pendingNotices: TranscriptContextNotices | undefined;
  await consumeRealtimeSubscription(port, () => {
    pendingNotices = undefined;
    position = undefined;
    const cursor = options.cursor();
    const path = `/api/v1/sessions/${encodeURIComponent(owner.sessionId)}/threads/${encodeURIComponent(owner.threadId)}/transcript/events`;
    const query = cursor ? new URLSearchParams({
      turn_stream_id: cursor.turnStreamId, stream_epoch: cursor.streamEpoch, after_seq: String(cursor.afterSeq),
    }) : null;
    return { path: query ? `${path}?${query}` : path, headers: workspaceHeader(owner.workspaceRequestKey) };
  }, {
    signal: options.signal,
    onDisconnected: options.onDisconnected,
    yieldBetweenEvents: true,
    events: {
      "transcript.history_version": defineRealtimeEvent(data => {
        if (!validateTranscriptPositionDTO(data)) {
          throw new RealtimeProtocolError("Thread 正文历史版本无效");
        }
        const position = data as TranscriptHistoryVersion;
        if (!Number.isSafeInteger(position.projection_epoch) || !Number.isSafeInteger(position.history_view_revision)) {
          throw new RealtimeProtocolError("Thread 正文历史版本越界");
        }
        if ((position.active_turn_stream_id === null) !== (position.stream_epoch === null)) {
          throw new RealtimeProtocolError("Thread 正文流与展示代必须同时存在");
        }
        return position;
      }, next => {
        if (position?.stream_epoch !== next.stream_epoch) pendingNotices = undefined;
        position = next;
        options.onHistoryVersion(next);
      }),
      "transcript.context_notices": defineRealtimeEvent(data => {
        if (!validateTranscriptContextNoticesDTO(data)) throw new RealtimeProtocolError("Thread 上下文标记无效");
        return data as TranscriptContextNotices;
      }, notices => { pendingNotices = notices; }),
      "transcript.settled": defineRealtimeEvent(data => {
        if (!validateTranscriptSettledDTO(data)) throw new RealtimeProtocolError("Thread 调度收敛记录无效");
        return data as { job_id: string; prediction_event_id?: string | null };
      }, data => data.prediction_event_id
        ? options.onSettled(data.job_id, data.prediction_event_id)
        : options.onSettled(data.job_id)),
      "transcript.snapshot_reference": defineRealtimeEvent((data, frame) => {
        const ref = data as { turn_id: string; turn_stream_id: string; stream_epoch: string; event_seq: number; job_id?: string | null };
        if (!validateTranscriptSnapshotReferenceDTO(data) || !Number.isSafeInteger(ref.event_seq)
          || frame.id !== String(ref.event_seq)) throw new RealtimeProtocolError("Thread 正文快照引用无效");
        if (ref.stream_epoch !== position?.stream_epoch || ref.turn_stream_id !== position.active_turn_stream_id) {
          throw new RealtimeDisconnectedError("Thread 正文快照引用已换代");
        }
        return ref;
      }, async (ref, _frame, signal) => {
        const notices = pendingNotices;
        pendingNotices = undefined;
        if (notices && (notices.turn_id !== ref.turn_id || notices.turn_stream_id !== ref.turn_stream_id
          || notices.event_seq !== ref.event_seq)) throw new RealtimeProtocolError("Thread 上下文标记与正文快照引用不一致");
        const query = new URLSearchParams({ thread_id: owner.threadId, turn_stream_id: ref.turn_stream_id, stream_epoch: ref.stream_epoch, transcript: "true" });
        const path = `/api/v1/sessions/${encodeURIComponent(owner.sessionId)}/turns/${encodeURIComponent(ref.turn_id)}/message-stream/snapshot?${query}`;
        let data: Record<string, unknown>;
        try {
          data = unwrapApiData(await requestJson<APIResponse<Record<string, unknown>>>(port, path, {
            headers: workspaceHeader(owner.workspaceRequestKey), signal,
          }));
        } catch (error) {
          if (signal.aborted) return;
          const gone = error instanceof HttpRequestError && error.status === 410 && isRecord(error.detail)
            && error.detail.turn_stream_id === ref.turn_stream_id
            && (error.detail.code === "message_stream_epoch_gone" || error.detail.code === "message_stream_expired");
          if (gone || isTransientNetworkError(error)) {
            throw new RealtimeDisconnectedError("Thread 正文快照已失效或暂不可达，需要重新确认当前流", { cause: error, path });
          }
          throw error;
        }
        if (signal.aborted) return;
        const { session_id, thread_id, turn_id, turn_stream_id, ...payload } = data;
        if (payload.stream_epoch !== ref.stream_epoch) {
          throw new RealtimeDisconnectedError("Thread 正文快照已换代，需要重新定位");
        }
        if (session_id !== owner.sessionId || thread_id !== owner.threadId
          || turn_id !== ref.turn_id || turn_stream_id !== ref.turn_stream_id
          || typeof payload.snapshot_seq !== "number" || payload.snapshot_seq < ref.event_seq) {
          throw new RealtimeProtocolError("Thread 正文快照与已观测的流身份或水位不一致");
        }
        const snapshot = validateMessageStreamSnapshotPayload(payload);
        options.onEvent({
          type: "stream.snapshot", event_id: `snapshot_${ref.turn_stream_id}_${snapshot.snapshot_seq}`,
          session_id, thread_id, turn_id, turn_stream_id, event_seq: snapshot.snapshot_seq,
          job_id: ref.job_id ?? undefined, workspace_id: snapshot.workspace_id, execution_id: snapshot.execution_id, payload: snapshot,
        }, notices);
      }),
      "*": defineRealtimeEvent((data, frame) => {
        const event = validateMessageStreamEvent(data);
        if (event.type === "stream.snapshot" && event.payload.stream_epoch !== position?.stream_epoch) {
          throw new RealtimeDisconnectedError("Thread 正文快照与观察位置的展示代不符");
        }
        if (event.session_id !== owner.sessionId || event.thread_id !== owner.threadId
          || frame.event !== event.type || frame.id !== String(event.event_seq)) {
          throw new RealtimeProtocolError("Thread 正文事件归属或序号与信封不一致");
        }
        return event;
      }, event => {
        const notices = pendingNotices;
        pendingNotices = undefined;
        if (notices && (notices.turn_id !== event.turn_id || notices.turn_stream_id !== event.turn_stream_id || notices.event_seq !== event.event_seq
          || event.type !== "model.started" && event.type !== "stream.snapshot")) {
          throw new RealtimeProtocolError("Thread 上下文标记与正文续点不一致");
        }
        options.onEvent(event, notices);
      }),
    },
  });
}

function validateMessageStreamEvent(value: unknown): MessageStreamEvent {
  if (!isRecord(value)) throw new RealtimeProtocolError("消息流事件必须是对象");
  const eventId = stringValue(value.event_id);
  const sessionId = stringValue(value.session_id);
  const threadId = stringValue(value.thread_id);
  const turnId = stringValue(value.turn_id);
  const streamId = stringValue(value.turn_stream_id);
  const type = stringValue(value.type);
  const eventSeq = value.event_seq;
  if (!eventId || !sessionId || !threadId || !turnId || !streamId || !type || !isMessageStreamEventType(type)) {
    throw new RealtimeProtocolError("消息流事件缺少合法的信封字段");
  }
  if (typeof eventSeq !== "number" || !Number.isSafeInteger(eventSeq) || eventSeq < 0) {
    throw new RealtimeProtocolError("消息流 event_seq 必须是非负整数");
  }
  if (!isRecord(value.payload)) throw new RealtimeProtocolError("消息流 payload 必须是对象");
  for (const field of [
    "model_call_id",
    "block_id",
    "tool_call_id",
    "tool_invocation_id",
    "tool_attempt_id",
    "tool_execution_id",
    "workspace_id",
    "execution_id",
  ] as const) {
    const envelopeValue = value[field];
    const payloadValue = value.payload[field];
    if (envelopeValue !== undefined && envelopeValue !== null && !stringValue(envelopeValue)) {
      throw new RealtimeProtocolError(`消息流 ${field} 信封身份必须是非空字符串`);
    }
    if (payloadValue !== undefined && payloadValue !== null && !stringValue(payloadValue)) {
      throw new RealtimeProtocolError(`消息流 ${field} payload 身份必须是非空字符串`);
    }
    const envelopeId = stringValue(envelopeValue);
    const payloadId = stringValue(payloadValue);
    if (envelopeId && payloadId && envelopeId !== payloadId) {
      throw new RealtimeProtocolError(`消息流 ${field} 信封与 payload 身份不一致`);
    }
  }
  const envelope = {
    event_id: eventId,
    job_id: stringValue(value.job_id) ?? undefined,
    execution_id: stringValue(value.execution_id) ?? undefined,
    session_id: sessionId,
    thread_id: threadId,
    turn_id: turnId,
    turn_stream_id: streamId,
    event_seq: eventSeq,
    history_handoff: validateHistoryHandoff(value.history_handoff, eventSeq),
    emitted_at: stringValue(value.emitted_at) ?? undefined,
    workspace_id: stringValue(value.workspace_id) ?? undefined,
    model_call_id: stringValue(value.model_call_id) ?? undefined,
    block_id: stringValue(value.block_id) ?? undefined,
    tool_execution_id: stringValue(value.tool_execution_id) ?? undefined,
    tool_call_id: stringValue(value.tool_call_id) ?? undefined,
    tool_invocation_id: stringValue(value.tool_invocation_id) ?? undefined,
    tool_attempt_id: stringValue(value.tool_attempt_id) ?? undefined,
  };
  if (type === "stream.snapshot") {
    const snapshot = validateMessageStreamSnapshotPayload(value.payload);
    if (snapshot.snapshot_seq !== eventSeq) {
      throw new RealtimeProtocolError("消息流 snapshot_seq 必须与事件 event_seq 一致");
    }
    return { ...envelope, type, payload: snapshot };
  }
  return { ...envelope, type, payload: value.payload };
}

// 事件类型白名单的唯一运行时清单。逐字对齐 types.ts 的 MessageStreamEventType 联合。
const MESSAGE_STREAM_EVENT_TYPES = [
    "stream.opened",
    "model.started",
    "model.usage",
    "model.completed",
    "model.retrying",
    "model.failed",
    "block.started",
    "block.delta",
    "block.completed",
    "block.items_committed",
    "tool_call",
    "tool_call.delta",
    "tool_call.completed",
    "tool.started",
    "tool.completed",
    "tool.items_committed",
    "activity.started",
    "activity.updated",
    "activity.completed",
    "activity.failed",
    "interrupt.requested",
    "interrupt.rejected",
    "stream.completed",
    "stream.interrupted",
    "stream.failed",
    "stream.snapshot",
] as const satisfies readonly MessageStreamEventType[];

// 双向编译期穷尽守卫：类型别名必须被真正消费，tsc 才会例化它，否则守卫形同虚设。
// 下面一行把它从 "未消费的别名" 变成 "被赋值的常量"，从而在以下任一情况下报错：
// - 联合类型新增成员而白名单未跟上（Exclude 结果非 never，别名为 never，赋值 true 报错）；
// - 白名单漏掉任一联合成员（同理报错）。
// 白名单多出联合之外的成员由上面的 satisfies 拦截。
type MessageStreamEventTypesExhaustive = Exclude<
  MessageStreamEventType,
  (typeof MESSAGE_STREAM_EVENT_TYPES)[number]
> extends never ? true : never;

const MESSAGE_STREAM_EVENT_TYPES_EXHAUSTIVE: MessageStreamEventTypesExhaustive = true;
void MESSAGE_STREAM_EVENT_TYPES_EXHAUSTIVE;

const MESSAGE_STREAM_EVENT_TYPE_SET: ReadonlySet<string> = new Set(MESSAGE_STREAM_EVENT_TYPES);

function isMessageStreamEventType(value: string): value is MessageStreamEventType {
  return MESSAGE_STREAM_EVENT_TYPE_SET.has(value);
}
