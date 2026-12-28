import type {
  McpServiceRouteDTO, McpRegistrationRequestDTO, McpRegistrationResponseDTO, McpAuthorizationCallbackDTO, McpAuthorizationResponseDTO, McpConnectionOperationDTO,
  McpConnectionOperationListResponseDTO, McpConnectionOperationResponseDTO, McpServerDTO, McpServerListResponseDTO,
  McpPrivateHeaderRefDTO, McpPrivateHeaderWriteRequestDTO, McpPrivateHeaderWriteResponseDTO,
} from "@backyard/protocol/json/workspace/v2/public";
import type { GatewayWorkspaceRequestTarget } from "./workspaceIdentity";
import { gatewayWorkspaceRequestHeaders, requestJson, unwrapApiData } from "./http";

import { consumeRealtimeSubscription } from "./stream/realtime";
import { defineRealtimeEvent, type RealtimeFrame } from "../../../../shared/realtime.js";
import {
  validateMcpServerListResponseDTO, validateMcpConnectionOperationListResponseDTO, validateMcpConnectionOperationResponseDTO,
} from "../../../../shared/sseRuntimeValidators.js";

export type { McpConnectionOperationDTO, McpServerDTO };

type McpResponse = McpRegistrationResponseDTO | McpServerListResponseDTO | McpConnectionOperationListResponseDTO | McpConnectionOperationResponseDTO | McpAuthorizationResponseDTO
  | McpPrivateHeaderWriteResponseDTO;

async function request<T extends McpResponse>(port: number, target: GatewayWorkspaceRequestTarget, path: string, init: RequestInit = {}): Promise<T> {
  const { gateway_id, workspace_id } = target;
  const response = await requestJson<T>(port, `/api/v1/mcp/${path}`, {
    ...init, headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store",
  });
  if (response.protocol_version !== 1 || response.target?.kind !== "workspace") {
    throw new Error("MCP 管理响应的协议版本或目标类型不受支持");
  }
  if (response.target.gateway_id !== gateway_id || response.target.workspace_id !== workspace_id) {
    throw new Error("MCP 管理响应不属于请求的 Gateway／工作区");
  }
  return response;
}

export async function requestMcpRegistration(target: GatewayWorkspaceRequestTarget, intent: McpRegistrationRequestDTO,
  phase: "preview" | "submit" | "receipt", signal: AbortSignal) {
  const path = phase === "receipt" ? `registrations/${encodeURIComponent(intent.operation_id)}`
    : phase === "preview" ? "registrations/preview" : "registrations";
  const response = await request<McpRegistrationResponseDTO>(0, target, path,
    phase === "receipt" ? { signal } : { method: "POST", body: JSON.stringify(intent), signal });
  const data = unwrapApiData({ ...response, data: response.data ?? null });
  if (!data.server_id || !data.preview_id || data.action !== intent.action ||
      (intent.server_id && data.server_id !== intent.server_id) || (intent.preview_id && data.preview_id !== intent.preview_id)) {
    throw new Error("MCP 注册响应与本次操作不匹配");
  }
  return data;
}

export async function getMcpCatalog(port: number, target: GatewayWorkspaceRequestTarget, { refresh = true, signal }: { refresh?: boolean; signal?: AbortSignal } = {}) {
  const response = await request<McpServerListResponseDTO>(port, target, `servers?refresh=${refresh}`, { signal });
  if (!/^sha256:[0-9a-f]{64}$/.test(response.catalog_revision) || !Number.isSafeInteger(response.catalog_generation) || response.catalog_generation < 1) {
    throw new Error("MCP 管理响应缺少有效目录 revision／generation");
  }
  unwrapApiData(response);
  return response;
}

export async function listMcpOperations(port: number, target: GatewayWorkspaceRequestTarget, signal?: AbortSignal) {
  return unwrapApiData(await request<McpConnectionOperationListResponseDTO>(port, target, "connection-operations", { signal }));
}

export async function submitMcpOperation(port: number, target: GatewayWorkspaceRequestTarget, serverId: string, action: "connect" | "disconnect", signal: AbortSignal, service_route?: McpServiceRouteDTO) {
  const response = await request<McpConnectionOperationResponseDTO>(port, target, "connection-operations", {
    method: "POST", body: JSON.stringify({ operation_id: crypto.randomUUID(), server_id: serverId, action, service_route }), signal,
  });
  return unwrapApiData({ ...response, data: response.data ?? null });
}

