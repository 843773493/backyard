import { afterEach, expect, test } from "bun:test";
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
import { flushReactEffects } from "../../tests/fixtures/session/asyncControl";
import SessionResourceExplorer from "./SessionResourceExplorer";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { sessionScopeKey } from "../../state/session/sessionScope";

const WORKSPACE_ID = "00000000-0000-0000-0000-000000000001";
const WORKSPACE_KEY = gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: WORKSPACE_ID });
const FOLDER_NODE_ID = "gwn_folder";
const CATALOG_FOLDER_ID = "ses_folder";
const RUNNING_SESSION_ID = "ses_running";
const UNREAD_SESSION_ID = "ses_unread";

afterEach(restoreGatewayTestEnvironment);

function navigationFolder(): WorkspaceNavigationNode {
  return {
    node_id: FOLDER_NODE_ID, kind: "workspace_folder", name: "项目", parent_node_id: null, position: 0,
  } as unknown as WorkspaceNavigationNode;
}

function navigationWorkspace(): WorkspaceNavigationNode {
  return {
    node_id: "gwn_workspace", kind: "workspace_ref", name: "目标工作区", parent_node_id: FOLDER_NODE_ID,
    workspace: { gateway_id: "gateway-test", workspace_id: WORKSPACE_ID }, position: 0,
  } as unknown as WorkspaceNavigationNode;
}

function gatewayWorkspace(): GatewayWorkspace {
  return { gateway_id: "gateway-test", workspace_id: WORKSPACE_ID, parent_workspace: null, name: "目标工作区",
    backend_url: "http://127.0.0.1:9000", connection_kind: "local", status: "ready", active: false, managed: true,
    affected_workspace_ids: [], removable: true, system_default: false,
    runtime_action: "safe_restart_managed_backend", remote_gateways: [], services: {}, connection_error: null,
    checked_at: "2026-07-31T00:00:00Z" };
}

function sessionNode(sessionId: string, name: string, parentNodeId: string | null = null) {
  return {
    node_id: sessionId, session_id: sessionId, kind: "session", name,
    parent_node_id: parentNodeId, has_children: false, node_revision: 1,
  };
}

