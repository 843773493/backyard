import { t } from "../../../shared/core/i18n/index.js";
import { sharedObservation } from "./stream/sharedObservation";
import type { APIResponse } from "../types/backend";
import type { BrowserResourceCreateRequest, ResourceThreadRef, TerminalAppearanceRequest, TerminalResourceCreateRequest, WorkspaceResourceDTO, WorkspaceResourceListDTO } from "@backyard/protocol/json/workspace/v2/public";
import { requestGatewayContent, requestJson, unwrapApiData, workspaceHeader } from "./http";
import { workspaceRequestKey, type WorkspaceRequestSelection } from "./workspaceIdentity";
import { consumeRealtimeSubscription } from "./stream/realtime";
import { defineRealtimeEvent } from "../../../../shared/realtime.js";
import { validateResourceChanges } from "../../../../shared/sseRuntime.js";

export type { ResourceThreadRef, WorkspaceResourceDTO };
export type ResourceAction = "promote" | "stop" | "delete";
export type WorkspaceConnectionKind = "terminal" | "browser";
export type BrowserResourcePolicy = "automatic" | "keep_alive";
export type TerminalAppearanceChange = { title: string } | { icon: string };

const observeResources = sharedObservation<(ids: string[] | null) => void, { ready: boolean }>(
  () => ({ ready: false }), (state, listener) => { if (state.ready) listener(null); },
);

/** 相同工作区与资源类型共享一次失效订阅；它只是逻辑订阅，物理连接仍归实时入口。 */
export function observeWorkspaceResources(port: number, workspaceId: WorkspaceRequestSelection, onChanged: (resourceIds: string[] | null) => void, signal: AbortSignal, kind: WorkspaceConnectionKind = "terminal"): Promise<void> {
  if (signal.aborted) return Promise.resolve();
  const headers = workspaceHeader(workspaceId);
  const key = JSON.stringify([port, typeof workspaceId === "string" ? workspaceId : workspaceRequestKey(workspaceId), kind]);
  return observeResources(key, onChanged, signal, (sourceSignal, state, notify) =>
    consumeRealtimeSubscription(port, () => ({ path: `/api/v1/resources/events?kind=${kind}`, headers }), {
      signal: sourceSignal,
      onDisconnected: () => { state.ready = false; },
      events: { resources_changed: defineRealtimeEvent(data => validateResourceChanges(data),
        ids => { state.ready = true; notify(listener => listener(ids)); }) },
    }));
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

function creationSource(thread: ResourceThreadRef | null, retention_scope: "thread" | "workspace") {
  if (retention_scope === "workspace") return { retention_scope };
  if (!thread?.session_id || !thread.thread_id) throw new Error(t("bottom.terminal.attach.threadTargetUnavailable"));
  return { retention_scope, session_id: thread.session_id, thread_id: thread.thread_id };
}

export async function createWorkspaceTerminal(
  port: number, workspaceId: WorkspaceRequestSelection, thread: ResourceThreadRef | null,
  retentionScope: "thread" | "workspace" = "thread", cwd?: string,
): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, "/api/v1/resources/terminals", {
      method: "POST", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ ...creationSource(thread, retentionScope), cwd_relative: cwd } satisfies TerminalResourceCreateRequest),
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

export function browserCaptureDownload(port: number, workspace: string, uri: string) {
  return { port, workspace, headers: workspaceHeader(workspace),
    path: `/api/v1/resources/browser-captures/download?${new URLSearchParams({ uri })}`,
    suggestedName: uri.slice(uri.lastIndexOf("/") + 1) };
}

export async function readBrowserCapture(port: number, workspace: string, uri: string, signal: AbortSignal) {
  const { path, headers } = browserCaptureDownload(port, workspace, uri);
  return requestGatewayContent(port, path, { headers, signal }, response => response.blob());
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
        ...creationSource(thread, retentionScope), title: "用户浏览器", viewport, url,
      } satisfies BrowserResourceCreateRequest),
    },
  ));
}

/** 只在选定机器的受管 Chromium 内执行网页。调用者接管成功创建的资源。 */
export async function openHtmlBrowser(port: number, workspace: WorkspaceRequestSelection, uri: string, thread?: ResourceThreadRef) {
  const resource = await createWorkspaceBrowser(port, workspace, thread ?? null, thread ? "thread" : "workspace");
  try {
    return await navigateHtmlBrowser(port, workspace, resource, uri);
  } catch (cause) {
    try { await controlWorkspaceResource(port, workspace, resource, "stop"); }
    catch (cleanup) { throw new AggregateError([cause, cleanup], `${cause} · ${cleanup}`); }
    throw cause;
  }
}

export async function navigateHtmlBrowser(port: number, workspace: WorkspaceRequestSelection, resource: WorkspaceResourceDTO,
  uri: string) {
  const result = unwrapApiData(await requestJson<APIResponse<{ browser: WorkspaceResourceDTO }>>(
    port, `/api/v1/resources/${encodeURIComponent(resource.resource_id)}/browser-operation`, {
      method: "POST", headers: workspaceHeader(workspace), timeoutMs: 65_000,
      body: JSON.stringify({ expected_revision: resource.owner_revision, action: "open-html", payload: { uri } }),
    },
  ));
  return result.browser;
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
  action: ResourceAction,
): Promise<WorkspaceResourceDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceResourceDTO>>(
    port, `/api/v1/resources/${encodeURIComponent(resource.resource_id)}/${action}`, {
      method: "POST", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ expected_revision: resource.owner_revision }),
    },
  ));
}
