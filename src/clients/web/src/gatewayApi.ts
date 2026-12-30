import { observeConnectionDirectory, onConnectionInvalidated, readConnectionDirectory } from "./api/gateway/connectionDirectory";
import { sharedObservation } from "./api/stream/sharedObservation";
import { gatewayRequestKey, gatewayWorkspaceKey, workspaceOwnerFromKey, type GatewayRequestTarget, type GatewayWorkspaceRequestTarget } from "./api/workspaceIdentity";
import { consumeRealtimeSubscription, sharedRealtimeSnapshot } from './api/stream/realtime';
import { defineRealtimeEvent } from "../../../shared/realtime.js";
import type { GatewayDiagnosticLog } from './types/backend';
import type { GatewayMaintenancePauseResult, GatewayMaintenanceStatus, GatewayMaintenanceUnit } from './types/maintenance';
import { validateGatewayDiagnosticHistoryDTO, validateGatewayDiagnosticLogDTO, validateGatewayInstanceResourcesDTO, validateGatewayManagementDirectoryDTO, validateGatewayUserDataStatusDTO, validateGatewayWorkspaceListDTO } from '../../../shared/sseRuntimeValidators.js';
import { formatNumber, t } from "../../shared/core/i18n/index.js";
import type { GatewayUserDataStatusDTO } from "@backyard/protocol/json/gateway/v2/public";
import type { GatewayDiagnosticHistoryDTO, GatewayDiagnosticLogHistoryRequest, GatewayDiagnosticLogLocateRequest, GatewayDiagnosticLogLocationDTO, GatewayDiagnosticLogQueryRequest, GatewayDiagnosticLogQueryResultDTO, GatewayDiagnosticLogWindowDTO, GatewayManagementDirectoryDTO, UpdateRemoteGatewayRequest, UpdateReverseGatewayAccessRequest, RemoteGatewayTestRequest, RemoteGatewayTestResultDTO, SshConnectionOptionDTO } from "@backyard/protocol/json/gateway/v2/public";
import type {
  AddManagedGatewayWorkspaceRequest,
  WorkspaceDirectoryTarget,
  AddRemoteGatewayConnectionRequest,
  ActivateGatewayWorkspaceResultDTO,
  APIResponse,
  GatewayInboundAccessList,
  GatewayDeviceConnectionList,
  GatewayDeviceAccessAddressList,
  CreatedGatewayDeviceConnection,
  GatewayWorkspaceList,
  GatewayRuntimeRestartResult,
  GatewayRuntimeGroupRequest,
  GatewayRuntimeStateResult,
  GatewayHealth,
  GatewayDiagnostics,
  DevelopmentRuntimeRestartResult,
  GatewayDirectoryList,
  GatewayManagedWorkspaceList,
  UpdateGatewayWorkspaceRequest,
  ReorderGatewayWorkspacesRequest,
  SshConnectionOptionList,
  GatewayUiAsset,
  GatewayUiAssetList,
  WorkspaceNavigationTree,
  CreateGatewayPortForwardRequest,
  GatewayPortForwardList,
  GatewayResourceList,
  WorkspaceFolderCreateRequest,
  WorkspaceNavigationNodeUpdateRequest,
  WorkspaceNavigationPlacementRequest,
} from "./types/backend";
import {
  DEFAULT_API_REQUEST_TIMEOUT_MS,
  gatewayWorkspaceRequestHeaders,
  HttpRequestError,
  LIFECYCLE_REQUEST_TIMEOUT_MS,
  normalizePageResult,
  onGatewayTokenInvalidated,
  requestJson,
  unwrapApiData,
  workspaceHeader,
} from "./api/http";

function gatewayWorkspacePath(workspace: string | GatewayWorkspaceRequestTarget): string {
  const id = typeof workspace === "string" ? workspaceOwnerFromKey(workspace).workspaceId : workspace.workspace_id;
  return `/api/gateway/workspaces/${encodeURIComponent(id)}`;
}

export async function getGatewayHealth(port: number, options: { signal?: AbortSignal } = {}): Promise<GatewayHealth> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayHealth>>(
      port,
      "/api/gateway/health",
      options,
    ),
  );
}

export async function listGatewayManagementTargets(port: number, signal?: AbortSignal): Promise<GatewayManagementDirectoryDTO> {
  return readConnectionDirectory(port, async () => unwrapApiData(await requestJson<APIResponse<GatewayManagementDirectoryDTO>>(
    port, "/api/gateway/management/gateways", { signal },
  )));
}

const observeUserData = sharedRealtimeSnapshot<GatewayUserDataStatusDTO>();

