import { expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ChatItemMenuContext, type ChatItemMenuRequest } from "../../chat/itemContextMenu";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import WarmConfirmProvider from "../../shell/WarmConfirmProvider";
import SessionTeamPanel from "./SessionTeamPanel";

function panel(onOpenThread: React.ComponentProps<typeof SessionTeamPanel>["onOpenThread"], turnId?: string) {
  const sessionId = "ses_parent";
  const shared = { session_id: sessionId, coordinator_thread_id: "thr_main", version: 4,
    running_count: 0, queued_count: 0, paused_count: 0 };
  return <WarmConfirmProvider><SessionTeamPanel
    workspaceId={gatewayWorkspaceKey({ gatewayId: "gateway", workspaceId: "workspace" })}
    activities={new Map([["thr_reviewer", { thread_id: "thr_reviewer", status: "running", paused: false }]])}
    sessionId={sessionId} teamId="team_review" loading={false} error={null} refresh={() => {}}
    onOpenThread={onOpenThread} onSelect={() => {}} data={{ session_id: sessionId, generation: "a", revision: 2,
      threads: [{ thread_id: "thr_reviewer", title: "文档审查" }],
      items: [
        { ...shared, team_id: "team_other", name: "其它团队", members: [], tasks: [] },
        { ...shared, team_id: "team_review", name: "审查组",
          members: [
            { thread_id: "thr_main", role: "coordinator", work_mode: "write" },
            { thread_id: "thr_reviewer", role: "reviewer", work_mode: "read_only", blocking_task_id: "task_review" },
          ],
          tasks: [{ task_id: "task_review", assigned_turn_id: turnId, title: "核对 README", phase: "review", cycle: 2,
            assignee_thread_id: "thr_reviewer", status: "blocked", cancellable: true, summary: "等待正文确认" }] },
      ] }} /></WarmConfirmProvider>;
}

test("团队目录只打开选定团队，成员显示名称，未结任务可定位且默认收起执行详情", () => {
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(panel(() => {})); });
  try {
    const root = renderer.root;
    expect(root.findByType("article").props["data-team-id"]).toBe("team_review");
    const buttons = root.findAllByType("button").map(button => button.props["aria-label"]);
    expect(buttons).toContain("查看任务「核对 README」");
    expect(buttons).toContain("核对 README 的更多操作");
    expect(buttons.join(" ")).not.toMatch(/退出团队|发消息|投递方式|暂停 Thread|打断执行|近期加入与退出/);
    const details = root.findByType("details");
    expect(details.props.open).toBeFalsy();
    expect(details.findAllByType("div").some(row => row.children.includes("文档审查 · 评审 · 第 2 轮"))).toBe(true);
    expect(details.props["data-team-task-status"]).toBe("blocked");
    expect(details.findByType("p").children).toEqual(["等待正文确认"]);
    const text = root.findAllByType("span").flatMap(node => node.children).filter(child => typeof child === "string").join("");
    expect(text).toContain("文档审查");
    expect(root.findByProps({ "data-activity-status": "running" }).children).toEqual(["运行中"]);
    expect(text).not.toMatch(/团队版本|thr_main|thr_reviewer/);
  } finally { act(() => renderer.unmount()); }
});

test("成员打开原对话，任务定位原派发回合，右键与更多菜单只提供工作项取消", () => {
  const opened: unknown[][] = [];
  let menu: ChatItemMenuRequest | undefined;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ChatItemMenuContext.Provider value={request => { menu = request; }}>
    {panel((...args) => opened.push(args), "turn_original")}
  </ChatItemMenuContext.Provider>); });
  try {
    const row = renderer.root.findByProps({ "data-team-member-thread-id": "thr_reviewer" });
    row.findAllByType("button")[0].props.onClick();
    const summary = renderer.root.findByType("summary");
    const [title, more] = summary.findAllByType("button");
    const source = { isConnected: true, closest: () => null, getRootNode: () => ({}), ownerDocument: { getSelection: () => null } };
    const event = { currentTarget: source, target: source, preventDefault() {}, stopPropagation() {} };
    title.props.onClick(event);
    expect(opened).toEqual([["thr_reviewer", "文档审查"], ["thr_reviewer", "文档审查", "turn_original"]]);
    summary.props.onContextMenu(event);
    expect(menu?.actions.map(item => item.id)).toEqual(["cancelTask"]);
    const initial = menu;
    more.props.onClick(event);
    expect(menu).not.toBe(initial);
    expect(menu?.actions.map(item => item.id)).toEqual(["cancelTask"]);
  } finally { act(() => renderer.unmount()); }
});
