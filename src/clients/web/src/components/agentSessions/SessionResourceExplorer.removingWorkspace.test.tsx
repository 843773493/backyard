import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import {
  act,
  create,
  type ReactTestInstance,
  type ReactTestRenderer,
} from "react-test-renderer";
import type { GatewayWorkspace, WorkspaceNavigationNode } from "../../types/backend";
import {
  apiSuccessResponse,
  catalogReadResponse,
  installGatewayFetch,
  restoreGatewayTestEnvironment,
} from "../../tests/fixtures/session/gatewayEnvironment";
import { installGatewayTestWindow } from "../../tests/fixtures/session/gatewayBrowserGlobals";
import SessionResourceExplorer from "./SessionResourceExplorer";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";

const WORKSPACE_ID = "00000000-0000-0000-0000-000000000001";
const OTHER_WORKSPACE_ID = "00000000-0000-0000-0000-000000000002";
const WORKSPACE_KEY = gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: WORKSPACE_ID });

// 工作区删除期间（removingGatewayWorkspaceIds 已写入、删除请求在途）这一行的契约：
// 必须先给出可见的「正在移除」状态，并且立刻失去激活、拖拽与右键菜单能力；
// 否则用户可以对一个正在消失的工作区继续发起操作。
// 用真实 useSessionResourceExplorer + fetch 桩，不替换 hook 模块。

afterEach(restoreGatewayTestEnvironment);


function gatewayWorkspace(workspaceId: string): GatewayWorkspace {
  return {
    gateway_id: "gateway-test",
    workspace_id: workspaceId,
    parent_workspace: null,
    name: workspaceId,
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
  };
}

function navigationNode(workspaceId: string, name: string): WorkspaceNavigationNode {
  return {
    node_id: "gwn_" + workspaceId,
    kind: "workspace_ref",
    name,
    parent_node_id: null,
    workspace: { gateway_id: "gateway-test", workspace_id: workspaceId },
    position: 0,
    parent_path: null,
  } as unknown as WorkspaceNavigationNode;
}

async function mountExplorer(options: {
  workspaceId: string;
  removingWorkspaceIds: ReadonlySet<string>;
  onOpenWorkspaceMenu: (workspace: GatewayWorkspace, x: number, y: number) => void;
  onCreateCatalogSession: (workspaceId: string, workspaceName: string) => void;
}): Promise<ReactTestRenderer> {
  installGatewayTestWindow(8014);
  installGatewayFetch((request) => {
    if (request.path.includes("/api/gateway/workspace-navigation")) {
      return apiSuccessResponse({
        revision: "navigation",
        nodes: [navigationNode(options.workspaceId, "目标工作区")],
      });
    }
    if (request.path.includes("/api/v1/session-catalog/children")) {
      return catalogReadResponse(request, {
        revision: "catalog",
        catalog_revision: 3,
        parent_node_id: null,
        items: [],
        cursor: null,
        total: 0,
      });
    }
    return undefined;
  });

  let tree!: ReactTestRenderer;
  await act(async () => {
    tree = create(
      <SessionResourceExplorer
        apiPort={8014}
        workspaces={[gatewayWorkspace(options.workspaceId)]}
        activeWorkspaceId={null}
        currentSessionId=""
        currentSessionWorkspaceId={null}
        selectedSessionKey={null}
        searchOpen={false}
        searchQuery=""
        workspaceSwitching={false}
        removingWorkspaceIds={options.removingWorkspaceIds}
        onActivateWorkspace={async () => undefined}
        onSetWorkspaceParent={async () => undefined}
        onRefreshWorkspaceSessions={async () => undefined}
        onCreateCatalogSession={options.onCreateCatalogSession}
        onSessionFolderDeleted={async () => undefined}
        catalogRefreshVersions={new Map()}
        onSelectSession={() => undefined}
        onCloseSearch={() => undefined}
        onStatusChange={() => undefined}
        onOpenDiagnostic={() => undefined}
        onOpenWorkspaceMenu={options.onOpenWorkspaceMenu}
        onOpenSessionMenu={() => undefined}
        activeJobIdsBySession={new Map()}
        unreadSessionKeys={new Set()}
        onRequestAddWorkspace={() => undefined}
        onOpenConnectionManager={() => undefined}
        onReconnectWorkspace={async () => undefined}
        onManageBackend={async () => undefined}
      />,
    );
    await new Promise<void>((resolve) => setTimeout(resolve, 20));
  });
  return tree;
}

function workspaceRow(tree: ReactTestRenderer): ReactTestInstance {
  return tree.root.find((instance) => instance.type === "div"
    && instance.props["data-testid"]?.startsWith("workspace-node-"));
}

describe("删除中的工作区在资源树里必须可见且不可交互", () => {
  test("删除中：显示正在移除，禁用激活与拖拽，右键不再打开工作区菜单", async () => {
    let menuCalls = 0;
    const tree = await mountExplorer({
      workspaceId: WORKSPACE_ID,
      removingWorkspaceIds: new Set([WORKSPACE_KEY]),
      onCreateCatalogSession: () => { throw new Error("正在移除的工作区不能新建会话"); },
      onOpenWorkspaceMenu: () => {
        menuCalls += 1;
      },
    });
    const row = workspaceRow(tree);

    expect(JSON.stringify(tree.toJSON())).toContain("正在移除");
    expect(row.props.className).toContain("removing");
    expect(row.props.draggable).toBe(false);
    expect(row.findByProps({ "aria-label": "展开工作区 目标工作区" }).props.disabled).toBe(true);
    expect(row.findAllByType("button")).toHaveLength(1);

    await act(async () => {
      row.props.onContextMenu({
        preventDefault: () => undefined,
        stopPropagation: () => undefined,
        clientX: 5,
        clientY: 6,
      });
    });
    expect(menuCalls).toBe(0);
  });

  test("就绪：仍可展开、拖拽和打开菜单，并可在当前行所属的工作区创建会话", async () => {
    let menuCalls = 0;
    const createdIn: Array<[string, string]> = [];
    const tree = await mountExplorer({
      workspaceId: OTHER_WORKSPACE_ID,
      removingWorkspaceIds: new Set<string>(),
      onCreateCatalogSession: (workspaceId, name) => createdIn.push([workspaceId, name]),
      onOpenWorkspaceMenu: () => {
        menuCalls += 1;
      },
    });
    const row = workspaceRow(tree);

    expect(JSON.stringify(tree.toJSON())).not.toContain("正在移除");
    expect(row.props.className).not.toContain("removing");
    expect(row.props.draggable).toBe(true);
    expect(row.findByProps({ "aria-label": "展开工作区 目标工作区" }).props.disabled).toBe(false);
    expect(row.findAllByProps({ className: "session-resource-workspace-meta" })).toHaveLength(0);
    const createSession = row.findByProps({ "aria-label": "新建会话" });
    act(() => createSession.props.onClick());
    expect(createdIn).toEqual([[gatewayWorkspaceKey(gatewayWorkspace(OTHER_WORKSPACE_ID)), "目标工作区"]]);
    expect(row.findByProps({ "aria-label": "展开工作区 目标工作区" }).props["aria-expanded"]).toBe(false);

    await act(async () => {
      row.props.onContextMenu({
        preventDefault: () => undefined,
        stopPropagation: () => undefined,
        clientX: 5,
        clientY: 6,
      });
    });
    expect(menuCalls).toBeGreaterThan(0);
  });
});