/** 被配置端的目录只供来源选择使用，不能覆盖入口 Gateway 的连接镜像。 */
export function watchGatewayUserDataStatus(port: number, target: GatewayRequestTarget, signal: AbortSignal,
  receive: (value: GatewayUserDataStatusDTO) => void, disconnected?: () => void): Promise<void> {
  const route = target.gateway_connection_id;
  const query = route ? "?" + new URLSearchParams({ gateway_connection_id: route }) : "";
  return observeUserData(port, target, JSON.stringify([port, gatewayRequestKey(target)]), signal, receive, {
    path: `/api/gateway/config/user-data/events${query}`,
    headers: { "X-Backyard-Target-Gateway-Id": target.gateway_id },
  }, accept => ({
    snapshot: defineRealtimeEvent(value => {
      if (!validateGatewayUserDataStatusDTO(value)) throw new Error(t("gateway.connections.invalidDirectory"));
      const status = value as GatewayUserDataStatusDTO;
      if (status.directory?.local_gateway_id !== target.gateway_id) throw new Error(t("settings.userData.ownerMismatch", target.gateway_id));
      return status;
    }, accept),
  }), disconnected);
}

type DirectoryObserver = { snapshot: (value: GatewayManagementDirectoryDTO) => void; interrupted?: () => void };
const observeManagementDirectory = sharedObservation<DirectoryObserver,
  { latest?: GatewayManagementDirectoryDTO }>(() => ({}), (state, listener) => {
    if (state.latest) listener.snapshot(state.latest);
  });

export function watchGatewayManagementTargets(port: number, onSnapshot: (data: GatewayManagementDirectoryDTO) => void, signal: AbortSignal, interrupted?: () => void): Promise<void> {
  return observeManagementDirectory(String(port), { snapshot: onSnapshot, interrupted }, signal, async (sourceSignal, state, notify) => {
    const directory = observeConnectionDirectory(port, next => {
      state.latest = next;
      notify(listener => listener.snapshot(next));
    }, sourceSignal);
    const release = onGatewayTokenInvalidated(port, reason => {
      if (reason === "refresh") return directory.refresh();
      state.latest = undefined;
      directory.invalidate();
    });
    try {
      await consumeRealtimeSubscription(port, () => ({ path: '/api/gateway/management/gateways/events' }), {
        signal: sourceSignal, onDisconnected: () => {
          directory.interrupt();
          state.latest = undefined;
          notify(listener => listener.interrupted?.());
        }, events: { snapshot: defineRealtimeEvent(data => {
          if (!validateGatewayManagementDirectoryDTO(data)) throw new Error(t('gateway.connections.invalidDirectory'));
          return data as GatewayManagementDirectoryDTO;
        }, directory.publish) },
      });
    } finally { release(); }
  });
}

