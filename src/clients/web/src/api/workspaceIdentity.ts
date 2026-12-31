import type { GatewayWorkspace } from "../types/backend";

export type GatewayWorkspaceRequestTarget = Pick<GatewayWorkspace, "gateway_id" | "workspace_id"> & { gateway_connection_id?: string };

export type WorkspaceRequestSelection = string | GatewayWorkspaceRequestTarget;

/** 稳定资源归属与可选连接路由；未指定工作区时管理 Gateway 本身。 */
export type GatewayRequestTarget = Readonly<
  Pick<GatewayWorkspaceRequestTarget, "gateway_id" | "gateway_connection_id">
  & Partial<Pick<GatewayWorkspaceRequestTarget, "workspace_id">>
>;

/** 仅区分到达 Gateway 的路径，不包含任何工作区或凭据。 */
export function gatewayRequestKey(target: Pick<GatewayRequestTarget, "gateway_id" | "gateway_connection_id">): string {
  return JSON.stringify([target.gateway_id, target.gateway_connection_id]);
}

export interface WorkspaceOwner {
  gatewayId: string;
  workspaceId: string;
}

export { workspaceResourceUri, runtimeResourceUri } from "../../../shared/web-ui/attach/resourceUri.js";
import { workspaceResourceUri } from "../../../shared/web-ui/attach/resourceUri.js";

export function catalogResourceUri(owner: WorkspaceOwner, kind: "session" | "folder", id: string): string {
  return `${workspaceResourceUri(owner)}/resources/${kind}/${id}`;
}

export type WorkspaceRouteOwner = WorkspaceOwner & { gatewayConnectionId?: string };

/** 请求范围可携临时连接，资源 URI、持久状态和导航仍使用稳定 owner。 */
export function workspaceRequestKey(target: GatewayWorkspaceRequestTarget | WorkspaceRouteOwner): string {
  const owner = "gateway_id" in target ? gatewayWorkspaceOwner(target) : target;
  const route = "gateway_id" in target ? target.gateway_connection_id : target.gatewayConnectionId;
  if (!route) return gatewayWorkspaceKey(owner);
  return JSON.stringify([owner.gatewayId, owner.workspaceId, route]);
}

export function workspaceRequestTargetFromKey(key: string): GatewayWorkspaceRequestTarget {
  const value: unknown = JSON.parse(key);
  if (!Array.isArray(value) || (value.length !== 2 && value.length !== 3)
    || !value.every(item => typeof item === "string" && item.trim())) {
    throw new Error("工作区选择缺少完整 Gateway／UUID 归属，请从工作区导航重新选择");
  }
  const [gateway_id, workspace_id, gateway_connection_id] = value as string[];
  return { gateway_id, workspace_id, ...(gateway_connection_id ? { gateway_connection_id } : {}) };
}

/** 仅供展示选择和内存 Map 使用；线上字段始终是原生 Gateway ID 与 UUID。 */
export function gatewayWorkspaceKey(workspace: GatewayWorkspaceRequestTarget | WorkspaceOwner): string {
  const owner = "gateway_id" in workspace ? gatewayWorkspaceOwner(workspace) : workspace;
  if (!owner.gatewayId?.trim() || !owner.workspaceId?.trim()) throw new Error("工作区缺少完整 Gateway／UUID 归属");
  return JSON.stringify([owner.gatewayId, owner.workspaceId]);
}

export function nullableGatewayWorkspaceKey(workspace: GatewayWorkspaceRequestTarget | null | undefined): string | null {
  return workspace ? gatewayWorkspaceKey(workspace) : null;
}

/** 默认角色属于入口 Gateway；远端投影只能经显式目标或活动工作区寻址。 */
export function localDefaultWorkspaceKey(workspaces: readonly GatewayWorkspace[]): string | null {
  return nullableGatewayWorkspaceKey(workspaces.find(workspace => workspace.connection_kind === "local" && workspace.system_default));
}

export function workspaceOwnerFromKey(key: string): WorkspaceOwner {
  return gatewayWorkspaceOwner(workspaceRequestTargetFromKey(key));
}

export function gatewayWorkspaceOwner(workspace: GatewayWorkspaceRequestTarget): WorkspaceOwner {
  if (!workspace.gateway_id?.trim() || !workspace.workspace_id?.trim()) throw new Error("已登记工作区缺少 Gateway／UUID 归属");
  return { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id };
}

export function requireGatewayWorkspaceRequestTarget<T extends GatewayWorkspaceRequestTarget>(
  workspaces: readonly T[], selection: string | WorkspaceRouteOwner,
): T & GatewayWorkspaceRequestTarget {
  const request = typeof selection === "string" ? workspaceRequestTargetFromKey(selection) : {
    gateway_id: selection.gatewayId, workspace_id: selection.workspaceId, gateway_connection_id: selection.gatewayConnectionId,
  };
  const owner = gatewayWorkspaceOwner(request);
  const targets = workspaces.filter(workspace => workspace.gateway_id === owner.gatewayId && workspace.workspace_id === owner.workspaceId);
  const [target] = targets;
  if (!target || targets.length !== 1) throw new Error("目标 Gateway／UUID 缺少唯一已登记工作区");
  const connection = request.gateway_connection_id;
  return connection ? { ...target, gateway_connection_id: connection } : target;
}
