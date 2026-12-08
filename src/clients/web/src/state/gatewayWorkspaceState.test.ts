import { gatewayWorkspaceKey } from "../api/workspaceIdentity";
import {
  applyGatewayWorkspaceListAfterRemoval,
  withFreshGatewayWorkspaceList,
} from "./gatewayWorkspaceState";
import type { GatewayWorkspace, Session } from "../types/backend";

const key = (workspaceId: string) => gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: workspaceId });

function workspace(workspaceId: string, active: boolean): GatewayWorkspace {
  return {
    gateway_id: "gateway-test",
    workspace_id: workspaceId,
    name: workspaceId,
    backend_url: "http://127.0.0.1:8010",
    connection_kind: "local",
    status: "ready",
    active,
    managed: false,
    affected_workspace_ids: [],
    removable: true,
    system_default: false,
    runtime_action: "probe_external_backend",
    config_reload: {
      available: true,
      healthy: true,
      restart_required: false,
      changed_sections: [],
      applied_paths: [],
      deferred_paths: [],
      layer_digests: {},
    },
    remote_gateways: [],
    services: {},
    checked_at: "2026-07-16T00:00:00Z",
  };
}

function session(sessionId: string): Session {
  return {
    session_id: sessionId,
    workspace_id: "workspace",
    resource_identity: `fixture-${sessionId}`,
    uri: `boxteam://workspace/workspace/resources/session/${sessionId}`,
    scope: "workspace",
    title: sessionId,
    title_source: "user",
    parent_session_id: null,
    archived_at: undefined,
    created_at: "2026-07-13T00:00:00Z",
    updated_at: "2026-07-13T00:00:00Z",
  };
}

{
  const keptSession = session("kept-session");
  const removedSession = session("removed-session");
  const previous = {
    gatewayWorkspaces: [workspace("kept", true), workspace("removed", false)],
    activeGatewayWorkspaceId: key("kept"),
    sessionsByWorkspace: new Map([
      [key("kept"), [keptSession]],
      [key("removed"), [removedSession]],
    ]),
    sessionGatewayWorkspaceById: new Map([
      ["kept:kept-session", key("kept")],
      ["removed:removed-session", key("removed")],
    ]),
    removingGatewayWorkspaceIds: new Set([key("removed")]),
    gatewayError: "旧错误",
    error: "旧错误",
    status: "正在删除工作区",
    unrelatedValue: "保持不变",
  };

  const next = applyGatewayWorkspaceListAfterRemoval(previous, key("removed"), {
    active_workspace: { gateway_id: "gateway-test", workspace_id: "kept" },
    items: [workspace("kept", true)],
  }, true);

  if (next.gatewayWorkspaces.map((item) => item.workspace_id).join(",") !== "kept") {
    throw new Error("删除后未采用后端返回的完整工作区列表");
  }
  if ([...next.sessionsByWorkspace.keys()].join(",") !== key("kept")) {
    throw new Error("删除后未清理目标工作区的会话缓存");
  }
  if ([...next.sessionGatewayWorkspaceById.values()].join(",") !== key("kept")) {
    throw new Error("删除后未清理目标工作区的会话索引");
  }
  if (next.removingGatewayWorkspaceIds.size !== 0) {
    throw new Error("删除成功后仍保留正在删除标记");
  }
  if (next.gatewayError !== null || next.error !== null) {
    throw new Error("删除成功后未清理旧错误");
  }
  if (next.status !== "工作区已删除") {
    throw new Error("删除成功状态错误");
  }
  if (next.unrelatedValue !== "保持不变") {
    throw new Error("删除局部状态时修改了无关状态");
  }
}

{
  // 写入服务端确认的新列表时必须同时清除失效标记，否则过期提示会残留成假阳性。
  const staleSlice: { gatewayWorkspacesStale: boolean; gatewayWorkspaces: GatewayWorkspace[] } = {
    gatewayWorkspacesStale: true,
    gatewayWorkspaces: [],
  };
  const next = withFreshGatewayWorkspaceList(
    staleSlice,
    [workspace("fresh", true)],
  );
  if (next.gatewayWorkspacesStale !== false) {
    throw new Error("写入新工作区列表后未清除失效标记");
  }
  if (next.gatewayWorkspaces.map((item) => item.workspace_id).join(",") !== "fresh") {
    throw new Error("写入新工作区列表后未采用新列表");
  }
}