export async function updateRemoteGatewayConnection(port: number, id: string, payload: UpdateRemoteGatewayRequest): Promise<GatewayManagementDirectoryDTO> {
  return readConnectionDirectory(port, async () => unwrapApiData(await requestJson<APIResponse<GatewayManagementDirectoryDTO>>(port,
    `/api/gateway/remote-gateways/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(payload), timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS })));
}

export async function updateReverseGatewayAccess(port: number, id: string, expectedRevision: string, allowed: boolean, signal: AbortSignal): Promise<GatewayManagementDirectoryDTO> {
  const payload: UpdateReverseGatewayAccessRequest = { expected_revision: expectedRevision, allowed };
  return readConnectionDirectory(port, async () => unwrapApiData(await requestJson<APIResponse<GatewayManagementDirectoryDTO>>(port,
    `/api/gateway/remote-gateways/${encodeURIComponent(id)}/reverse-access`, {
      method: 'PUT', body: JSON.stringify(payload), signal,
    })));
}

export async function testRemoteGatewayConnection(port: number, payload: RemoteGatewayTestRequest, signal: AbortSignal): Promise<RemoteGatewayTestResultDTO> {
  return unwrapApiData(await requestJson<APIResponse<RemoteGatewayTestResultDTO>>(port,
    '/api/gateway/remote-gateways/test', { method: 'POST', body: JSON.stringify(payload), timeoutMs: 40_000, signal }));
}

export async function resolveGatewaySshAlias(port: number, alias: string, signal: AbortSignal): Promise<SshConnectionOptionDTO> {
  return unwrapApiData(await requestJson<APIResponse<SshConnectionOptionDTO>>(port,
    `/api/gateway/ssh-connections/resolve?${new URLSearchParams({ host: alias })}`, { signal }));
}

export type GatewayLogTarget = GatewayRequestTarget & {
  log_id?: string;
  request_id?: string;
  location?: GatewayDiagnosticLogLocateRequest;
};

export interface GatewayInstanceResources {
  instance_id: string;
  status: "disabled" | "unavailable" | "sample" | "failed";
  sampled_at: string | null;
  memory_bytes: number | null;
  cpu_seconds: number | null;
  cpu_percent: number | null;
}

export function watchGatewayInstanceResources(
  port: number, target: GatewayRequestTarget, signal: AbortSignal,
  onSnapshot: (snapshot: GatewayInstanceResources) => void, onDisconnected: () => void,
): Promise<void> {
  const query = target.gateway_connection_id
    ? `?${new URLSearchParams({ gateway_connection_id: target.gateway_connection_id })}` : "";
  return consumeRealtimeSubscription(port, () => ({
    path: `/api/gateway/diagnostics/resources/stream${query}`,
    headers: { "X-Backyard-Target-Gateway-Id": target.gateway_id },
  }), { signal, onDisconnected, events: {
    snapshot: defineRealtimeEvent(data => {
      if (!validateGatewayInstanceResourcesDTO(data)) throw new Error(t("gateway.instanceResources.invalidSnapshot"));
      return data as GatewayInstanceResources;
    }, onSnapshot),
  } });
}

function logRequest(target: GatewayLogTarget): { path: string; headers: Record<string, string> } {
  const params = new URLSearchParams();
  if (target.gateway_connection_id) params.set('gateway_connection_id', target.gateway_connection_id);
  if (target.workspace_id) params.set('workspace_id', target.workspace_id);
  if (target.log_id) params.set('log_id', target.log_id);
  return { path: `/api/gateway/diagnostics/logs?${params}`, headers: { 'X-Backyard-Target-Gateway-Id': target.gateway_id } };
}

export async function listGatewayDiagnosticLogs(port: number, target: GatewayLogTarget, signal: AbortSignal): Promise<GatewayDiagnosticLog[]> {
  const request = logRequest(target);
  return unwrapApiData(await requestJson<APIResponse<GatewayDiagnosticLog[]>>(port, request.path, { target, headers: request.headers, signal }));
}

export async function watchGatewayDiagnosticLog(port: number, target: GatewayLogTarget & { log_id: string },
  onUpdate: (log: GatewayDiagnosticLog, append: boolean, baseline: boolean) => void, signal: AbortSignal,
  onDisconnected?: () => void): Promise<void> {
  const request = logRequest(target);
  let baseline = true;
  const decode = (data: unknown): GatewayDiagnosticLog => {
    const value = data;
    if (!validateGatewayDiagnosticLogDTO(value)) throw new Error('日志事件不符合公开合同');
    const log = value as GatewayDiagnosticLog;
    if (log.log_id !== target.log_id || log.source === 'workspace' && log.workspace_id !== target.workspace_id)
      throw new Error(t('plugins.logOwnerMismatch'));
    return log;
  };
  await consumeRealtimeSubscription(port, () => ({ ...request, path: request.path.replace('/logs?', '/logs/stream?') }), {
    signal, target, onConnected: () => { baseline = true; }, onDisconnected, events: {
      snapshot: defineRealtimeEvent(decode, log => { onUpdate(log, false, baseline); baseline = false; }),
      append: defineRealtimeEvent(decode, log => { onUpdate(log, true, baseline); baseline = false; }),
    },
  });
  if (!signal.aborted) throw new Error('日志观察流已结束');
}

export async function readGatewayDiagnosticLogHistory(
  port: number, target: GatewayLogTarget, body: GatewayDiagnosticLogHistoryRequest, signal: AbortSignal,
): Promise<GatewayDiagnosticLogWindowDTO> {
  const params = new URLSearchParams();
  if (target.gateway_connection_id) params.set('gateway_connection_id', target.gateway_connection_id);
  return unwrapApiData(await requestJson<APIResponse<GatewayDiagnosticLogWindowDTO>>(
    port, `/api/gateway/diagnostics/logs/history${params.size ? `?${params}` : ''}`,
    { target, method: 'POST', body: JSON.stringify(body), headers: { 'X-Backyard-Target-Gateway-Id': target.gateway_id }, signal },
  ));
}

export async function getGatewayDiagnostics(
  port: number,
  options: {
    target?: GatewayRequestTarget;
    logId?: string | null;
    tailLines?: number;
    includeTail?: boolean;
    signal?: AbortSignal;
  } = {},
): Promise<GatewayDiagnostics> {
  const params = new URLSearchParams();
  const target = options.target;
  if (target?.gateway_connection_id) {
    params.set("gateway_connection_id", target.gateway_connection_id);
  }
  if (target?.workspace_id) params.set("workspace_id", target.workspace_id);
  if (options.logId) params.set("log_id", options.logId);
  if (options.includeTail !== undefined) params.set("include_tail", String(options.includeTail));
  if (options.tailLines) params.set("tail_lines", String(options.tailLines));
  const query = params.toString();
  return unwrapApiData(
    await requestJson<APIResponse<GatewayDiagnostics>>(
      port,
      `/api/gateway/diagnostics${query ? `?${query}` : ""}`,
      { target, headers: target ? { "X-Backyard-Target-Gateway-Id": target.gateway_id,
          ...(target.workspace_id ? { "X-Backyard-Workspace-Id": target.workspace_id } : {}) } : {},
        timeoutMs: DEFAULT_API_REQUEST_TIMEOUT_MS, signal: options.signal },
    ),
  );
}

export async function setGatewayMaintenancePaused(
  port: number,
  paused: boolean,
  options: { target?: GatewayRequestTarget; signal?: AbortSignal } = {},
): Promise<GatewayMaintenancePauseResult> {
  return await postMaintenanceAction(port, "/api/gateway/maintenance/pause", { paused }, options);
}

export async function retryGatewayMaintenanceUnit(
  port: number,
  ownerId: string,
  options: { target?: GatewayRequestTarget; signal?: AbortSignal } = {},
): Promise<GatewayMaintenanceUnit> {
  return await postMaintenanceAction(port, "/api/gateway/maintenance/retry", { owner_id: ownerId }, options);
}

async function postMaintenanceAction<Result>(
  port: number,
  path: string,
  body: Record<string, unknown>,
  options: { target?: GatewayRequestTarget; signal?: AbortSignal },
): Promise<Result> {
  const target = options.target;
  return unwrapApiData(
    await requestJson<APIResponse<Result>>(port, path, {
      method: "POST",
      body: JSON.stringify(body),
      headers: target ? {
        "X-Backyard-Target-Gateway-Id": target.gateway_id,
        ...(target.workspace_id ? { "X-Backyard-Workspace-Id": target.workspace_id } : {}),
      } : {},
      timeoutMs: DEFAULT_API_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    }),
  );
}

export async function getGatewayMaintenanceStatus(
  port: number,
  options: { target?: GatewayRequestTarget; signal?: AbortSignal } = {},
): Promise<GatewayMaintenanceStatus> {
  const target = options.target;
  return unwrapApiData(
    await requestJson<APIResponse<GatewayMaintenanceStatus>>(
      port,
      "/api/gateway/maintenance/status",
      {
        headers: target ? {
          "X-Backyard-Target-Gateway-Id": target.gateway_id,
          ...(target.workspace_id ? { "X-Backyard-Workspace-Id": target.workspace_id } : {}),
        } : {},
        timeoutMs: DEFAULT_API_REQUEST_TIMEOUT_MS,
        signal: options.signal,
      },
    ),
  );
}

export async function queryGatewayDiagnosticLogs(
  port: number, target: GatewayRequestTarget, request: GatewayDiagnosticLogQueryRequest, signal?: AbortSignal,
): Promise<GatewayDiagnosticLogQueryResultDTO> {
  const query = new URLSearchParams();
  if (target.gateway_connection_id) query.set("gateway_connection_id", target.gateway_connection_id);
  const suffix = query.size ? `?${query}` : "";
  return unwrapApiData(await requestJson<APIResponse<GatewayDiagnosticLogQueryResultDTO>>(
    port, `/api/gateway/diagnostics/query${suffix}`, {
      target, method: "POST", headers: { "Content-Type": "application/json", "X-Backyard-Target-Gateway-Id": target.gateway_id },
      body: JSON.stringify(request), signal,
    },
  ));
}

export async function locateGatewayDiagnosticLog(
  port: number, reference: GatewayDiagnosticLogLocateRequest, options: { gatewayConnectionId?: string; signal?: AbortSignal } = {},
): Promise<GatewayDiagnosticLogLocationDTO> {
  const query = new URLSearchParams();
  if (!reference.reference?.gateway_id) throw new Error("定位诊断日志缺少来源 Gateway");
  if (options.gatewayConnectionId) query.set("gateway_connection_id", options.gatewayConnectionId);
  const suffix = query.size ? `?${query}` : "";
  return unwrapApiData(await requestJson<APIResponse<GatewayDiagnosticLogLocationDTO>>(
    port, `/api/gateway/diagnostics/locate${suffix}`, {
      target: { gateway_id: reference.reference.gateway_id, gateway_connection_id: options.gatewayConnectionId },
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(reference), signal: options.signal,
    },
  ));
}

export async function restartDevelopmentRuntime(
  port: number,
): Promise<DevelopmentRuntimeRestartResult> {
  return unwrapApiData(
    await requestJson<APIResponse<DevelopmentRuntimeRestartResult>>(
      port,
      "/api/gateway/runtime/restart-development",
      { method: "POST", timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function listGatewayWorkspaces(
  port: number,
  options: { checkHealth?: boolean; signal?: AbortSignal } = {},
): Promise<GatewayWorkspaceList> {
  const query = `?check_health=${String(options.checkHealth ?? false)}`;
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      `/api/gateway/workspaces${query}`,
      { signal: options.signal },
    ),
  );
}

export function watchGatewayWorkspaceDirectory(port: number, onSnapshot: (directory: GatewayWorkspaceList) => void,
  signal: AbortSignal): Promise<void> {
  return consumeRealtimeSubscription(port, () => ({ path: '/api/gateway/workspaces/events' }), {
    signal,
    events: { snapshot: defineRealtimeEvent(data => {
      if (!validateGatewayWorkspaceListDTO(data)) throw new Error(t('gateway.connections.invalidDirectory'));
      return data as GatewayWorkspaceList;
    }, onSnapshot) },
  });
}

export async function listGatewayResources(
  port: number,
): Promise<GatewayResourceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayResourceList>>(
      port,
      "/api/gateway/resources",
    ),
  );
}

const portForwardsPath = "/api/gateway/port-forwards";

export async function listPortForwards(port: number, inspectServices = false): Promise<GatewayPortForwardList> {
  return unwrapApiData(await requestJson<APIResponse<GatewayPortForwardList>>(port,
    inspectServices ? `${portForwardsPath}?inspect_services=true` : portForwardsPath));
}

export async function watchPortForwards(port: number, onSnapshot: (value: GatewayPortForwardList, baseline: boolean) => void, signal: AbortSignal): Promise<void> {
  let baseline = true;
  await consumeRealtimeSubscription(port, () => ({ path: `${portForwardsPath}/events` }), {
    signal, onConnected: () => { baseline = true; },
    events: { snapshot: defineRealtimeEvent(data => {
      const value = data as GatewayPortForwardList | null;
      if (!value || typeof value.gateway_id !== 'string' || !Number.isSafeInteger(value.revision) || !Array.isArray(value.items)) {
        throw new Error(t('hostPorts.invalidSnapshot'));
      }
      return value;
    }, value => {
      onSnapshot(value, baseline);
      baseline = false;
    }) },
  });
}

export async function listPortForwardHosts(port: number) {
  return unwrapApiData(await requestJson<APIResponse<import("./types/gatewayProtocol").PortForwardHostsDTO>>(port, `${portForwardsPath}/hosts`));
}

export async function savePortForward(port: number, payload: CreateGatewayPortForwardRequest, forwardId?: string): Promise<GatewayPortForwardList> {
  return unwrapApiData(await requestJson<APIResponse<GatewayPortForwardList>>(port,
    `${portForwardsPath}${forwardId ? `/${encodeURIComponent(forwardId)}` : ''}`,
    { method: forwardId ? "PUT" : "POST", body: JSON.stringify(payload) }));
}

export async function setPortForwardRunning(port: number, forwardId: string, enabled: boolean): Promise<GatewayPortForwardList> {
  return unwrapApiData(await requestJson<APIResponse<GatewayPortForwardList>>(port,
    `${portForwardsPath}/${encodeURIComponent(forwardId)}/${enabled ? 'start' : 'stop'}`,
    { method: "POST" }));
}

export async function deletePortForward(port: number, forwardId: string): Promise<GatewayPortForwardList> {
  return unwrapApiData(await requestJson<APIResponse<GatewayPortForwardList>>(port,
    `${portForwardsPath}/${encodeURIComponent(forwardId)}`, { method: "DELETE" }));
}

export async function getWorkspaceNavigation(
  port: number,
): Promise<WorkspaceNavigationTree> {
  return unwrapApiData(
    await requestJson<APIResponse<WorkspaceNavigationTree>>(
      port,
      "/api/gateway/workspace-navigation",
    ),
  );
}

export async function createWorkspaceNavigationFolder(
  port: number,
  name: string,
  parentNodeId?: string | null,
): Promise<WorkspaceNavigationTree> {
  const payload: WorkspaceFolderCreateRequest = {
    name,
    parent_node_id: parentNodeId ?? null,
  };
  return unwrapApiData(
    await requestJson<APIResponse<WorkspaceNavigationTree>>(
      port,
      "/api/gateway/workspace-navigation/folders",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    ),
  );
}

export async function renameWorkspaceNavigationFolder(
  port: number,
  nodeId: string,
  name: string,
): Promise<WorkspaceNavigationTree> {
  const payload: WorkspaceNavigationNodeUpdateRequest = { name };
  return unwrapApiData(
    await requestJson<APIResponse<WorkspaceNavigationTree>>(
      port,
      `/api/gateway/workspace-navigation/nodes/${encodeURIComponent(nodeId)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
    ),
  );
}

export async function deleteWorkspaceNavigationFolder(
  port: number,
  nodeId: string,
): Promise<WorkspaceNavigationTree> {
  return unwrapApiData(
    await requestJson<APIResponse<WorkspaceNavigationTree>>(
      port,
      `/api/gateway/workspace-navigation/folders/${encodeURIComponent(nodeId)}?recursive=true`,
      { method: "DELETE" },
    ),
  );
}

export async function placeWorkspaceNavigationNode(
  port: number,
  payload: WorkspaceNavigationPlacementRequest,
): Promise<WorkspaceNavigationTree> {
  return unwrapApiData(
    await requestJson<APIResponse<WorkspaceNavigationTree>>(
      port,
      "/api/gateway/workspace-navigation/placement",
      {
        method: "PUT",
        body: JSON.stringify(payload),
      },
    ),
  );
}

export async function listGatewayInboundAccess(
  port: number,
): Promise<GatewayInboundAccessList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayInboundAccessList>>(
      port,
      "/api/gateway/inbound-access",
    ),
  );
}

