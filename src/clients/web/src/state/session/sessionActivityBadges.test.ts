import { describe, expect, test } from "bun:test";
import {
  buildSessionActivity,
  type SessionActivityNode,
} from "./sessionActivityBadges";
import { sessionScopeKey } from "./sessionScope";

const WORKSPACE = "workspace-a";
const OTHER_WORKSPACE = "workspace-b";
const unreadKey = sessionScopeKey(WORKSPACE, "ses_unread");
const runningKey = sessionScopeKey(WORKSPACE, "ses_running");

function node(
  id: string,
  parentId: string | null,
  extra: Partial<SessionActivityNode> = {},
): SessionActivityNode {
  return { id, parentId, sessionKey: null, workspaceId: null, ...extra };
}

/** 工作区 > 目录 > 会话；会话自身承载作用域键。 */
function tree(): SessionActivityNode[] {
  return [
    node("workspace:" + WORKSPACE, null, { workspaceId: WORKSPACE }),
    node("catalog:" + WORKSPACE + ":folder", "workspace:" + WORKSPACE),
    node("catalog:" + WORKSPACE + ":ses_unread", "catalog:" + WORKSPACE + ":folder", {
      sessionKey: unreadKey,
    }),
    node("catalog:" + WORKSPACE + ":ses_running", "catalog:" + WORKSPACE + ":folder", {
      sessionKey: runningKey,
    }),
  ];
}

const expanded = (...ids: string[]) => new Set(ids);

describe("会话状态徽标的可见层截断", () => {
  test("目录展开后蓝点只落在会话自身", () => {
    const badges = buildSessionActivity({
      nodes: tree(),
      expandedIds: expanded("workspace:" + WORKSPACE, "catalog:" + WORKSPACE + ":folder"),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(badges.get("catalog:" + WORKSPACE + ":ses_unread")).toEqual({ unread: true, running: false });
    expect(badges.has("catalog:" + WORKSPACE + ":folder")).toBe(false);
    expect(badges.has("workspace:" + WORKSPACE)).toBe(false);
  });

  test("目录折叠后蓝点汇总到目录，工作区展开仍不重复显示", () => {
    const badges = buildSessionActivity({
      nodes: tree(),
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(badges.get("catalog:" + WORKSPACE + ":folder")).toEqual({ unread: true, running: false });
    expect(badges.has("catalog:" + WORKSPACE + ":ses_unread")).toBe(false);
    expect(badges.has("workspace:" + WORKSPACE)).toBe(false);
  });

  test("工作区折叠后从作用域键汇总，无需目录分支已加载", () => {
    const badges = buildSessionActivity({
      nodes: [node("workspace:" + WORKSPACE, null, { workspaceId: WORKSPACE })],
      expandedIds: expanded(),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set([runningKey]),
    }).badges;
    expect(badges.get("workspace:" + WORKSPACE)).toEqual({ unread: true, running: true });
  });

  test("工作区展开但状态尚未出现在已加载节点时保留在工作区上", () => {
    const withoutSessions = [
      node("workspace:" + WORKSPACE, null, { workspaceId: WORKSPACE }),
      node("catalog:" + WORKSPACE + ":folder", "workspace:" + WORKSPACE),
    ];
    const hidden = buildSessionActivity({
      nodes: withoutSessions,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(hidden.get("workspace:" + WORKSPACE)).toEqual({ unread: true, running: false });
    const loaded = buildSessionActivity({
      nodes: tree(),
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(loaded.has("workspace:" + WORKSPACE)).toBe(false);
  });

  test("运行中转圈与待看蓝点各自独立汇总", () => {
    const nodes = [
      ...tree(),
      node("catalog:" + WORKSPACE + ":ses_idle", "catalog:" + WORKSPACE + ":folder"),
    ];
    const badges = buildSessionActivity({
      nodes,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set([runningKey]),
    }).badges;
    expect(badges.get("catalog:" + WORKSPACE + ":folder")).toEqual({ unread: true, running: true });
    const runningOnly = buildSessionActivity({
      nodes,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set(),
      runningSessionKeys: new Set([runningKey]),
    }).badges;
    expect(runningOnly.get("catalog:" + WORKSPACE + ":folder")).toEqual({ unread: false, running: true });
  });

  test("工作区文件夹展开时不显示徽标，折叠后汇总其下工作区", () => {
    const nodes = [
      node("navigation:gwn_a", null),
      node("workspace:" + WORKSPACE, "navigation:gwn_a", { workspaceId: WORKSPACE }),
      node("workspace:" + OTHER_WORKSPACE, "workspace:" + WORKSPACE, {
        workspaceId: OTHER_WORKSPACE,
      }),
    ];
    const collapsed = buildSessionActivity({
      nodes,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(collapsed.get("navigation:gwn_a")).toEqual({ unread: true, running: false });
    const folderExpanded = buildSessionActivity({
      nodes,
      expandedIds: expanded("navigation:gwn_a", "workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(folderExpanded.has("navigation:gwn_a")).toBe(false);
    expect(folderExpanded.get("workspace:" + WORKSPACE)).toEqual({ unread: true, running: false });
  });

  test("父节点缺失的节点按根处理而不是抛错", () => {
    const badges = buildSessionActivity({
      nodes: [node("catalog:" + WORKSPACE + ":ses_unread", "catalog:missing", {
        sessionKey: unreadKey,
      })],
      expandedIds: expanded(),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    }).badges;
    expect(badges.get("catalog:" + WORKSPACE + ":ses_unread")).toEqual({ unread: true, running: false });
  });

  test("展开态保留完整计数，未定位的会话只计入所属工作区及其祖先", () => {
    const parent = "catalog:" + WORKSPACE + ":ses_unread";
    const child = "catalog:" + WORKSPACE + ":ses_child";
    const root = "navigation:folder";
    const workspace = "workspace:" + WORKSPACE;
    const folder = "catalog:" + WORKSPACE + ":folder";
    const childKey = sessionScopeKey(WORKSPACE, "ses_child");
    const missingKey = sessionScopeKey(WORKSPACE, "ses_not_loaded");
    const { countsByNode, badges } = buildSessionActivity({
      nodes: [
        ...tree().map(item => item.id === workspace ? { ...item, parentId: root } : item),
        node(root, null),
        node(child, parent, { sessionKey: childKey }),
      ],
      expandedIds: expanded(root, workspace, folder, parent),
      unreadSessionKeys: new Set([unreadKey, childKey, missingKey]),
      runningSessionKeys: new Set([unreadKey, runningKey]),
    });
    expect(countsByNode.get(root)).toEqual({ unread: 3, running: 2 });
    expect(countsByNode.get(workspace)).toEqual({ unread: 3, running: 2 });
    expect(countsByNode.get(folder)).toEqual({ unread: 2, running: 2 });
    expect(countsByNode.get(parent)).toEqual({ unread: 2, running: 1 });
    expect(countsByNode.get(child)).toEqual({ unread: 1, running: 0 });
    expect(badges.get(workspace)).toEqual({ unread: true, running: false });
    expect(badges.get(parent)).toEqual({ unread: true, running: true });
    expect(badges.has(folder)).toBe(false);
  });
});
