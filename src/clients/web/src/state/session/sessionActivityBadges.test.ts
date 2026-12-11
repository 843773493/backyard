import { describe, expect, test } from "bun:test";
import {
  buildSessionActivityBadges,
  type SessionActivityNode,
} from "./sessionActivityBadges";
import { sessionScopeKey } from "./sessionScope";

const WORKSPACE = "workspace-a";
const OTHER_WORKSPACE = "workspace-b";
const unreadKey = sessionScopeKey(WORKSPACE, "ses_unread");
const runningKey = sessionScopeKey(WORKSPACE, "ses_running");

function node(
  id: string,
  kind: SessionActivityNode["kind"],
  parentId: string | null,
  extra: Partial<SessionActivityNode> = {},
): SessionActivityNode {
  return { id, kind, parentId, sessionKey: null, workspaceId: null, ...extra };
}

/** 工作区 > 目录 > 会话；会话自身承载作用域键。 */
function tree(): SessionActivityNode[] {
  return [
    node("workspace:" + WORKSPACE, "workspace", null, { workspaceId: WORKSPACE }),
    node("catalog:" + WORKSPACE + ":folder", "folder", "workspace:" + WORKSPACE),
    node("catalog:" + WORKSPACE + ":ses_unread", "session", "catalog:" + WORKSPACE + ":folder", {
      sessionKey: unreadKey,
    }),
    node("catalog:" + WORKSPACE + ":ses_running", "session", "catalog:" + WORKSPACE + ":folder", {
      sessionKey: runningKey,
    }),
  ];
}

const expanded = (...ids: string[]) => new Set(ids);

describe("会话状态徽标的可见层截断", () => {
  test("目录展开后蓝点只落在会话自身", () => {
    const badges = buildSessionActivityBadges({
      nodes: tree(),
      expandedIds: expanded("workspace:" + WORKSPACE, "catalog:" + WORKSPACE + ":folder"),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(badges.get("catalog:" + WORKSPACE + ":ses_unread")).toEqual({ unread: true, running: false });
    expect(badges.has("catalog:" + WORKSPACE + ":folder")).toBe(false);
    expect(badges.has("workspace:" + WORKSPACE)).toBe(false);
  });

  test("目录折叠后蓝点汇总到目录，工作区展开仍不重复显示", () => {
    const badges = buildSessionActivityBadges({
      nodes: tree(),
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(badges.get("catalog:" + WORKSPACE + ":folder")).toEqual({ unread: true, running: false });
    expect(badges.has("catalog:" + WORKSPACE + ":ses_unread")).toBe(false);
    expect(badges.has("workspace:" + WORKSPACE)).toBe(false);
  });

  test("工作区折叠后从作用域键汇总，无需目录分支已加载", () => {
    const badges = buildSessionActivityBadges({
      nodes: [node("workspace:" + WORKSPACE, "workspace", null, { workspaceId: WORKSPACE })],
      expandedIds: expanded(),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set([runningKey]),
    });
    expect(badges.get("workspace:" + WORKSPACE)).toEqual({ unread: true, running: true });
  });

  test("工作区展开但状态尚未出现在已加载节点时保留在工作区上", () => {
    const withoutSessions = [
      node("workspace:" + WORKSPACE, "workspace", null, { workspaceId: WORKSPACE }),
      node("catalog:" + WORKSPACE + ":folder", "folder", "workspace:" + WORKSPACE),
    ];
    const hidden = buildSessionActivityBadges({
      nodes: withoutSessions,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(hidden.get("workspace:" + WORKSPACE)).toEqual({ unread: true, running: false });
    const loaded = buildSessionActivityBadges({
      nodes: tree(),
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(loaded.has("workspace:" + WORKSPACE)).toBe(false);
  });

  test("运行中转圈与待看蓝点各自独立汇总", () => {
    const nodes = [
      ...tree(),
      node("catalog:" + WORKSPACE + ":ses_idle", "session", "catalog:" + WORKSPACE + ":folder"),
    ];
    const badges = buildSessionActivityBadges({
      nodes,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set([runningKey]),
    });
    expect(badges.get("catalog:" + WORKSPACE + ":folder")).toEqual({ unread: true, running: true });
    const runningOnly = buildSessionActivityBadges({
      nodes,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set(),
      runningSessionKeys: new Set([runningKey]),
    });
    expect(runningOnly.get("catalog:" + WORKSPACE + ":folder")).toEqual({ unread: false, running: true });
  });

  test("工作区文件夹展开时不显示徽标，折叠后汇总其下工作区", () => {
    const nodes = [
      node("navigation:gwn_a", "workspace_folder", null),
      node("workspace:" + WORKSPACE, "workspace", "navigation:gwn_a", { workspaceId: WORKSPACE }),
      node("workspace:" + OTHER_WORKSPACE, "workspace", "workspace:" + WORKSPACE, {
        workspaceId: OTHER_WORKSPACE,
      }),
    ];
    const collapsed = buildSessionActivityBadges({
      nodes,
      expandedIds: expanded("workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(collapsed.get("navigation:gwn_a")).toEqual({ unread: true, running: false });
    const folderExpanded = buildSessionActivityBadges({
      nodes,
      expandedIds: expanded("navigation:gwn_a", "workspace:" + WORKSPACE),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(folderExpanded.has("navigation:gwn_a")).toBe(false);
    expect(folderExpanded.get("workspace:" + WORKSPACE)).toEqual({ unread: true, running: false });
  });

  test("父节点缺失的节点按根处理而不是抛错", () => {
    const badges = buildSessionActivityBadges({
      nodes: [node("catalog:" + WORKSPACE + ":ses_unread", "session", "catalog:missing", {
        sessionKey: unreadKey,
      })],
      expandedIds: expanded(),
      unreadSessionKeys: new Set([unreadKey]),
      runningSessionKeys: new Set(),
    });
    expect(badges.get("catalog:" + WORKSPACE + ":ses_unread")).toEqual({ unread: true, running: false });
  });
});
