import type { APIResponse, SessionGoalSnapshotDTO } from "../types/backend";
import type { PersistentTaskChangedDTO, PersistentTaskConfigurationDTO, PersistentTaskDTO, PersistentTaskListDTO, PersistentTaskRunDTO, PersistentTaskRunSummaryDTO, PersistentTaskRunListDTO, PersistentTaskRunDetailDTO, TaskRuntimeStatusDTO, TaskThreadTargetDTO } from "@backyard/protocol/json/workspace/v2/public";
import { validatePersistentTaskChangedDTO, validatePersistentTaskListDTO } from "../../../../shared/sseRuntimeValidators.js";
import {  defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { consumeRealtimeSubscription } from "./stream/realtime";
import { sharedObservation } from "./stream/sharedObservation";
import { parseSessionGoal, parseSessionGoalSnapshot } from "../protocol/sessionGoal";
import { validateSseError } from "../sse/sseRuntimeSchemas";
import { gatewayWorkspaceRequestHeaders, requestJson, unwrapApiData } from "./http";
import { workspaceRequestKey, type GatewayWorkspaceRequestTarget } from "./workspaceIdentity";

export type { PersistentTaskChangedDTO, PersistentTaskConfigurationDTO, PersistentTaskDTO, PersistentTaskRunDTO, PersistentTaskRunSummaryDTO, PersistentTaskRunListDTO, PersistentTaskRunDetailDTO, TaskRuntimeStatusDTO, TaskThreadTargetDTO };
export type PersistentTaskSnapshot = Omit<PersistentTaskListDTO, "session_goal"> & { runtime: TaskRuntimeStatusDTO; session_goal?: SessionGoalSnapshotDTO | null };
export type TaskObservation = { snapshot: PersistentTaskSnapshot } | { changed: PersistentTaskChangedDTO };
export type TaskControl = "pause" | "resume" | "terminate" | "archive" | "keep_visible";
export type TaskCatalogPage = { before?: string; lifecycle?: string; kind?: string };
const root = "/api/v1/persistent-tasks";

function snapshot(value: unknown, sessionId?: string): PersistentTaskSnapshot {
  if (!validatePersistentTaskListDTO(value)) throw new RealtimeProtocolError(`持久任务快照无效：${JSON.stringify(validatePersistentTaskListDTO.errors)}`);
  const result = value as PersistentTaskSnapshot;
  if (sessionId) {
    if (!result.session_goal) throw new RealtimeProtocolError("会话持久任务快照缺少 Goal 槽位及清空版本");
    parseSessionGoalSnapshot(result.session_goal, sessionId);
  }
  return result;
}

async function request<T>(port: number, target: GatewayWorkspaceRequestTarget, path: string, signal: AbortSignal, init: RequestInit = {}): Promise<T> {
  return unwrapApiData(await requestJson<APIResponse<T>>(port, root + path, {
    ...init, signal, headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store",
  }));
}

export async function listPersistentTasks(port: number, target: GatewayWorkspaceRequestTarget, signal: AbortSignal, sessionId?: string,
  history?: TaskCatalogPage | "all") {
  const query = new URLSearchParams({ view: history === "all" ? "all" : history ? "history" : "current" });
  if (sessionId) query.set("session_id", sessionId);
  if (history && history !== "all") {
    if (history.before) query.set("before", history.before);
    if (history.lifecycle) query.set("lifecycle", history.lifecycle);
    if (history.kind) query.set("kind", history.kind);
  }
  return snapshot(await request<unknown>(port, target, `?${query}`, signal), sessionId);
}

export const isTerminalTask = (task: PersistentTaskDTO) => task.lifecycle === "terminated" || task.lifecycle === "complete";
export const isSettledTask = (task: PersistentTaskDTO) => task.application_type === "persistent_task" && isTerminalTask(task) && !task.terminal_pending;
export const inCurrentTaskList = (task: PersistentTaskDTO) => !isSettledTask(task) || Boolean(task.keep_visible);

export function currentTaskItems(items: PersistentTaskDTO[], { task_id, task }: PersistentTaskChangedDTO) {
  if (!task || !inCurrentTaskList(task)) return items.filter(item => item.task_id !== task_id);
  return items.some(item => item.task_id === task_id)
    ? items.map(item => item.task_id === task_id ? task : item) : [...items, task];
}

type TaskListener = { onSnapshot(value: PersistentTaskSnapshot): void; onChanged(value: PersistentTaskChangedDTO): void };
const observeTasks = sharedObservation<TaskListener, { current?: PersistentTaskSnapshot }>(
  () => ({}), (state, listener) => { if (state.current) listener.onSnapshot(state.current); },
);

/** 回放仅保留当前列表、在途运行与会话槽位，归档和运行分页由各视图核对。 */
export async function watchPersistentTasks(port: number, target: GatewayWorkspaceRequestTarget, signal: AbortSignal, onSnapshot: (value: PersistentTaskSnapshot) => void, onChanged: (value: PersistentTaskChangedDTO) => void, sessionId?: string) {
  if (signal.aborted) return;
  const key = JSON.stringify([port, workspaceRequestKey(target), sessionId]);
  const path = root + '/events?current=true' + (sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : '');
  return observeTasks(key, { onSnapshot, onChanged }, signal, (source, state, notify) =>
    consumeRealtimeSubscription(port, () => ({ path, headers: gatewayWorkspaceRequestHeaders(target) }), {
      signal: source, onDisconnected: () => { state.current = undefined; },
      events: {
        snapshot: defineRealtimeEvent(data => snapshot(data, sessionId), value => {
          state.current = value;
          notify(listener => listener.onSnapshot(value));
        }),
        changed: defineRealtimeEvent(data => {
          if (!validatePersistentTaskChangedDTO(data)) throw new RealtimeProtocolError(`持久任务更新无效：${JSON.stringify(validatePersistentTaskChangedDTO.errors)}`);
          return data as PersistentTaskChangedDTO;
        }, event => {
          if (!state.current) throw new RealtimeProtocolError("持久任务更新缺少首帧");
          const { task, run, task_id } = event;
          const items = currentTaskItems(state.current.items, event);
          const visible = task && inCurrentTaskList(task);
          const active_runs = state.current.active_runs.filter(item => item.task_id !== task_id || (visible && item.run_id !== run?.run_id));
          if (visible && run && ["pending", "checking", "delivering"].includes(run.phase)) active_runs.push(run);
          let session_goal = state.current.session_goal;
          if (sessionId && task?.goal?.session_id === sessionId) {
            const goal = parseSessionGoal(task.goal);
            session_goal = { session_id: sessionId, thread_id: goal.thread_id, goal,
              control_revision: goal.control_revision, sync_version: goal.sync_version };
          }
          state.current = { ...state.current, items, active_runs, session_goal };
          notify(listener => listener.onChanged(event));
        }),
        error: defineRealtimeEvent(data => validateSseError(data), error => { throw new RealtimeProtocolError(error.message); }),
      },
    }));
}

export function createPersistentTask(port: number, target: GatewayWorkspaceRequestTarget, configuration: PersistentTaskConfigurationDTO, idempotencyKey: string, signal: AbortSignal, enabled = true) {
  return request<PersistentTaskDTO>(port, target, "", signal, { method: "POST", body: JSON.stringify({ configuration, idempotency_key: idempotencyKey, enabled }) });
}

export function readPersistentTask(port: number, target: GatewayWorkspaceRequestTarget, taskId: string, signal: AbortSignal, sessionId?: string) {
  return request<PersistentTaskDTO>(port, target, `/${encodeURIComponent(taskId)}${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, signal);
}

export function updatePersistentTask(port: number, target: GatewayWorkspaceRequestTarget, task: PersistentTaskDTO, configuration: PersistentTaskConfigurationDTO, signal: AbortSignal) {
  return request<PersistentTaskDTO>(port, target, `/${encodeURIComponent(task.task_id)}`, signal, { method: "PUT", body: JSON.stringify({ expected_revision: task.revision, configuration }) });
}

export function controlPersistentTask(port: number, target: GatewayWorkspaceRequestTarget, task: PersistentTaskDTO, action: TaskControl, signal: AbortSignal) {
  const visibility = action === "archive" || action === "keep_visible";
  return request<PersistentTaskDTO>(port, target, `/${encodeURIComponent(task.task_id)}/control`, signal, {
    method: "POST", body: JSON.stringify({ expected_revision: task.revision, action,
      ...(visibility ? { expected_sync_version: task.sync_version } : {}) }),
  });
}

export function checkPersistentTask(port: number, target: GatewayWorkspaceRequestTarget, task: PersistentTaskDTO, checkOnly: boolean, signal: AbortSignal) {
  return request<PersistentTaskRunDTO>(port, target, `/${encodeURIComponent(task.task_id)}/checks`, signal, { method: "POST", body: JSON.stringify({ expected_revision: task.revision, idempotency_key: crypto.randomUUID(), check_only: checkOnly }) });
}

export function listPersistentTaskRuns(port: number, target: GatewayWorkspaceRequestTarget, taskId: string, signal: AbortSignal, before?: string) {
  return request<PersistentTaskRunListDTO>(port, target, `/${encodeURIComponent(taskId)}/runs${before ? `?before=${encodeURIComponent(before)}` : ""}`, signal);
}

export function inspectPersistentTaskRun(port: number, target: GatewayWorkspaceRequestTarget, taskId: string, runId: string, signal: AbortSignal) {
  return request<PersistentTaskRunDetailDTO>(port, target, `/${encodeURIComponent(taskId)}/runs/${encodeURIComponent(runId)}`, signal);
}
