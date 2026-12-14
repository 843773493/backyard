import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { buildVisibleWorkspaceTree } from "../../components/agentSessions/agentSessionsUtils";
import type { GatewayWorkspace } from "../../types/backend";

function workspace(
  workspaceId: string,
  parentWorkspaceId: string | null = null,
): GatewayWorkspace {
  return {
    gateway_id: "gateway-test",
    workspace_id: workspaceId,
    parent_workspace: parentWorkspaceId ? { gateway_id: "gateway-test", workspace_id: parentWorkspaceId } : null,
    name: workspaceId,
    backend_url: "http://127.0.0.1:8010",
    connection_kind: "local",
    status: "ready",
    active: false,
    managed: true,
    affected_workspace_ids: [],
    removable: true,
    system_default: false,
    runtime_action: "safe_restart_managed_backend",
    remote_gateways: [],
    services: {},
    checked_at: "2026-07-17T00:00:00Z",
  };
}

const parent = workspace("gw_parent");
const child = workspace("gw_child", "gw_parent");
const sibling = workspace("gw_sibling");
const expanded = buildVisibleWorkspaceTree(
  [parent, child, sibling],
  new Set(),
);
if (
  expanded.map((node) => `${node.workspace.workspace_id}:${node.depth}`).join(",")
  !== "gw_parent:0,gw_child:1,gw_sibling:0"
) {
  throw new Error("工作区树未按父子关系和原始顺序展开");
}

const collapsed = buildVisibleWorkspaceTree(
  [parent, child, sibling],
  new Set([gatewayWorkspaceKey(parent)]),
);
if (
  collapsed.map((node) => node.workspace.workspace_id).join(",")
  !== "gw_parent,gw_sibling"
) {
  throw new Error("折叠父工作区后仍显示子工作区");
}
