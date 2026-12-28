import { describe, expect, test } from "bun:test";

import type { GatewayWorkspace } from "../../types/backend";
import {
  sessionCatalogHoverTitle,
  workspaceFailurePresentation,
  workspaceStatusPresentation,
} from "./agentSessionsUtils";

function workspace(overrides: Partial<GatewayWorkspace>): GatewayWorkspace {
  return {
    gateway_id: "gateway-test",
    workspace_id: "gw_test",
    parent_workspace: null,
    name: "home",
    backend_url: "http://127.0.0.1:9000",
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
    connection_error: null,
    checked_at: "2026-07-31T00:00:00Z",
    ...overrides,
  };
}

describe("工作区故障展示", () => {
  test("远程连接异常显示对应的工作区摘要", () => {
    const remote = workspace({
      connection_kind: "remote_gateway",
      status: "offline",
      runtime_action: "reconnect_remote_gateway",
      connection_error: "LookupError: 远程 Gateway 隧道尚未连接: rgw_secret",
      remote_gateways: [{ gateway_connection_id: "rgw_secret", registration_id: "a".repeat(32), gateway_id: "gateway_remote", name: "GPU Gateway", host: "10.0.0.8", port: 22, username: "user", ssh_config_host: "gpu-dev", remote_gateway_port: 8014, restart_required: false, status: "connected", generation: 1, attempt: 0, actions: [] }],
    });

    expect(workspaceFailurePresentation(remote)).toEqual({
      title: "无法读取远程工作区",
      message: "远程 Gateway“gpu-dev”当前未连接或暂时不可用。",
    });
    expect(workspaceStatusPresentation(remote)).toEqual({
      label: "连接失败",
      title: `远程 Gateway“gpu-dev”当前未连接。\n技术详情：${remote.connection_error}`,
    });
  });

  test("本地已停止工作区显示明确状态而不是无语义红点", () => {
    const local = workspace({ status: "offline" });

    expect(workspaceStatusPresentation(local)).toEqual({
      label: "后端离线",
      title: "后端当前离线。打开「管理后端」查看运行状态。",
    });
  });

  test("就绪工作区不显示状态徽标", () => {
    expect(workspaceStatusPresentation(workspace({ status: "ready" }))).toBeNull();
  });

  test("导航索引残留但工作区已不在 Gateway 列表时显式标记已不可用", () => {
    expect(workspaceStatusPresentation(undefined)).toEqual({
      label: "已不可用",
      title: "该工作区已不在 Gateway 列表中，可能已被移除或尚未从 Gateway 同步。",
    });
  });
});

describe("会话目录时间展示", () => {
  test("会话悬停说明包含名称与完整更新日期时间", () => {
    const title = sessionCatalogHoverTitle({
      name: "这是重启后的前端",
      updated_at: "2026-08-12T10:23:44Z",
    });

    expect(title).toStartWith("这是重启后的前端\n更新时间：");
    expect(title).toContain("2026/08/12");
    expect(title).toMatch(/\d{2}:23:44/u);
    expect(sessionCatalogHoverTitle({ name: "尚无时间" })).toBe("尚无时间");
  });
});
