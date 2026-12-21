import type {
  APIResponse,
  Job,
  ToolApproval,
  ToolApprovalSubmitRequest,
  ToolApprovalCommand,
  ThreadExecutionControlDTO,
} from "../types/backend";
import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import type { PendingRequestList } from '../types/backend';
import { consumeRealtimeSubscription } from './stream/realtime';
import { defineRealtimeEvent, type RealtimeFrame } from "../../../../shared/realtime.js";
import { validateThreadExecutionControlDTO, validatePendingRequestListDTO } from '../../../../shared/sseRuntimeValidators.js';
import { validateExecutionSteerReceiptDTO } from '../../../../shared/sseRuntimeValidators.js';
import type { ExecutionSteerReceiptDTO } from "../types/protocol_generated/backyard/workspace/v2/public";

const AGENT_STATE_TIMEOUT_MS = 10000;

interface ExecutionObserver {
  control?: (snapshot: ThreadExecutionControlDTO) => void;
  pending?: (snapshot: PendingRequestList) => void;
  steer?: (receipt: ExecutionSteerReceiptDTO) => void;
  disconnected?: () => void;
  finish: (error?: unknown) => void;
}
interface ExecutionObservation {
  controller: AbortController;
  observers: Set<ExecutionObserver>;
  control?: ThreadExecutionControlDTO;
  pending?: PendingRequestList;
}
const observations = new Map<string, ExecutionObservation>();

/** 同一 Thread 的控制与队列消费者共享一个逻辑订阅；每个视图独立释放。 */
export function observeThreadExecution(port: number, workspaceId: string, sessionId: string, threadId: string,
  callbacks: Pick<ExecutionObserver, 'control' | 'pending' | 'steer' | 'disconnected'>, signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.resolve();
  const key = JSON.stringify([port, workspaceId, sessionId, threadId]);
  let source = observations.get(key);
  const start = !source;
  if (!source) {
    source = { controller: new AbortController(), observers: new Set() };
    observations.set(key, source);
  }
  const current = source;
  return new Promise<void>((resolve, reject) => {
    const listener: ExecutionObserver = { ...callbacks, finish: error => {
      if (!current.observers.delete(listener)) return;
      signal.removeEventListener('abort', abort);
      if (!current.observers.size) {
        current.controller.abort();
        if (observations.get(key) === current) observations.delete(key);
      }
      error === undefined ? resolve() : reject(error);
    } };
    const abort = () => listener.finish();
    current.observers.add(listener);
    signal.addEventListener('abort', abort, { once: true });
    try {
      if (current.control) callbacks.control?.(current.control);
      if (current.pending) callbacks.pending?.(current.pending);
    } catch (error) { listener.finish(error); }
    if (start) {
      const decode = (data: unknown, frame: RealtimeFrame) => {
        const value = data;
        const valid = frame.event === 'control' ? validateThreadExecutionControlDTO(value)
          : frame.event === 'steer' ? validateExecutionSteerReceiptDTO(value) : validatePendingRequestListDTO(value);
        if (!valid) throw new Error('Thread 执行事件不符合公开合同');
        const owner = value as { session_id: string; thread_id: string };
        if (owner.session_id !== sessionId || owner.thread_id !== threadId) throw new Error('Thread 执行事件归属不匹配');
        return value;
      };
      const publish = (kind: 'control' | 'pending', value: unknown) => {
        if (kind === 'control') current.control = value as ThreadExecutionControlDTO;
        else current.pending = value as PendingRequestList;
        for (const observer of [...current.observers]) {
          try {
            if (kind === 'control') observer.control?.(current.control!);
            else observer.pending?.(current.pending!);
          } catch (error) { observer.finish(error); }
        }
      };
      const query = new URLSearchParams({ session_id: sessionId, thread_id: threadId });
      void consumeRealtimeSubscription(port, () => ({ path: `/api/v1/jobs/control/events?${query}`, headers: workspaceHeader(workspaceId) }), {
        signal: current.controller.signal, onDisconnected: () => {
          current.control = undefined;
          current.pending = undefined;
          for (const observer of current.observers) observer.disconnected?.();
        }, events: {
          control: defineRealtimeEvent(decode, value => publish('control', value)),
          pending: defineRealtimeEvent(decode, value => publish('pending', value)),
          steer: defineRealtimeEvent(decode, value => {
            for (const observer of [...current.observers]) {
              try { observer.steer?.(value as ExecutionSteerReceiptDTO); }
              catch (error) { observer.finish(error); }
            }
          }),
        },
      }).then(() => {
        const error = current.controller.signal.aborted ? undefined : new Error('Thread 执行观察流已结束');
        for (const observer of [...current.observers]) observer.finish(error);
      }, error => { for (const observer of [...current.observers]) observer.finish(error); });
    }
  });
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
    body: JSON.stringify({ action, expected_execution_id: snapshot.execution_id }),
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