export async function listGatewayDeviceConnections(
  port: number,
): Promise<GatewayDeviceConnectionList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayDeviceConnectionList>>(
      port,
      "/api/gateway/device-connections",
    ),
  );
}

export async function listGatewayDeviceAccessAddresses(
  port: number,
): Promise<GatewayDeviceAccessAddressList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayDeviceAccessAddressList>>(
      port,
      "/api/gateway/device-connections/access-addresses",
    ),
  );
}

export async function createGatewayDeviceConnection(
  port: number,
  payload: { device_name: string; gateway_url: string },
): Promise<CreatedGatewayDeviceConnection> {
  return unwrapApiData(
    await requestJson<APIResponse<CreatedGatewayDeviceConnection>>(
      port,
      "/api/gateway/device-connections",
      { method: "POST", body: JSON.stringify(payload) },
    ),
  );
}

export async function revokeGatewayDeviceConnection(
  port: number,
  deviceConnectionId: string,
): Promise<GatewayDeviceConnectionList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayDeviceConnectionList>>(
      port,
      `/api/gateway/device-connections/${encodeURIComponent(deviceConnectionId)}`,
      { method: "DELETE" },
    ),
  );
}

export async function activateGatewayWorkspace(
  port: number,
  workspaceId: string,
  signal?: AbortSignal,
): Promise<string> {
  const result = unwrapApiData(
    await requestJson<APIResponse<ActivateGatewayWorkspaceResultDTO>>(
      port,
      `${gatewayWorkspacePath(workspaceId)}/activate`,
      { headers: workspaceHeader(workspaceId), method: "POST", signal, timeoutMs: DEFAULT_API_REQUEST_TIMEOUT_MS },
    ),
  );
  return gatewayWorkspaceKey(result.active_workspace);
}

