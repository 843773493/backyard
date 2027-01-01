import { sharedObservation } from "./stream/sharedObservation";
import type {
  APIResponse,
  Job,
  ToolApproval,
  ToolApprovalSubmitRequest,
  ToolApprovalCommand,
  ThreadExecutionControlDTO,
} from "../types/backend";
import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import { browserUuid } from "../utils/browserUuid";
import type { PendingRequestList } from '../types/backend';
import { requestConnection } from "./gateway/connectionDirectory";
import { consumeRealtimeSubscription, observationFailure, type ObservationFailure } from './stream/realtime';
import { RealtimeProtocolError, defineRealtimeEvent, type RealtimeFrame } from "../../../../shared/realtime.js";
import { validateThreadExecutionControlDTO, validatePendingRequestListDTO } from '../../../../shared/sseRuntimeValidators.js';

const AGENT_STATE_TIMEOUT_MS = 10000;

interface ExecutionObserver {
  failure?: (issue?: ObservationFailure) => void;
  control?: (snapshot: ThreadExecutionControlDTO) => void;
  pending?: (snapshot: PendingRequestList) => void;
  disconnected?: () => void;
}

const observeExecution = sharedObservation<ExecutionObserver, {
  control?: ThreadExecutionControlDTO; pending?: PendingRequestList; failure?: ObservationFailure;
}>(() => ({}), (state, listener) => {
  if (state.failure) listener.failure?.(state.failure);
  if (state.control) listener.control?.(state.control);
  if (state.pending) listener.pending?.(state.pending);
});

/** 同一 Thread 的控制与队列消费者共享一个逻辑订阅；每个视图独立释放。 */
export function observeThreadExecution(port: number, workspaceId: string, sessionId: string, threadId: string,
  callbacks: ExecutionObserver, signal: AbortSignal): Promise<void> {
  const key = JSON.stringify([port, workspaceId, sessionId, threadId]);
  const headers = workspaceHeader(workspaceId);
  const target = requestConnection(new Headers(headers));
  return observeExecution(key, callbacks, signal, async (sourceSignal, state, notify) => {
    const invalidate = () => {
      state.control = state.pending = undefined;
      notify(observer => observer.disconnected?.());
    };
    const report = (issue?: ObservationFailure) => {
      state.failure = issue;
      notify(observer => observer.failure?.(issue));
    };
    const confirm = () => {
      if (state.failure && state.control && state.pending) report();
    };
    const decode = (data: unknown, frame: RealtimeFrame) => {
      const value = data;
      const valid = frame.event === 'control' ? validateThreadExecutionControlDTO(value)
        : validatePendingRequestListDTO(value);
      if (!valid) throw new RealtimeProtocolError('Thread 执行事件不符合公开合同');
      const owner = value as { session_id: string; thread_id: string };
      if (owner.session_id !== sessionId || owner.thread_id !== threadId) throw new RealtimeProtocolError('Thread 执行事件归属不匹配');
      return value;
    };
    const query = new URLSearchParams({ session_id: sessionId, thread_id: threadId });
    const observe = () => consumeRealtimeSubscription(port, () => ({ path: `/api/v1/jobs/control/events?${query}`, headers }), {
      signal: sourceSignal, onDisconnected: invalidate, events: {
        control: defineRealtimeEvent(decode, value => {
          const control = state.control = value as ThreadExecutionControlDTO;
          notify(observer => observer.control?.(control));
          confirm();
        }),
        pending: defineRealtimeEvent(decode, value => {
          const pending = state.pending = value as PendingRequestList;
          notify(observer => observer.pending?.(pending));
          confirm();
        }),
      },
    });
    while (!sourceSignal.aborted) {
      try { return await observe(); }
      catch (error) {
        if (sourceSignal.aborted) return;
        invalidate();
        // 传输已停止。只接受一次显式唤醒，原控制和队列消费者继续共享同一观察。
        await new Promise<void>(resolve => {
          const finish = () => { sourceSignal.removeEventListener("abort", finish); resolve(); };
          const failure = observationFailure(error, () => {
            if (sourceSignal.aborted || state.failure !== failure) return;
            report({ ...failure, retry: undefined, recovering: true });
            finish();
          });
          sourceSignal.addEventListener("abort", finish, { once: true });
          report(failure);
        });
      }
    }
  }, target ? { port, target } : undefined);
}

export type ExecutionControlAction = "pause" | "resume" | "interrupt" | "stop";

export async function getThreadExecutionControl(
  port: number, workspaceId: string, sessionId: string, threadId: string, signal?: AbortSignal,
): Promise<ThreadExecutionControlDTO> {
  return requestThreadExecutionControl(port, workspaceId, sessionId, threadId, { signal });
}

export async function controlThreadExecution(
  port: number, workspaceId: string, snapshot: ThreadExecutionControlDTO,
  action: ExecutionControlAction, signal?: AbortSignal,
): Promise<ThreadExecutionControlDTO> {
  return requestThreadExecutionControl(port, workspaceId, snapshot.session_id, snapshot.thread_id, {
    method: "POST", signal,
    body: JSON.stringify(action === "pause" || action === "interrupt"
      ? { action, operation_id: browserUuid().replaceAll("-", "") }
      : { action, expected_execution_id: snapshot.execution_id,
          ...(action === "resume" ? { expected_pause_id: snapshot.pause_id } : {}) }),
  });
}

async function requestThreadExecutionControl(
  port: number, workspaceId: string, sessionId: string, threadId: string,
  options: { method?: string; body?: string; signal?: AbortSignal },
): Promise<ThreadExecutionControlDTO> {
  const query = new URLSearchParams({ session_id: sessionId, thread_id: threadId });
  const result = unwrapApiData(await requestJson<APIResponse<ThreadExecutionControlDTO>>(
    port, `/api/v1/jobs/control?${query}`, {
      ...options, headers: workspaceHeader(workspaceId), timeoutMs: AGENT_STATE_TIMEOUT_MS,
    },
  ));
  if (result.session_id !== sessionId || result.thread_id !== threadId) {
    throw new Error(`执行控制响应归属不匹配: ${sessionId}/${threadId}`);
  }
  return result;
}

export async function getThreadToolApprovals(
  port: number, workspaceId: string | null | undefined, sessionId: string, threadId: string, signal?: AbortSignal,
): Promise<ToolApproval[]> {
  const query = new URLSearchParams({ session_id: sessionId, thread_id: threadId });
  return unwrapApiData(await requestJson<APIResponse<ToolApproval[]>>(port, `/api/v1/jobs/tool-approvals?${query}`, {
    headers: workspaceHeader(workspaceId), signal, timeoutMs: AGENT_STATE_TIMEOUT_MS,
  }));
}

export async function submitToolApprovals(
  port: number, workspaceId: string | null | undefined, jobId: string, payload: ToolApprovalSubmitRequest,
): Promise<ToolApprovalCommand> {
  return unwrapApiData(await requestJson<APIResponse<ToolApprovalCommand>>(port, `/api/v1/jobs/${encodeURIComponent(jobId)}/approvals`, {
    method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload),
    timeoutMs: AGENT_STATE_TIMEOUT_MS,
  }));
}

export async function getJob(
  port: number,
  jobId: string,
  workspaceId?: string | null,
): Promise<Job> {
  return unwrapApiData(
    await requestJson<APIResponse<Job>>(
      port,
      `/api/v1/jobs/${encodeURIComponent(jobId)}`,
      {
        headers: workspaceHeader(workspaceId),
        timeoutMs: AGENT_STATE_TIMEOUT_MS,
      },
    ),
  );
}
