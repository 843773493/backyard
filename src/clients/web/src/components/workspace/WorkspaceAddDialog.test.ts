import { describe, expect, test } from "bun:test";

import type { GatewayWorkspace } from "../../types/backend";
import { buildWorkspaceAddGatewayChoices } from "./workspaceAddDialog/gatewayChoices";

function createWorkspace(
  overrides: Partial<GatewayWorkspace>,
): GatewayWorkspace {
  return {
    gateway_id: "gateway-test",
    workspace_id: "workspace-1",
    name: "workspace",
    backend_url: "http://127.0.0.1:8010",
    connection_kind: "local",
    status: "ready",
    active: false,
    managed: true,
    affected_workspace_ids: [],
    removable: true,
    system_default: false,
    remote_gateways: [],
    services: {},
    checked_at: "2026-07-30T00:00:00Z",
    ...overrides,
  };
}

describe("工作区设备选项", () => {
  test("本机使用用户可理解的名称和可用状态", () => {
    const [local] = buildWorkspaceAddGatewayChoices([createWorkspace({})]);

    expect(local).toEqual({
      key: "local",
      kind: "local",
      name: "当前电脑",
      detail: "",
      status: "ready",
    });
  });

  test("远程设备优先使用 SSH 别名并始终展示登录地址", () => {
    const choices = buildWorkspaceAddGatewayChoices([
      createWorkspace({
        connection_kind: "remote_gateway",
        remote_gateways: [{ gateway_connection_id: "connection-1", registration_id: "1".repeat(32), gateway_id: "gateway-1", name: "127.0.0.1", host: "127.0.0.1", port: 22222, username: "backyard", ssh_config_host: "backyard-gateway-e2e", remote_gateway_port: 8014, restart_required: false, status: "connected", generation: 1, attempt: 0, actions: [] }],
      }),
    ]);

    expect(choices[1]).toEqual({
      key: "connection-1",
      target: { gateway_id: "gateway-1", gateway_connection_id: "connection-1" },
      kind: "remote",
      name: "backyard-gateway-e2e",
      detail: "backyard@127.0.0.1:22222",
      status: "ready",
    });
  });

  test("没有别名和自定义名时使用 user@host，连接失败时标为离线", () => {
    const choices = buildWorkspaceAddGatewayChoices([
      createWorkspace({
        connection_kind: "remote_gateway",
        connection_error: "SSH 握手超时",
        remote_gateways: [{ gateway_connection_id: "connection-2", registration_id: "2".repeat(32), gateway_id: "gateway-2", name: "10.0.0.8", host: "10.0.0.8", port: 22, username: "dev", remote_gateway_port: 8014, restart_required: false, status: "connected", generation: 1, attempt: 0, actions: [] }],
      }),
    ]);

    expect(choices[1]).toEqual({
      key: "connection-2",
      target: { gateway_id: "gateway-2", gateway_connection_id: "connection-2" },
      kind: "remote",
      name: "dev@10.0.0.8",
      detail: "dev@10.0.0.8:22",
      status: "offline",
    });
  });
});