export async function addManagedGatewayWorkspace(
  port: number,
  { target, ...payload }: AddManagedGatewayWorkspaceRequest,
): Promise<GatewayManagedWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayManagedWorkspaceList>>(
      port,
      "/api/gateway/managed-workspaces",
      {
        target, method: "POST",
        timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS,
        body: JSON.stringify({
          ...payload,
          gateway_connection_id: target?.gateway_connection_id,
          create_directory: payload.create_directory ?? false,
        }),
      },
    ),
  );
}

export async function addRemoteGatewayConnection(
  port: number,
  payload: AddRemoteGatewayConnectionRequest,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      "/api/gateway/remote-gateways",
      {
        method: "POST",
        timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS,
        body: JSON.stringify(payload),
      },
    ),
  );
}

export async function setDefaultGatewayWorkspace(
  port: number, workspaceId: string, expectedDefaultWorkspaceId: string,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(await requestJson<APIResponse<GatewayWorkspaceList>>(
    port, `${gatewayWorkspacePath(workspaceId)}/default`, {
      headers: workspaceHeader(workspaceId),
      method: "PUT",
      body: JSON.stringify({ expected_default_workspace_id: expectedDefaultWorkspaceId }),
    },
  ));
}

export async function removeGatewayWorkspace(
  port: number,
  workspaceId: string,
  groupRequest?: GatewayRuntimeGroupRequest,
  force = false,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      `${gatewayWorkspacePath(workspaceId)}?force=${force}`,
      {
        headers: workspaceHeader(workspaceId),
        method: "DELETE",
        timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS,
        body: groupRequest ? JSON.stringify(groupRequest) : undefined,
      },
    ),
  );
}

