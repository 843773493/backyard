import type { APIResponse } from "../types/backend";
import type { BrowserResourceCreateRequest, ResourceThreadRef, TerminalAppearanceRequest, TerminalResourceCreateRequest, WorkspaceResourceDTO, WorkspaceResourceListDTO } from "../types/protocol_generated/backyard/workspace/v2/public";
import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import type { WorkspaceRequestSelection } from "./workspaceIdentity";
import { consumeRealtimeSubscription } from "./stream/realtime";
import {  defineRealtimeEvent } from "../../../../shared/realtime.js";
import { validateResourceChanges } from "../../../../shared/sseRuntime.js";

export type { ResourceThreadRef, WorkspaceResourceDTO };
export type ResourceAction = "promote" | "attach" | "detach" | "stop" | "delete";
export type WorkspaceConnectionKind = "terminal" | "browser";
export type BrowserResourcePolicy = "automatic" | "keep_alive";
export type TerminalAppearanceChange = { title: string } | { icon: string };

interface ResourceObserver { changed: (ids: string[] | null) => void; finish: (error?: unknown) => void }
interface ResourceObservation { controller: AbortController; observers: Set<ResourceObserver>; connected: boolean }
const resourceObservations = new Map<string, ResourceObservation>();

/** 相同工作区与资源类型共享一次失效订阅；它只是逻辑订阅，物理连接仍归实时入口。 */
export function observeWorkspaceResources(port: number, workspaceId: WorkspaceRequestSelection, onChanged: (resourceIds: string[] | null) => void, signal: AbortSignal, kind: WorkspaceConnectionKind = "terminal"): Promise<void> {
  if (signal.aborted) return Promise.resolve();
  const headers = workspaceHeader(workspaceId);
  const key = JSON.stringify([port, headers, kind]);
  let source = resourceObservations.get(key);
  const start = !source;
  if (!source) {
    source = { controller: new AbortController(), observers: new Set(), connected: false };
    resourceObservations.set(key, source);
  }
  const current = source;
  return new Promise<void>((resolve, reject) => {
    const observer: ResourceObserver = { changed: onChanged, finish: error => {
      if (!current.observers.delete(observer)) return;
      signal.removeEventListener('abort', abort);
      if (!current.observers.size) {
        current.controller.abort();
        if (resourceObservations.get(key) === current) resourceObservations.delete(key);
      }
      if (error === undefined) resolve(); else reject(error);
    } };
    const abort = () => observer.finish();
    current.observers.add(observer);
    signal.addEventListener('abort', abort, { once: true });
    if (current.connected) {
      try { onChanged(null); } catch (error) { observer.finish(error); }
    }
    if (start) void consumeRealtimeSubscription(port, () => ({ path: `/api/v1/resources/events?kind=${kind}`, headers }), {
      signal: current.controller.signal, onConnected: () => { current.connected = true; },
      events: { resources_changed: defineRealtimeEvent((data, frame) => validateResourceChanges(data), ids => {
        for (const listener of [...current.observers]) {
          try { listener.changed(ids); } catch (error) { listener.finish(error); }
        }
      }) },
    }).then(() => { for (const listener of [...current.observers]) listener.finish(); },
      error => { for (const listener of [...current.observers]) listener.finish(error); });
  });
}

export async function listWorkspaceResources(port: number, workspaceId: WorkspaceRequestSelection, kind: WorkspaceConnectionKind, signal?: AbortSignal,
  retentionScope?: WorkspaceResourceDTO["retention_scope"],
  resourceIds?: ReadonlySet<string>,
): Promise<WorkspaceResourceListDTO> {
  const query = new URLSearchParams({ kind });
  if (retentionScope) query.set("retention_scope", retentionScope);
  for (const id of resourceIds ?? []) query.append("resource_id", id);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceListDTO>>(
    port, `/api/v1/resources?${query}`, { headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function getWorkspaceResource(port: number, workspaceId: WorkspaceRequestSelection, resourceId: string, signal?: AbortSignal,
  includeOutput = true,
): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, `/api/v1/resources/${encodeURIComponent(resourceId)}${includeOutput ? "" : "?include_output=false"}`,
    { headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function createWorkspaceTerminal(
  port: number, workspaceId: WorkspaceRequestSelection, thread: ResourceThreadRef | null,
  retentionScope: "thread" | "workspace" = "thread",
): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, "/api/v1/resources/terminals", {
      method: "POST", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ ...thread, retention_scope: retentionScope, title: "用户终端" } satisfies TerminalResourceCreateRequest),
    },
  ));
}

export async function setTerminalAppearance(port: number, workspaceId: WorkspaceRequestSelection, resource: WorkspaceResourceDTO,
  change: TerminalAppearanceChange,
): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, `/api/v1/resources/${encodeURIComponent(resource.resource_id)}/terminal-appearance`, {
      method: "PATCH", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ expected_revision: resource.owner_revision, ...change } satisfies TerminalAppearanceRequest),
    },
  ));
}

export async function createWorkspaceBrowser(
  port: number, workspaceId: WorkspaceRequestSelection, thread: ResourceThreadRef | null,
  retentionScope: "thread" | "workspace" = "thread",
  viewport?: { width: number; height: number },
  url = "about:blank",
): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, "/api/v1/resources/browsers", {
      method: "POST", headers: workspaceHeader(workspaceId),
      // 原 Browser owner 等待冷启动最多 30 秒，保留返回创建回执的时间。
      timeoutMs: 35_000,
      body: JSON.stringify({
        ...thread, retention_scope: retentionScope, title: "用户浏览器", viewport, url,
      } satisfies BrowserResourceCreateRequest),
    },
  ));
}

export async function openPersistentWorkspaceBrowser(port: number, workspaceId: WorkspaceRequestSelection): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, "/api/v1/resources/browsers/persistent/open", {
      method: "POST", headers: workspaceHeader(workspaceId), timeoutMs: 35_000,
    },
  ));
}

export async function setWorkspaceBrowserPolicy(port: number, workspaceId: WorkspaceRequestSelection, resource: WorkspaceResourceDTO,
  policy: BrowserResourcePolicy): Promise<WorkspaceResourceDTO> {
  const result = unwrapApiData(await requestJson<APIResponse<{ browser: WorkspaceResourceDTO }>>(
    port, `/api/v1/resources/${encodeURIComponent(resource.resource_id)}/browser-operation`, {
      method: "POST", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ expected_revision: resource.owner_revision, action: "resource-policy", payload: { policy } }),
    },
  ));
  return result.browser;
}

export async function controlWorkspaceResource(
  port: number, workspaceId: WorkspaceRequestSelection, resource: WorkspaceResourceDTO,
  action: ResourceAction, thread?: ResourceThreadRef,
): Promise<WorkspaceResourceDTO> {
  if (action === "attach" && !thread) throw new Error("关联资源必须提供明确的 session_id 与 thread_id");
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, `/api/v1/resources/${encodeURIComponent(resource.resource_id)}/${action}`, {
      method: "POST", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ expected_revision: resource.owner_revision, thread }),
    },
  ));
}

export async function observeSessionResources(port: number, workspaceId: WorkspaceRequestSelection, sessionId: string, signal: AbortSignal,
  changed: (ids: string[] | null) => void): Promise<void> {
  await consumeRealtimeSubscription(port, () => ({ path: `/api/v1/sessions/${encodeURIComponent(sessionId)}/resources/events`,
    headers: workspaceHeader(workspaceId) }), { signal, events: {
      resources_changed: defineRealtimeEvent((data, frame) => validateResourceChanges(data), changed),
    } });
}
