import { describe, expect, test } from "bun:test";
import {
  buildSessionInformationDump,
  extractSessionIdFromClipboardText,
  formatSessionInformationDump,
  isSessionId,
  SESSION_INFORMATION_KIND,
} from "./sessionInformation";
import type {
  GatewayWorkspace,
  SessionInformationSnapshot,
} from "../../types/backend";

function information(): SessionInformationSnapshot {
  return {
    kind: SESSION_INFORMATION_KIND,
    schema_version: 2,
    generated_at: "2026-07-15T12:00:00Z",
    session: {
      session_id: "ses_0190f2a3b4c570008000000000000001",
      workspace_id: "ws_local",
      title: "会话信息测试",
      kind: "normal",
      parent_session_id: null,
      created_at: "2026-07-15T11:00:00Z",
      updated_at: "2026-07-15T12:00:00Z",
    },
    workspace: {
      workspace_id: "ws_local",
      name: "project",
    },
    execution: {
      job_id: null,
      status: "idle",
      current_tool: null,
      last_error: null,
    },
    trace: {
      observed_event_count: 0,
      last_event_id: null,
      last_event_type: null,
      last_event_at: null,
      truncated: false,
    },
    relations: {
      child_count: 0,
      child_ids: [],
      child_ids_truncated: false,
    },
    resources: {
      active: [],
      recent_closed: [],
      active_count: 0,
      recent_closed_count: 0,
      active_truncated: false,
      recent_closed_truncated: false,
      historical_omitted: true,
    },
    recent_errors: [],
  };
}

function gatewayWorkspace(
  connectionKind: "local" | "remote_gateway",
): GatewayWorkspace {
  return {
    gateway_id: connectionKind === "remote_gateway" ? "gateway_dev" : "gateway-test",
    workspace_id: "ws_local", name: "project", backend_url: "http://127.0.0.1:41001",
    connection_kind: connectionKind, status: "ready", active: true, managed: true,
    affected_workspace_ids: [], removable: true, system_default: false,
    runtime_action: connectionKind === "remote_gateway" ? "reconnect_remote_gateway" : "safe_restart_managed_backend",
    remote_gateways: connectionKind === "remote_gateway" ? [{
      gateway_connection_id: "remote_gateway_dev", registration_id: "b".repeat(32), gateway_id: "gateway_dev", name: "开发服务器",
      host: "192.0.2.10", port: 22, username: "developer", ssh_config_host: "dev-server",
      remote_gateway_port: 8014, restart_required: false, status: "connected", generation: 1, attempt: 0, actions: [],
    }] : [],
    services: {}, connection_error: null, checked_at: "2026-07-16T00:00:00Z",
  };
}

describe("通用会话信息", () => {
  test("本地工作区生成纯 JSON，且不输出 SSH 字段", () => {
    const dump = buildSessionInformationDump(
      information(),
      gatewayWorkspace("local"),
    );
    const text = formatSessionInformationDump(dump);
    expect(JSON.parse(text).kind).toBe(SESSION_INFORMATION_KIND);
    expect(text).not.toContain('"host"');
    expect(text).not.toContain('"ssh"');
    expect(text).not.toContain("/workspace/project");
    expect(text).not.toContain("backend_url");
    expect(text).not.toContain("storage_path");
    expect(text).toContain('"connection_error": null');
    expect(text).toContain('"historical_omitted": true');
    expect(text).not.toContain('"child_session_ids"');
  });

  test("远程 Gateway 工作区输出联邦连接信息", () => {
    const dump = buildSessionInformationDump(
      information(),
      gatewayWorkspace("remote_gateway"),
    );
    expect(dump.workspace.connection.kind).toBe("remote_gateway");
    if (dump.workspace.connection.kind !== "remote_gateway") {
      throw new Error("远程工作区没有生成 remote_gateway connection");
    }
    expect(dump.workspace.connection.gateway_id).toBe("gateway_dev");
    const text = formatSessionInformationDump(dump);
    expect(text).not.toContain("http://127.0.0.1:41001");
    expect(text).not.toContain("/workspace/project");
    expect(text).not.toContain("gateway_connection_id");
    expect(text).not.toContain("storage_path");
  });

  test("Gateway owner 缺失时明确失败", () => {
    const invalidWorkspace = gatewayWorkspace("remote_gateway");
    invalidWorkspace.gateway_id = "";
    expect(() =>
      buildSessionInformationDump(information(), invalidWorkspace),
    ).toThrow("已登记工作区缺少 Gateway／UUID 归属");
  });

  test("会话与当前后端工作区标识不一致时明确失败", () => {
    const mismatched = information();
    mismatched.session.workspace_id = "workspace_from_persisted_session";

    expect(() =>
      buildSessionInformationDump(mismatched, gatewayWorkspace("local")),
    ).toThrow("会话信息中的工作区 ID 不一致");
  });

  test("Gateway owner 必须绑定相同工作区 UUID", () => {
    const mismatched = gatewayWorkspace("local");
    mismatched.workspace_id = "other-workspace";
    expect(() => buildSessionInformationDump(information(), mismatched)).toThrow(
      "Gateway 与工作区后端 ID 不一致",
    );
  });

  test("粘贴纯会话 ID 时直接返回 ID", () => {
    expect(extractSessionIdFromClipboardText(" ses_0190f2a3b4c570008000000000000001 ")).toBe(
      "ses_0190f2a3b4c570008000000000000001",
    );
    // 非 canonical 形态（宽松旧 ID）在 UI 入口同样拒绝，不留旧 ID 别名。
    expect(() =>
      extractSessionIdFromClipboardText(" ses_direct_123 "),
    ).toThrow("既不是会话 ID");
  });

  test("粘贴通用会话信息时提取 session.id", () => {
    const text = formatSessionInformationDump(
      buildSessionInformationDump(information(), gatewayWorkspace("local")),
    );
    expect(extractSessionIdFromClipboardText(text)).toBe("ses_0190f2a3b4c570008000000000000001");
    expect(extractSessionIdFromClipboardText(`\`\`\`json\n${text}\n\`\`\``)).toBe(
      "ses_0190f2a3b4c570008000000000000001",
    );
  });

  test("不接受没有协议 kind 的任意 JSON", () => {
    expect(() =>
      extractSessionIdFromClipboardText('{"session":{"id":"ses_0190f2a3b4c570008000000000000001"}}'),
    ).toThrow("既不是会话 ID，也不是有效的通用会话信息 JSON");
  });

  test("canonical 校验器只认后端 UUIDv7 位 profile，拒绝 v4 与非法 variant", () => {
    // 后端 app/core/session_catalog_store.py:_validate_uuid_payload 只接受
    // payload[12]==="7" 且 payload[16] 落在 "89ab"；前端唯一校验器必须同口径。
    expect(isSessionId("ses_0190f2a3b4c570008000000000000001")).toBe(true);
    // 同一形态但 version 位仍是 v4：必须拒绝（这正是本次缺陷的根因）。
    expect(isSessionId("ses_0190f2a3b4c540008000000000000001")).toBe(false);
    // variant 位非法（"c" 不在 "89ab"）：必须拒绝。
    expect(isSessionId("ses_0190f2a3b4c57000c000000000000001")).toBe(false);
  });
});