export async function cancelMcpOperation(port: number, target: GatewayWorkspaceRequestTarget, operationId: string, signal: AbortSignal) {
  const response = await request<McpConnectionOperationResponseDTO>(port, target, `connection-operations/${encodeURIComponent(operationId)}/cancel`, { method: "POST", signal });
  return unwrapApiData({ ...response, data: response.data ?? null });
}

export async function getMcpAuthorization(port: number, target: GatewayWorkspaceRequestTarget, operationId: string, signal: AbortSignal) {
  const response = await request<McpAuthorizationResponseDTO>(port, target, `connection-operations/${encodeURIComponent(operationId)}/authorization`, { signal });
  return unwrapApiData({ ...response, data: response.data ?? null });
}

export async function completeMcpAuthorization(port: number, target: GatewayWorkspaceRequestTarget, operationId: string, callback: McpAuthorizationCallbackDTO, signal: AbortSignal) {
  const response = await request<McpConnectionOperationResponseDTO>(port, target, `connection-operations/${encodeURIComponent(operationId)}/callback`, {
    method: "POST", body: JSON.stringify(callback), signal,
  });
  return unwrapApiData({ ...response, data: response.data ?? null });
}

export async function writeMcpPrivateHeader(port: number, target: GatewayWorkspaceRequestTarget, payload: McpPrivateHeaderWriteRequestDTO, signal?: AbortSignal): Promise<McpPrivateHeaderRefDTO> {
  const response = await request<McpPrivateHeaderWriteResponseDTO>(port, target, "private-headers", {
    method: "POST", body: JSON.stringify(payload), signal,
  });
  const reference = unwrapApiData({ ...response, data: response.data ?? null });
  if (reference.kind !== "mcp_private_header" || reference.gateway_id !== target.gateway_id || reference.workspace_id !== target.workspace_id
    || reference.server_id !== payload.server_id || reference.header_name.toLowerCase() !== payload.header_name.toLowerCase()
    || reference.endpoint !== payload.endpoint) {
    throw new Error("MCP 私有 Header 写入响应不属于本次目标或请求");
  }
  return reference;
}

/** 重连读取当前基线，连接操作变化只更新一个已配置的 Server。 */
export async function watchMcpCatalog(port: number, target: GatewayWorkspaceRequestTarget, signal: AbortSignal,
  handlers: {
    disconnected?: () => void;
    servers: (value: McpServerListResponseDTO) => void;
    operations: (value: McpConnectionOperationListResponseDTO) => void;
    operation: (value: McpConnectionOperationResponseDTO) => void;
  },
): Promise<void> {
  const validators = { servers: validateMcpServerListResponseDTO, operations: validateMcpConnectionOperationListResponseDTO,
    operation: validateMcpConnectionOperationResponseDTO };
  const decode = (data: unknown, frame: RealtimeFrame) => {
    if (!validators[frame.event as keyof typeof validators](data)) throw new Error('MCP 事件不符合公开合同');
    const snapshot = data as McpServerListResponseDTO | McpConnectionOperationListResponseDTO | McpConnectionOperationResponseDTO;
    if (snapshot.target?.gateway_id !== target.gateway_id || snapshot.target.workspace_id !== target.workspace_id)
      throw new Error('MCP 事件不属于请求的 Gateway／工作区');
    return snapshot;
  };
  await consumeRealtimeSubscription(port, () => ({ path: '/api/v1/mcp/events', headers: gatewayWorkspaceRequestHeaders(target) }), {
    signal, onDisconnected: handlers.disconnected, events: {
      servers: defineRealtimeEvent(decode, value => handlers.servers(value as McpServerListResponseDTO)),
      operations: defineRealtimeEvent(decode, value => handlers.operations(value as McpConnectionOperationListResponseDTO)),
      operation: defineRealtimeEvent(decode, value => handlers.operation(value as McpConnectionOperationResponseDTO)),
    },
  });
  if (!signal.aborted) throw new Error('MCP 目录观察流已结束');
}