export async function renameGatewayWorkspace(
  port: number,
  workspaceId: string,
  payload: UpdateGatewayWorkspaceRequest,
): Promise<GatewayWorkspaceList> {
  return updateGatewayWorkspace(port, workspaceId, payload);
}

export async function updateGatewayWorkspace(
  port: number,
  workspaceId: string,
  payload: UpdateGatewayWorkspaceRequest,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      `${gatewayWorkspacePath(workspaceId)}`,
      {
        headers: workspaceHeader(workspaceId),
        method: "PATCH",
        body: JSON.stringify(payload),
      },
    ),
  );
}

export async function reconnectGatewayWorkspace(
  port: number,
  workspaceId: string,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      `${gatewayWorkspacePath(workspaceId)}/reconnect`,
      { headers: workspaceHeader(workspaceId), method: "POST", timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function reconnectRemoteGatewayConnection(
  port: number, gatewayConnectionId: string, rePairRevision?: string,
): Promise<GatewayWorkspaceList> {
  const query = rePairRevision === undefined ? "" : `?re_pair_revision=${encodeURIComponent(rePairRevision)}`;
  return unwrapApiData(await requestJson<APIResponse<GatewayWorkspaceList>>(
    port, `/api/gateway/remote-gateways/${encodeURIComponent(gatewayConnectionId)}/reconnect${query}`,
    { method: "POST", timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
  ));
}

export async function removeRemoteGatewayConnection(port: number, gatewayConnectionId: string): Promise<GatewayWorkspaceList> {
  return unwrapApiData(await requestJson<APIResponse<GatewayWorkspaceList>>(
    port, `/api/gateway/remote-gateways/${encodeURIComponent(gatewayConnectionId)}`,
    { method: "DELETE", timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
  ));
}

export async function safeRestartManagedBackend(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  groupRequest?: GatewayRuntimeGroupRequest,
): Promise<GatewayRuntimeRestartResult> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayRuntimeRestartResult>>(
      port,
      `${gatewayWorkspacePath(target)}/runtime/restart-safe`,
      { headers: gatewayWorkspaceRequestHeaders(target), method: "POST", body: groupRequest === undefined ? undefined : JSON.stringify(groupRequest), timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function loadManagedWorkspace(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  groupRequest?: GatewayRuntimeGroupRequest,
): Promise<GatewayRuntimeStateResult> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayRuntimeStateResult>>(
      port,
      `${gatewayWorkspacePath(target)}/runtime/start`,
      { headers: gatewayWorkspaceRequestHeaders(target), method: "POST", body: groupRequest === undefined ? undefined : JSON.stringify(groupRequest), timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function unloadManagedWorkspace(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  groupRequest?: GatewayRuntimeGroupRequest,
): Promise<GatewayRuntimeStateResult> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayRuntimeStateResult>>(
      port,
      `${gatewayWorkspacePath(target)}/runtime/stop`,
      { headers: gatewayWorkspaceRequestHeaders(target), method: "POST", body: groupRequest === undefined ? undefined : JSON.stringify(groupRequest), timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function forceRestartManagedBackend(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  groupRequest?: GatewayRuntimeGroupRequest,
): Promise<GatewayRuntimeRestartResult> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayRuntimeRestartResult>>(
      port,
      `${gatewayWorkspacePath(target)}/runtime/restart-force`,
      { headers: gatewayWorkspaceRequestHeaders(target), method: "POST", body: groupRequest === undefined ? undefined : JSON.stringify(groupRequest), timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function probeExternalGatewayWorkspace(
  port: number,
  workspaceId: string,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      `${gatewayWorkspacePath(workspaceId)}/probe`,
      { headers: workspaceHeader(workspaceId), method: "POST", timeoutMs: LIFECYCLE_REQUEST_TIMEOUT_MS },
    ),
  );
}

export async function reorderGatewayWorkspaces(
  port: number,
  payload: ReorderGatewayWorkspacesRequest,
): Promise<GatewayWorkspaceList> {
  return unwrapApiData(
    await requestJson<APIResponse<GatewayWorkspaceList>>(
      port,
      "/api/gateway/workspaces/order",
      {
        method: "PUT",
        body: JSON.stringify(payload),
      },
    ),
  );
}

export async function listGatewayUiAssets(port: number, signal?: AbortSignal): Promise<GatewayUiAsset[]> {
  return normalizePageResult<GatewayUiAsset>(
    unwrapApiData(
      await requestJson<APIResponse<GatewayUiAssetList>>(
        port,
        "/api/gateway/ui-assets",
        { signal },
      ),
    ),
    "Gateway UI 资源列表",
  ).items;
}

/**
 * Gateway 背景图资源的上限，与后端 app/gateway/theme/assets.py 的 MAX_UI_ASSET_BYTES 一致。
 * 后端会先读完整个请求体再校验，数百 MB 的图片必然失败却要先传输一遍；空文件同样注定被拒。
 * 因此在发请求前按同一上限拦住并给出可读错误，绝不把注定失败的载荷发出去。
 */
const MAX_GATEWAY_UI_ASSET_BYTES = 20 * 1024 * 1024;

function assertUiAssetSize(file: File): void {
  if (file.size === 0) {
    throw new Error(t("gateway.theme.assetEmpty"));
  }
  if (file.size > MAX_GATEWAY_UI_ASSET_BYTES) {
    const limitMiB = MAX_GATEWAY_UI_ASSET_BYTES / 1024 / 1024;
    throw new Error(t("gateway.theme.assetTooLarge",
      formatNumber(file.size / 1024 / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 }),
      formatNumber(limitMiB)));
  }
}

export async function uploadGatewayUiAsset(
  port: number,
  file: File,
): Promise<GatewayUiAsset> {
  assertUiAssetSize(file);
  const body = new FormData();
  body.append("file", file);
  return unwrapApiData(
    await requestJson<APIResponse<GatewayUiAsset>>(
      port,
      "/api/gateway/ui-assets",
      { method: "POST", body },
    ),
  );
}

export async function deleteGatewayUiAsset(port: number, assetId: string): Promise<GatewayUiAsset[]> {
  return normalizePageResult<GatewayUiAsset>(
    unwrapApiData(
      await requestJson<APIResponse<GatewayUiAssetList>>(
        port,
        `/api/gateway/ui-assets/${encodeURIComponent(assetId)}`,
        { method: "DELETE" },
      ),
    ),
    "Gateway UI 资源列表",
  ).items;
}

export async function browseGatewayLocalDirectories(
  port: number,
  path?: string | null,
  target?: WorkspaceDirectoryTarget,
  basePath?: string | null,
  options?: { filesystemRoot?: boolean; showHidden?: boolean; workspaceAdd?: boolean; signal?: AbortSignal },
): Promise<GatewayDirectoryList> {
  const query = new URLSearchParams();
  if (path?.trim()) {
    query.set("path", path.trim());
  }
  if (target) query.set("gateway_connection_id", target.gateway_connection_id);
  if (basePath) query.set("base_path", basePath);
  if (options?.filesystemRoot) query.set("filesystem_root", "true");
  if (options?.showHidden === false) query.set("show_hidden", "false");
  if (options?.workspaceAdd) query.set("workspace_add", "true");
  const suffix = query.toString();
  const requestPath = `/api/gateway/local-directories${suffix ? `?${suffix}` : ""}`;
  const requestListing = async () =>
    unwrapApiData(
      await requestJson<APIResponse<GatewayDirectoryList>>(port, requestPath, { target, signal: options?.signal }),
    );
  try {
    return await requestListing();
  } catch (error) {
    if (target || !(error instanceof HttpRequestError) || error.status !== 503) throw error;
    // Vite 开发代理偶发在 Gateway 可用时返回一次 503；只对幂等目录读取重试一次，
    // 第二次仍失败则原样抛出 HttpRequestError，绝不再放大流量或吞成空结果。
    return await requestListing();
  }
}

export async function listGatewaySshConnections(
  port: number,
  signal?: AbortSignal,
): Promise<SshConnectionOptionList> {
  return unwrapApiData(
    await requestJson<APIResponse<SshConnectionOptionList>>(
      port,
      "/api/gateway/ssh-connections",
      { signal },
    ),
  );
}

export type HistoryKind = "resources" | "http" | "events";
type HistoryListener = (page?: GatewayDiagnosticHistoryDTO) => void;
const observeHistory = sharedObservation<HistoryListener, { page?: GatewayDiagnosticHistoryDTO }>(
  () => ({}), (state, listener) => listener(state.page),
);

export function watchGatewayHistory(
  port: number, target: GatewayRequestTarget,
  query: { kind: HistoryKind; windowMs: number; instanceId: string; offset: number; endMs?: number },
  signal: AbortSignal, listener: HistoryListener,
): Promise<void> {
  const params = new URLSearchParams({
    kind: query.kind, window_ms: String(query.windowMs), offset: String(query.offset), limit: String(historyPageSize),
  });
  if (target.gateway_connection_id) params.set("gateway_connection_id", target.gateway_connection_id);
  if (query.instanceId) params.set("instance_id", query.instanceId);
  if (query.endMs != null) params.set("end_ms", String(query.endMs));
  const path = `/api/gateway/diagnostics/history/stream?${params}`;
  const key = JSON.stringify([port, target.gateway_id, path]);
  return observeHistory(key, listener, signal, async (sourceSignal, state, notify) => {
    const controller = new AbortController();
    const clear = () => { state.page = undefined; notify(receive => receive()); };
    const release = onConnectionInvalidated(port, target, () => {
      clear();
      controller.abort(new Error(t("gateway.connections.accessChanged")));
    });
    try {
      await consumeRealtimeSubscription(port, () => ({
        path, headers: { "X-Backyard-Target-Gateway-Id": target.gateway_id },
      }), {
        signal: AbortSignal.any([sourceSignal, controller.signal]), target, onDisconnected: clear,
        events: {
          snapshot: defineRealtimeEvent(data => {
            if (!validateGatewayDiagnosticHistoryDTO(data) || (data as GatewayDiagnosticHistoryDTO).gateway_id !== target.gateway_id)
              throw new Error(t("gateway.history.invalid"));
            return data as GatewayDiagnosticHistoryDTO;
          }, page => {
            if (controller.signal.aborted) return;
            state.page = page;
            notify(receive => receive(page));
          }),
        },
      });
      controller.signal.throwIfAborted();
    } finally { release(); }
  });
}

export const historyPageSize = 50;
