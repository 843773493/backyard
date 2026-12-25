import type { APIResponse, SessionGoalSnapshotDTO } from "../types/backend";
import type { PersistentTaskChangedDTO, PersistentTaskConfigurationDTO, PersistentTaskDTO, PersistentTaskListDTO, PersistentTaskRunDTO, PersistentTaskRunSummaryDTO, PersistentTaskRunListDTO, PersistentTaskRunDetailDTO, TaskRuntimeStatusDTO, TaskThreadTargetDTO } from "../types/protocol_generated/backyard/workspace/v2/public";
import { validatePersistentTaskChangedDTO, validatePersistentTaskListDTO } from "../../../../shared/sseRuntimeValidators.js";
import {  defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { consumeRealtimeSubscription } from "./stream/realtime";
import { parseSessionGoalSnapshot } from "../protocol/sessionGoal";
import { validateSseError } from "../sse/sseRuntimeSchemas";
import { gatewayWorkspaceRequestHeaders, requestJson, unwrapApiData } from "./http";
import type { GatewayWorkspaceRequestTarget } from "./workspaceIdentity";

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

/** 工作区列表和会话 Goal 由共享实时入口恢复；每次重连由服务端重发权威快照。 */
export async function watchPersistentTasks(port: number, target: GatewayWorkspaceRequestTarget, signal: AbortSignal, onSnapshot: (value: PersistentTaskSnapshot) => void, onChanged: (value: PersistentTaskChangedDTO) => void, sessionId?: string) {
  await consumeRealtimeSubscription(port, () => ({ path: root + '/events?current=true' + (sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ''), headers: gatewayWorkspaceRequestHeaders(target) }), { signal, events: {
    snapshot: defineRealtimeEvent((data, frame) => snapshot(data, sessionId), onSnapshot),
    changed: defineRealtimeEvent((data, frame) => {
      const value: unknown = data;
      if (!validatePersistentTaskChangedDTO(value)) throw new RealtimeProtocolError(`持久任务更新无效：${JSON.stringify(validatePersistentTaskChangedDTO.errors)}`);
      return value as PersistentTaskChangedDTO;
    }, onChanged),
    error: defineRealtimeEvent((data, frame) => validateSseError(data), (error) => { throw new RealtimeProtocolError(error.message); }),
  } });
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
