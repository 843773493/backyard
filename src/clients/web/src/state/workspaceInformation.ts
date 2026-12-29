import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../api/workspaceIdentity";
import type { GatewayWorkspace } from "../types/backend";

export const WORKSPACE_INFORMATION_KIND =
  "backyard_workspace_information" as const;

export interface WorkspaceInformationDump {
  kind: typeof WORKSPACE_INFORMATION_KIND;
  schema_version: 2;
  generated_at: string;
  workspace: {
    gateway_id: string;
    workspace_id: string;
    parent_workspace: GatewayWorkspace["parent_workspace"];
    child_workspaces: Array<{ gateway_id: string; workspace_id: string }>;
    name: string;
    connection_kind: GatewayWorkspace["connection_kind"];
    backend_url: string;
    active: boolean;
    status: GatewayWorkspace["status"];
    managed: boolean;
    removable: boolean;
    system_default: boolean;
    remote_gateways: GatewayWorkspace["remote_gateways"];
    connection_error: string | null;
  };
}

export function buildWorkspaceInformationDump(
  workspace: GatewayWorkspace,
  workspaces: GatewayWorkspace[],
): WorkspaceInformationDump {
  return {
    kind: WORKSPACE_INFORMATION_KIND,
    schema_version: 2,
    generated_at: new Date().toISOString(),
    workspace: {
      gateway_id: workspace.gateway_id,
      workspace_id: workspace.workspace_id,
      parent_workspace: workspace.parent_workspace ?? null,
      child_workspaces: workspaces
        .filter(
          (candidate) =>
            nullableGatewayWorkspaceKey(candidate.parent_workspace) === gatewayWorkspaceKey(workspace),
        )
        .map(({ gateway_id, workspace_id }) => ({ gateway_id, workspace_id })),
      name: workspace.name,
      connection_kind: workspace.connection_kind,
      backend_url: workspace.backend_url,
      active: workspace.active,
      status: workspace.status,
      managed: workspace.managed,
      removable: workspace.removable,
      system_default: workspace.system_default,
      remote_gateways: workspace.remote_gateways,
      connection_error: workspace.connection_error ?? null,
    },
  };
}

export function formatWorkspaceInformationDump(
  information: WorkspaceInformationDump,
): string {
  return JSON.stringify(information, null, 2);
}