/** 展开工作区／目录后加载会话分支；外层文件夹节点固定带一个目录和一个会话。 */
async function mountExplorer(): Promise<ReactTestRenderer> {
  installGatewayTestWindow(80_142);
  installGatewayFetch((request) => {
    if (request.path.includes("/api/gateway/workspace-navigation")) {
      return apiSuccessResponse({ revision: "navigation", nodes: [navigationFolder(), navigationWorkspace()] });
    }
    const folderNode = { node_id: CATALOG_FOLDER_ID, folder_id: CATALOG_FOLDER_ID, kind: "folder", name: "目录", has_children: true, node_revision: 1 };
    if (request.path.endsWith("/session-catalog/export")) {
      return catalogReadResponse(request, {
        revision: "catalog", catalog_revision: 3,
        items: [
          folderNode,
          sessionNode(RUNNING_SESSION_ID, "运行会话"),
          sessionNode(UNREAD_SESSION_ID, "待看会话", CATALOG_FOLDER_ID),
        ],
      });
    }
    if (!request.path.includes("/api/v1/session-catalog/children")) return undefined;
    const parentNodeId = new URL(request.url, "http://localhost").searchParams.get("parent_node_id");
    if (parentNodeId === CATALOG_FOLDER_ID) {
      return catalogReadResponse(request, {
        revision: "catalog", catalog_revision: 3, parent_node_id: CATALOG_FOLDER_ID,
        items: [sessionNode(UNREAD_SESSION_ID, "待看会话", CATALOG_FOLDER_ID)], cursor: null, total: 1,
      });
    }
    return catalogReadResponse(request, {
      revision: "catalog", catalog_revision: 3, parent_node_id: null,
      items: [
        folderNode,
        sessionNode(RUNNING_SESSION_ID, "运行会话"),
      ],
      cursor: null, total: 2,
    });
  });

  let tree!: ReactTestRenderer;
  await act(async () => {
    tree = create(
      <SessionResourceExplorer
        apiPort={80_142}
        workspaces={[gatewayWorkspace()]}
        activeWorkspaceId={null}
        currentSessionId=""
        currentSessionWorkspaceId={null}
        selectedSessionKey={null}
        searchOpen={false}
        searchQuery=""
        workspaceSwitching={false}
        removingWorkspaceIds={new Set()}
        onActivateWorkspace={async () => undefined}
        onSetWorkspaceParent={async () => undefined}
        onRefreshWorkspaceSessions={async () => undefined}
        onCreateCatalogSession={() => undefined}
        onSessionFolderDeleted={async () => undefined}
        catalogRefreshVersions={new Map()}
        onSelectSession={() => undefined}
        onCloseSearch={() => undefined}
        onStatusChange={() => undefined}
        onOpenDiagnostic={() => undefined}
        onOpenWorkspaceMenu={() => undefined}
        onOpenSessionMenu={() => undefined}
        runningSessionKeys={new Set([
          sessionScopeKey(WORKSPACE_KEY, RUNNING_SESSION_ID),
          sessionScopeKey(WORKSPACE_KEY, UNREAD_SESSION_ID),
        ])}
        unreadSessionKeys={new Set([sessionScopeKey(WORKSPACE_KEY, UNREAD_SESSION_ID)])}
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

function row(tree: ReactTestRenderer, testId: string): ReactTestInstance {
  return tree.root.findByProps({ "data-testid": testId });
}

function badgeCount(instance: ReactTestInstance, kind: "unread" | "running"): number {
  return instance.findAllByProps({ className: `session-activity-indicator ${kind}` }).length;
}

function toggle(instance: ReactTestInstance, label: string): ReactTestInstance {
  return instance.findAllByType("button").find((button) => button.props["aria-label"] === label)!;
}

function expectActivityTooltip(instance: ReactTestInstance, unread: number, running: number) {
  const counts = `未读会话 ${unread} 个\n运行中会话 ${running} 个`;
  expect(instance.findAll(node => typeof node.props.tooltip === "string" && node.props.tooltip.endsWith(counts)).length)
    .toBeGreaterThan(0);
}

test("会话状态在行尾共用一格，待看优先并沿导航树逐层下移", async () => {
  const tree = await mountExplorer();
  try {
    const folderRow = () => row(tree, `workspace-folder-node-${FOLDER_NODE_ID}`);
    // 外层折叠时朗读两种聚合状态，视觉上只显示待看。
    expect(badgeCount(folderRow(), "unread")).toBe(1);
    expect(badgeCount(folderRow(), "running")).toBe(0);
    expectActivityTooltip(folderRow(), 1, 2);
    expect(toggle(folderRow(), "展开工作区文件夹 项目").props["aria-description"])
      .toBe("包含运行中的会话 · 包含待看会话");

    await act(async () => { toggle(folderRow(), "展开工作区文件夹 项目").props.onClick(); await flushReactEffects(); });
    const workspaceRow = () => row(tree, `workspace-node-${WORKSPACE_KEY}`);
    expect(badgeCount(folderRow(), "unread")).toBe(0);
    expectActivityTooltip(folderRow(), 1, 2);
    expect(badgeCount(workspaceRow(), "unread")).toBe(1);
    expect(badgeCount(workspaceRow(), "running")).toBe(0);
    expectActivityTooltip(workspaceRow(), 1, 2);

    await act(async () => { toggle(workspaceRow(), "展开工作区 目标工作区").props.onClick(); await flushReactEffects(); });
    // 目录分支尚未加载：待看状态只能留在工作区上，运行中的会话已经带着转圈出现。
    const runningRow = () => row(tree, `catalog-node-${WORKSPACE_KEY}-${RUNNING_SESSION_ID}`);
    expect(badgeCount(workspaceRow(), "unread")).toBe(1);
    expect(badgeCount(workspaceRow(), "running")).toBe(0);
    expect(badgeCount(runningRow(), "running")).toBe(1);

    await act(async () => {
      toggle(row(tree, `catalog-node-${WORKSPACE_KEY}-${CATALOG_FOLDER_ID}`), "展开文件夹 目录").props.onClick();
      await flushReactEffects();
    });
    // 目录展开后蓝点下移到会话自身，工作区不再重复提示。
    expect(badgeCount(workspaceRow(), "unread")).toBe(0);
    expectActivityTooltip(workspaceRow(), 1, 2);
    const sessionFolder = row(tree, `catalog-node-${WORKSPACE_KEY}-${CATALOG_FOLDER_ID}`);
    expect(badgeCount(sessionFolder, "unread")).toBe(0);
    expectActivityTooltip(sessionFolder, 1, 1);
    const unreadRow = row(tree, `catalog-node-${WORKSPACE_KEY}-${UNREAD_SESSION_ID}`);
    expect(badgeCount(unreadRow, "unread")).toBe(1);
    expect(badgeCount(unreadRow, "running")).toBe(0);
    expectActivityTooltip(unreadRow, 1, 1);
    const status = unreadRow.findByProps({ className: "session-activity-indicator unread" });
    const view = unreadRow.findByProps({ "aria-label": "查看会话 待看会话" });
    const siblings = unreadRow.children.flatMap((child) => typeof child === "string" ? []
      : child.type === "span" || child.type === "button" ? [child] : child.children);
    expect(siblings[siblings.indexOf(view) - 1]).toBe(status);
    expect(unreadRow.findByProps({ "aria-label": "待看会话" }).props["aria-description"])
      .toBe("会话正在运行 · 会话有未读结果");

    // 折叠目录：蓝点回到目录行，会话行不再渲染。
    await act(async () => {
      toggle(row(tree, `catalog-node-${WORKSPACE_KEY}-${CATALOG_FOLDER_ID}`), "折叠文件夹 目录").props.onClick();
      await flushReactEffects();
    });
    expect(badgeCount(row(tree, `catalog-node-${WORKSPACE_KEY}-${CATALOG_FOLDER_ID}`), "unread")).toBe(1);
    expect(tree.root.findAllByProps({ "data-testid": `catalog-node-${WORKSPACE_KEY}-${UNREAD_SESSION_ID}` }))
      .toHaveLength(0);
  } finally {
    act(() => tree.unmount());
  }
});
