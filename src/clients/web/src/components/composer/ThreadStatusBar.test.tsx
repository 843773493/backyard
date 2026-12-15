import { expect, test } from "bun:test";
import React, { useState } from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import ThreadStatusBar, { type ThreadStatusBarProps } from "./ThreadStatusBar";
import Actions from "./ComposerActionButtons";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { conversation } from "../chat/turn/chatTurnTestFixtures";
import { createSessionTurnTimeline } from "../../state/session/turnTimeline";
import { ChatItemMenuContext, type ChatItemMenuRequest } from "../chat/itemContextMenu";
import type { ComposerTasks } from "./ComposerTaskList";

function props(): ThreadStatusBarProps {
  return { conversations: [], timeline: { ...createSessionTurnTimeline("scope"), phase: "ready" }, activeJobId: null, active: true };
}
const menuSource = { ownerDocument: { defaultView: null }, getRootNode: () => ({}) };
const queued = { ...conversation("queued"), pending: true, queueDispatchPolicy: "after_execution" as const,
  queueSnapshotVersion: 41, queueThreadRevision: 7 };
const tasks: ComposerTasks = { items: [{
  task_id: "goal", workspace_id: "workspace", revision: 1, definition_revision: 1,
  tokens_used: 0, time_used_seconds: 0, sync_version: 1,
  application_type: "goal", application_version: "1", configuration: undefined,
  lifecycle: "active", phase: "waiting_trigger", recovering: false, created_at: undefined, updated_at: undefined,
}], loaded: true, error: null, onAction: async () => {}, onManage() {} };
function click(renderer: ReactTestRenderer, section: string) {
  act(() => renderer.root.findByProps({ "data-status-section": section }).props.onClick());
}
function panel(renderer: ReactTestRenderer, section: string) {
  return renderer.root.findByProps({ "data-status-panel": section });
}
function visiblePanels(renderer: ReactTestRenderer) {
  return renderer.root.findAllByProps({ role: "region" }).filter(node => !node.props.hidden).map(node => node.props["data-status-panel"]);
}

test("查看历史详情不改变待处理提示，也不能关闭历史项", () => {
  const historical = { id: "old-turn", kind: "execution", message: "历史错误", sharedId: "execution:old" } as const;
  const current = { id: "local-error", kind: "execution-control", message: "当前错误" } as const;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} systemNotices={{ notices: [current], selected: historical }} />); });
  expect(visiblePanels(renderer)).toEqual(["system"]);
  const trigger = () => renderer.root.findByProps({ "data-status-section": "system" });
  expect(trigger().props["aria-label"]).toBe("提示 1");
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["历史错误"], ["当前错误"]]);
  const buttons = panel(renderer, "system").findAllByType("button").filter(button => button.props["aria-label"] === "关闭提示");
  expect(buttons).toHaveLength(1);
  act(() => buttons[0].props.onClick());
  expect(trigger().props["aria-label"]).toBe("提示");
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["历史错误"]]);
  click(renderer, "system");
  expect(renderer.toJSON()).toBeNull();
  const next = { ...current, id: "new-error", message: "新的错误" };
  act(() => renderer.update(<ThreadStatusBar {...props()} systemNotices={{ notices: [next], selected: historical }} />));
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "system");
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["新的错误"]]);
  act(() => renderer.update(<ThreadStatusBar {...props()} systemNotices={{ notices: [next], selected: { ...historical } }} />));
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["历史错误"], ["新的错误"]]);
  act(() => renderer.unmount());
});

test("没有失败原因时只提示一次，详情保留 Job ID", () => {
  const selected = { id: "timeout", kind: "execution", message: "", jobId: "job_timeout" } as const;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} systemNotices={{ notices: [], selected }} />); });
  const status = panel(renderer, "system");
  expect(status.findByType("p").children).toEqual(["该记录未保存失败详情"]);
  expect(status.findByType("pre").children).toEqual(["job_id: job_timeout"]);
  act(() => renderer.unmount());
});

test("MCP 授权入口使用标题，等待原因和工作区授权动作在详情中", () => {
  let renderer!: ReactTestRenderer;
  const href = "/mcp/authorization";
  act(() => { renderer = create(<ThreadStatusBar {...props()} mcpAuthorizationHref={href} />); });
  const trigger = renderer.root.findByProps({ "data-status-section": "mcp-authorization" });
  expect(trigger.findByProps({ className: "thread-status-label" }).children).toEqual(["MCP 授权"]);
  expect(trigger.props.tooltip).toContain("当前工作区有 MCP 连接等待授权。");
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "mcp-authorization");
  const details = panel(renderer, "mcp-authorization");
  expect(details.findByType("p").children).toEqual(["当前工作区有 MCP 连接等待授权。"]);
  expect(details.findByType("a").props.href).toBe(href);
  act(() => renderer.unmount());
});

test("紧凑栏、溢出菜单和详情区域使用同一标题，原因更新不改变展开状态", () => {
  let renderer!: ReactTestRenderer;
  let menu: ChatItemMenuRequest | undefined;
  const view = (message: string) => <ChatItemMenuContext.Provider value={request => { menu = request; }}>
    <ThreadStatusBar {...props()} availability={{ message }} conversations={[queued]} tasks={tasks}
      systemNotices={{ notices: [{ id: "failed", kind: "execution", message: "实际失败原因" }] }} />
  </ChatItemMenuContext.Provider>;
  class ResizeObserver {
    observe() {}
    disconnect() {}
  }
  act(() => { renderer = create(view("会话同步失败，仍可编辑草稿。"), {
    createNodeMock: element => element.props.role === "group"
      ? { clientWidth: 232, ownerDocument: { defaultView: { ResizeObserver } } } : null,
  }); });
  const trigger = (id: string) => renderer.root.findByProps({ "data-status-section": id });
  for (const [id, title] of [["availability", "会话状态"], ["system", "提示 1"]]) {
    expect(trigger(id).findByProps({ className: "thread-status-label" }).children).toEqual([title]);
    expect(trigger(id).props["aria-label"]).toBe(title);
    expect(panel(renderer, id).props["aria-label"]).toBe(title);
  }
  expect(trigger("availability").props.tooltip).toContain("会话同步失败，仍可编辑草稿。");
  expect(trigger("system").props.tooltip).toContain("实际失败原因");
  expect(visiblePanels(renderer)).toEqual([]);
  act(() => renderer.root.findByProps({ className: "composer-status-icon thread-status-more" }).props.onClick({ currentTarget: menuSource }));
  expect(menu?.actions.map(({ label }) => label)).toEqual(["任务 1", "队列 1"]);
  act(() => { void menu!.actions.find(({ id }) => id === "queue")!.run(); });
  expect(panel(renderer, "queue").props["aria-label"]).toBe("队列 1");
  act(() => renderer.update(view("路由正在恢复")));
  expect(trigger("availability").props["aria-label"]).toBe("会话状态");
  expect(trigger("availability").props.tooltip).toContain("路由正在恢复");
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  click(renderer, "availability");
  expect(panel(renderer, "availability").findByType("p").children).toEqual(["路由正在恢复"]);
  act(() => renderer.unmount());
});

test("只有溢出入口消失时交还输入框焦点，用户已离开时不归焦", () => {
  let renderer!: ReactTestRenderer;
  let restore = 0;
  let menu: ChatItemMenuRequest | undefined;
  const body = {};
  const doc = { body, activeElement: body, defaultView: { requestAnimationFrame: (run: () => void) => run() } };
  const menuButton = { isConnected: true, ownerDocument: doc, getRootNode: () => doc,
    closest: () => ({ dataset: { statusMenu: "" } }) };
  class ResizeObserver {
    observe() {}
    disconnect() {}
  }
  const view = (includeTasks: boolean) => <ChatItemMenuContext.Provider value={request => { menu = request; }}>
    <ThreadStatusBar {...props()} conversations={[queued]} tasks={includeTasks ? tasks : undefined}
      onFocusComposer={() => restore++} />
  </ChatItemMenuContext.Provider>;
  act(() => { renderer = create(view(true), { createNodeMock: element => element.props.role === "group"
    ? { clientWidth: 132, ownerDocument: { defaultView: { ResizeObserver } } } : null }); });
  const region = () => renderer.root.findByProps({ "data-testid": "thread-status" });
  const focusOverflow = () => {
    expect(renderer.root.findByProps({ className: "composer-status-icon thread-status-more" }).props["data-status-menu"]).toBe("");
    menuButton.isConnected = true;
    act(() => region().props.onFocusCapture({ target: menuButton }));
  };
  focusOverflow();
  menuButton.isConnected = false;
  act(() => renderer.update(view(false)));
  expect(restore).toBe(1);
  act(() => renderer.update(view(true)));
  focusOverflow();
  act(() => region().props.onBlurCapture({ relatedTarget: {}, currentTarget: { contains: () => false } }));
  menuButton.isConnected = false;
  act(() => renderer.update(view(false)));
  expect(restore).toBe(1);
  act(() => renderer.update(view(true)));
  focusOverflow();
  act(() => renderer.root.findByProps({ className: "composer-status-icon thread-status-more" }).props.onClick({ currentTarget: menuButton }));
  act(() => region().props.onBlurCapture({ relatedTarget: {}, currentTarget: { contains: () => false } }));
  menuButton.isConnected = false;
  act(() => renderer.update(view(false)));
  expect(restore).toBe(1);
  act(() => menu?.onVisibilityChange?.(false));
  expect(restore).toBe(2);
  act(() => renderer.unmount());
});

test("运行阶段不生成入口，已确认的执行同步失败归入提示", () => {
  const messages: string[] = [];
  const report = (message: string) => messages.push(message);
  let renderer!: ReactTestRenderer;
  const view = (value: ThreadStatusBarProps) => <ComposerDiagnosticsContext.Provider value={report}><ThreadStatusBar {...value} /></ComposerDiagnosticsContext.Provider>;
  act(() => { renderer = create(view(props())); });
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...props(), conversations: [conversation("running")], activeJobId: "job_1" })));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...props(), timeline: { ...props().timeline!, restoredFromCache: true } })));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...props(), syncError: "HTTP 503 原始错误" })));
  expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示 1");
  expect(panel(renderer, "system").findByType("strong").children).toContain("执行同步失败");
  expect(messages).toEqual(["同步失败: HTTP 503 原始错误"]);
  act(() => renderer.unmount());
});

test("未绑定权威 Thread 的活动不会创建共享提醒", () => {
  const latest = { ...conversation("done"), turnId: "turn" };
  const activity = { activity_id: "resource", kind: "resource.operation", scope_ref: "turn",
    cancellable: false, resumable: false, side_effect_policy: "unknown", resource_refs: [], detail_available: true };
  const view = (status: "completed" | "failed") => <ThreadStatusBar {...props()}
    conversations={[{ ...latest, messageStream: {
      connectionStatus: "terminal", streamStatus: "completed", lastEventSeq: 4, failure: null, resumable: false,
      activities: [{ ...activity, status, summary: "工作区操作结果待确认" }],
    } }]} />;
  const renderer = create(view("completed"));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view("failed")));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("只读缓存的说明与历史同步失败共用提示，失败可重试", () => {
  let retried = 0;
  let renderer!: ReactTestRenderer;
  const view = (error: string | null) => <ThreadStatusBar {...props()}
    historySync={{ error, onRetry: () => retried++, cached: true }} />;
  act(() => { renderer = create(view(null)); });
  const trigger = () => renderer.root.findByProps({ "data-status-section": "system" });
  expect(trigger().props["aria-label"]).toBe("提示 1");
  expect(panel(renderer, "system").findByType("strong").children.join("")).toContain("缓存");
  expect(panel(renderer, "system").findAllByType("button").some(button => button.children.includes("重新同步"))).toBe(false);
  act(() => renderer.update(view("后端暂时无法同步")));
  expect(trigger().props["aria-label"]).toBe("提示 1");
  click(renderer, "system");
  expect(panel(renderer, "system").findByType("strong").children).toContain("历史同步失败");
  expect(panel(renderer, "system").findAllByType("p")[0].children).toContain("后端暂时无法同步");
  const retry = panel(renderer, "system").findAllByType("button").find(button => button.children.includes("重新同步"));
  act(() => retry!.props.onClick());
  expect(retried).toBe(1);
  act(() => renderer.update(<ThreadStatusBar {...props()} />));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("编辑器反馈在系统提示内显示，关闭一条反馈后仍可显示下一次操作", () => {
  let renderer!: ReactTestRenderer;
  const view = (id: string) => <ThreadStatusBar {...props()}
    systemNotices={{ notices: [{ id, kind: "feedback", message: "当前草稿已清空" }] }} />;
  act(() => { renderer = create(view("first")); });
  const trigger = () => renderer.root.findByProps({ "data-status-section": "system" });
  expect(trigger().props["aria-label"]).toMatch(/^提示 1/);
  expect(trigger().props.className).not.toContain("needs-attention");
  click(renderer, "system");
  expect(panel(renderer, "system").findByType("strong").children).toContain("当前草稿已清空");
  act(() => panel(renderer, "system").findByProps({ "aria-label": "关闭提示" }).props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view("second")));
  expect(trigger().props["aria-label"]).toMatch(/^提示 1/);
  act(() => renderer.unmount());
});

test("执行控制失败可重新读取状态，并在恢复后重新报告同一故障", () => {
  let refreshed = 0;
  let renderer!: ReactTestRenderer;
  const notice = { id: "execution-control", kind: "execution-control", message: "执行控制不可用" } as const;
  const view = (failed: boolean) => <ThreadStatusBar {...props()}
    systemNotices={{ notices: failed ? [notice] : [], onRefreshExecution: () => refreshed++ }} />;
  act(() => { renderer = create(view(true)); });
  click(renderer, "system");
  const refresh = panel(renderer, "system").findAllByType("button").find(button => button.children.includes("重新同步"));
  act(() => refresh!.props.onClick());
  expect(refreshed).toBe(1);
  act(() => panel(renderer, "system").findByProps({ "aria-label": "关闭提示" }).props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(false)));
  act(() => renderer.update(view(true)));
  expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toMatch(/^提示 1/);
  act(() => renderer.unmount());
});

test("已有队列同步出错不改变条目、展开状态或消息内容", () => {
  let renderer!: ReactTestRenderer;
  const messages: string[] = [];
  const report = (message: string) => messages.push(message);
  const view = (syncError?: string) => <ComposerDiagnosticsContext.Provider value={report}>
    <ThreadStatusBar {...props()} conversations={[queued]} syncError={syncError} />
  </ComposerDiagnosticsContext.Provider>;
  act(() => { renderer = create(view()); });
  const before = renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"];
  act(() => renderer.update(view("后端暂时无法同步")));
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe(before);
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  expect(messages[0]).toContain("后端暂时无法同步");
  act(() => renderer.unmount());
});

test("空任务不占位；任务管理来自原生状态菜单，不改变展开状态", () => {
  let managed = 0;
  let renderer!: ReactTestRenderer;
  let menu: ChatItemMenuRequest | undefined;
  const view = (value: ComposerTasks) => <ChatItemMenuContext.Provider value={value => { menu = value; }}>
    <ThreadStatusBar {...props()} tasks={{ ...value, onManage: () => managed++ }} />
  </ChatItemMenuContext.Provider>;
  act(() => { renderer = create(view(tasks)); });
  expect(visiblePanels(renderer)).toEqual([]);
  expect(renderer.root.findByProps({ className: "thread-status-row" }).findAllByType("button")).toHaveLength(1);
  click(renderer, "tasks");
  expect(visiblePanels(renderer)).toEqual(["tasks"]);
  act(() => renderer.root.findByProps({ "data-status-section": "tasks" }).props.onContextMenu({
    currentTarget: menuSource, clientX: 12, clientY: 24, preventDefault() {}, stopPropagation() {},
  }));
  expect(menu?.anchor).toEqual({ x: 12, y: 24 });
  expect(menu?.actions.map(action => action.label)).toEqual(["打开会话任务"]);
  expect(visiblePanels(renderer)).toEqual(["tasks"]);
  act(() => { void menu!.actions[0].run(); });
  expect(managed).toBe(1);
  act(() => renderer.update(view({ ...tasks, items: [] })));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...tasks, items: [], loaded: false })));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(tasks)));
  expect(visiblePanels(renderer)).toEqual([]);
  act(() => renderer.unmount());
});

test("任务读取失败保留可见摘要，即使没有缓存条目", () => {
  const messages: string[] = [];
  let renderer!: ReactTestRenderer;
  const report = (message: string) => messages.push(message);
  const view = (loaded: boolean) => <ComposerDiagnosticsContext.Provider value={report}>
    <ThreadStatusBar {...props()} tasks={{ ...tasks, items: [], loaded, error: "HTTP 503" }} />
  </ComposerDiagnosticsContext.Provider>;
  act(() => { renderer = create(view(false)); });
  expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props.className).toContain("needs-attention");
  act(() => renderer.update(view(true)));
  expect(visiblePanels(renderer)).toEqual([]);
  expect(messages).toEqual(["任务: HTTP 503"]);
  act(() => renderer.unmount());
});

test("已有任务同步失败保留任务和折叠状态，并记录原始错误", () => {
  const messages: string[] = [];
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ComposerDiagnosticsContext.Provider value={message => messages.push(message)}>
    <ThreadStatusBar {...props()} tasks={{ ...tasks, error: "HTTP 503" }} />
  </ComposerDiagnosticsContext.Provider>); });
  expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props.className).toContain("needs-attention");
  expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props.className).toContain("needs-attention");
  expect(visiblePanels(renderer)).toEqual([]);
  expect(messages).toEqual(["任务: HTTP 503"]);
  act(() => renderer.unmount());
});

test("持续任务首次出现不抢占队列；一次只展示一个详情", () => {
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[queued]} />); });
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} tasks={tasks} />));
  expect(renderer.root.findAllByType("button").filter(node => node.props["data-status-section"])
    .map(node => node.props["data-status-section"])).toEqual(["queue", "tasks"]);
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  click(renderer, "tasks");
  expect(visiblePanels(renderer)).toEqual(["tasks"]);
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[{ ...queued, waitingReason: "新的等待原因" }]} tasks={tasks} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  expect(panel(renderer, "tasks").props.hidden).toBe(false);
  click(renderer, "tasks");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} tasks={{ ...tasks, items: tasks.items.map(task => ({ ...task, revision: 2 })) }} />));
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "tasks");
  click(renderer, "queue");
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  act(() => renderer.unmount());
});

test("本地待确认消息与后端消息共用队列入口，折叠仍保留恢复草稿", () => {
  function Draft() {
    const [text, setText] = useState("");
    return <textarea value={text} onChange={event => setText(event.target.value)} />;
  }
  const submission = { rows: [<Draft key="draft" />], attention: true, feedback: null };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[queued]} submission={submission} />); });
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列 1 · 提交恢复 1");
  expect(renderer.root.findAllByProps({ "data-status-section": "submissions" })).toHaveLength(0);
  click(renderer, "queue");
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "保留的恢复输入" } }));
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} submission={{ ...submission, attention: false }} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  click(renderer, "queue");
  expect(renderer.root.findByType("textarea").props.value).toBe("保留的恢复输入");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={submission} />));
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("提交恢复 1");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={{ ...submission, rows: [] }} />));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={submission} />));
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "queue");
  expect(renderer.root.findByType("textarea").props.value).toBe("");
  act(() => renderer.unmount());
});

test("条目移除后不留空详情，重新出现及切换 owner 后默认折叠", () => {
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar key="a" {...props()} conversations={[queued]} />); });
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar key="a" {...props()} />));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(<ThreadStatusBar key="a" {...props()} conversations={[queued]} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar key="b" {...props()} conversations={[queued]} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  act(() => renderer.unmount());
});

test("Escape 只折叠当前详情并归焦，子控件已处理的 Escape 不抢占", () => {
  let focused: string | undefined;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[queued]} tasks={tasks} />, {
    createNodeMock: element => element.type === "button" ? { focus: () => { focused = element.props["data-status-section"]; } } : null,
  }); });
  click(renderer, "queue");
  const status = renderer.root.findByProps({ className: "thread-status" });
  const event = { key: "Escape", nativeEvent: { isComposing: false }, target: {},
    currentTarget: { contains: () => true }, preventDefault() {}, stopPropagation() {} };
  act(() => status.props.onKeyDown({ ...event, defaultPrevented: true }));
  expect(panel(renderer, "queue").props.hidden).toBe(false);
  act(() => status.props.onKeyDown({ ...event, defaultPrevented: false }));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  expect(panel(renderer, "tasks").props.hidden).toBe(true);
  expect(focused).toBe("queue");
  act(() => renderer.unmount());
});

test("队列菜单复用投递边界、撤回和清空 writer", async () => {
  const calls: unknown[] = [];
  const value = { ...props(), conversations: [queued], queueActions: {
    onClear: async () => { calls.push("clear"); }, onRemove: async (id: string) => { calls.push(id); },
    onChangePolicy: async (...args: unknown[]) => { calls.push(args); } } };
  let renderer!: ReactTestRenderer;
  let menu: ChatItemMenuRequest | undefined;
  const view = (conversations: typeof value.conversations, backendBlocked = false) => <ChatItemMenuContext.Provider value={value => { menu = value; }}>
    <ThreadStatusBar {...value} conversations={conversations} backendBlocked={backendBlocked} />
  </ChatItemMenuContext.Provider>;
  act(() => { renderer = create(view([queued])); });
  click(renderer, "queue");
  const openActions = () => act(() => renderer.root.findAllByProps({ className: "chat-pending-direction-button" })[0]!.props.onClick());
  const action = (text: string) => renderer.root.findAllByProps({ role: "menuitem" }).find(button => button.children.includes(text));
  openActions();
  expect(renderer.root.findAllByType("button").filter(button => button.props.role === "menuitemradio")).toHaveLength(3);
  expect(action("全部撤回")).toBeUndefined();
  await act(async () => renderer.root.findAllByType("button").filter(button => button.props.role === "menuitemradio")[1]!.props.onClick());
  expect(calls[0]).toEqual([queued.userMessage!.message_id, "after_execution_interrupt", 7]);
  await act(async () => renderer.root.findAllByType("button").find(button =>
    button.props["aria-label"] === "撤回排队消息")!.props.onClick());
  expect(calls[1]).toBe(queued.userMessage!.message_id);
  const second = { ...queued, conversationId: "queued_later", jobId: "job_2",
    userMessage: { ...queued.userMessage!, message_id: "queued_later" } };
  act(() => renderer.update(view([queued, second])));
  openActions();
  expect(action("撤回全部排队消息")).toBeUndefined();
  const openQueueMenu = () => act(() => renderer.root.findByProps({ "data-status-section": "queue" }).props.onKeyDown({
    currentTarget: menuSource, key: "F10", shiftKey: true, preventDefault() {}, stopPropagation() {},
  }));
  openQueueMenu();
  expect(menu?.actions.map(item => item.label)).toEqual(["撤回全部排队消息"]);
  const beforeDisconnect = menu!.actions[0];
  act(() => renderer.update(view([queued, second], true)));
  act(() => renderer.update(view([queued, second])));
  await act(async () => beforeDisconnect.run());
  expect(calls).toHaveLength(2);
  openQueueMenu();
  await act(async () => menu!.actions[0].run());
  expect(calls[2]).toBe("clear");
  const toggleQueue = renderer.root.findByProps({ "data-status-section": "queue" }).props.onClick;
  act(() => renderer.update(view([])));
  act(() => toggleQueue());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view([queued])));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  act(() => renderer.unmount());
});

test("重连后不重开原队列行菜单，本机恢复草稿继续保留", () => {
  function Draft() {
    const [text, setText] = useState("");
    return <textarea value={text} onChange={event => setText(event.target.value)} />;
  }
  const queueActions = { onClear: async () => {}, onChangePolicy: async () => {} };
  const submission = { rows: [<Draft key="draft" />], attention: false, feedback: null };
  const view = (backendBlocked: boolean) => <ThreadStatusBar {...props()} conversations={[queued]}
    queueActions={queueActions} submission={submission} backendBlocked={backendBlocked} />;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view(false)); });
  click(renderer, "queue");
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "我编辑的恢复草稿" } }));
  const delivery = () => renderer.root.findByProps({ className: "chat-pending-direction-button" });
  act(() => delivery().props.onClick());
  expect(delivery().props["aria-expanded"]).toBe(true);
  act(() => renderer.update(view(true)));
  expect(renderer.root.findAllByProps({ className: "chat-pending-direction-button" })).toHaveLength(0);
  act(() => renderer.update(view(false)));
  expect(delivery().props["aria-expanded"]).toBe(false);
  expect(renderer.root.findByType("textarea").props.value).toBe("我编辑的恢复草稿");
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  act(() => renderer.unmount());
});

test("边界切换失败只标记原消息，保留原边界，详细原因交给输出", async () => {
  const messages: string[] = [];
  const queueActions = { onClear: async () => {}, onRemove: async () => {},
    onChangePolicy: async () => { throw new Error("HTTP 409 snapshot_version=7, current=8"); } };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ComposerDiagnosticsContext.Provider value={message => messages.push(message)}>
    <ThreadStatusBar {...props()} conversations={[queued]} queueActions={queueActions} />
  </ComposerDiagnosticsContext.Provider>); });
  act(() => renderer.root.findByProps({ className: "chat-pending-direction-button" }).props.onClick());
  await act(async () => renderer.root.findAllByType("button").filter(button => button.props.role === "menuitemradio")[1]!.props.onClick());
  expect(renderer.root.findByProps({ className: "chat-pending-direction-button" }).props["aria-label"]).toBe("投递时机：执行结束后");
  expect(renderer.root.findAllByProps({ role: "listitem" })).toHaveLength(1);
  expect(renderer.root.findAllByType("span").filter(node => node.props.role === "alert")).toHaveLength(1);
  expect(JSON.stringify(renderer.toJSON())).not.toContain("HTTP 409");
  expect(messages).toEqual([`message_id=${queued.userMessage!.message_id}: HTTP 409 snapshot_version=7, current=8`]);
  act(() => renderer.unmount());
});

test("撤回失败使队列入口重新出现，但详情保持折叠", async () => {
  const removal = Promise.withResolvers<void>();
  const queueActions = { onClear: async () => {}, onRemove: () => removal.promise };
  let renderer!: ReactTestRenderer;
  const view = (conversations: ThreadStatusBarProps["conversations"], backendBlocked = false) => <ThreadStatusBar {...props()}
    conversations={conversations} queueActions={queueActions} backendBlocked={backendBlocked}
    availability={backendBlocked ? { message: "会话正在同步" } : undefined} />;
  act(() => { renderer = create(view([queued])); });
  click(renderer, "queue");
  const button = renderer.root.findAllByType("button").find(node => node.props["aria-label"] === "撤回排队消息")!;
  act(() => button.props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view([])));
  await act(async () => removal.reject(new Error("撤回回执丢失")));
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "queue");
  expect(panel(renderer, "queue").findByProps({ role: "alert" }).children).toContain("撤回回执丢失");
  act(() => renderer.update(view([], true)));
  expect(renderer.root.findAllByProps({ "data-status-section": "queue" })).toHaveLength(0);
  act(() => renderer.update(view([])));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("重连后迟到的撤回错误只写入诊断，不恢复队列提示", async () => {
  const removal = Promise.withResolvers<void>();
  const messages: string[] = [];
  const report = (message: string) => messages.push(message);
  const queueActions = { onClear: async () => {}, onRemove: () => removal.promise };
  const view = (conversations: ThreadStatusBarProps["conversations"], backendBlocked = false) =>
    <ComposerDiagnosticsContext.Provider value={report}>
      <ThreadStatusBar {...props()} conversations={conversations} queueActions={queueActions} backendBlocked={backendBlocked} />
    </ComposerDiagnosticsContext.Provider>;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view([queued])); });
  click(renderer, "queue");
  act(() => renderer.root.findByProps({ "aria-label": "撤回排队消息" }).props.onClick());
  act(() => renderer.update(view([], true)));
  act(() => renderer.update(view([])));
  await act(async () => removal.reject(new Error("原连接的撤回响应失效")));
  expect(renderer.toJSON()).toBeNull();
  expect(messages).toEqual(["原连接的撤回响应失效"]);
  act(() => renderer.unmount());
});

test("重连读取原排队消息，迟到回执不能撤销本次连接的乐观投影", async () => {
  const oldRemoval = Promise.withResolvers<void>();
  const newRemoval = Promise.withResolvers<void>();
  let calls = 0;
  const queueActions = { onClear: async () => {}, onRemove: () => (++calls === 1 ? oldRemoval : newRemoval).promise };
  const view = (backendBlocked: boolean, conversations = [queued]) => <ThreadStatusBar {...props()}
    conversations={conversations} queueActions={queueActions} backendBlocked={backendBlocked} />;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view(false)); });
  const withdraw = () => {
    click(renderer, "queue");
    act(() => renderer.root.findByProps({ "aria-label": "撤回排队消息" }).props.onClick());
  };
  withdraw();
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(true)));
  act(() => renderer.update(view(false)));
  withdraw();
  expect(calls).toBe(2);
  await act(async () => oldRemoval.resolve());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(false, [])));
  await act(async () => newRemoval.resolve());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("停止请求只改变原停止按钮的忙碌状态，不增加菜单或提示块", () => {
  const callbacks = { onControl() {}, onRefreshControl() {}, onSend() {}, onSupplement() {}, onSetOrdinaryDelivery() {} };
  const controls = { ...callbacks, hasContent: false, sendBlocked: false, hasActiveJob: true, controlReady: true,
    pausing: false, canResume: false, defaultStopAction: "pause" as const, defaultEnterAction: "queue" as const,
    ordinaryDelivery: "after_execution" as const };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<Actions {...controls} stopPending />); });
  const primary = () => renderer.root.findAllByType("button").find(node => node.props.id === "interruptButton")!;
  const stop = primary();
  expect(stop.props["aria-disabled"]).toBe(true);
  expect(stop.props["aria-busy"]).toBe(true);
  expect(stop.props["aria-label"]).toBe("正在处理执行控制");
  expect(renderer.root.findAllByProps({ "data-status-section": "execution" })).toHaveLength(0);
  act(() => renderer.update(<Actions {...controls} stopPending={false} />));
  expect(primary().props["aria-disabled"]).toBe(false);
  act(() => renderer.unmount());
});

test("主按钮在发送、暂停和继续之间复用；默认选择和执行分开", () => {
  const calls: string[] = [];
  const callbacks = { onControl(action: string) { calls.push(action); }, onRefreshControl() {},
    onSend() { calls.push("send"); }, onSupplement() {},
    onSetDefaultStopAction(action: string) { calls.push(`default:${action}`); },
    onSetDefaultEnterAction(action: string) { calls.push(`enter:${action}`); },
    onSetOrdinaryDelivery(policy: string) { calls.push(`delivery:${policy}`); } };
  const props = { ...callbacks, hasContent: true, sendBlocked: false, hasActiveJob: true, controlReady: true, stopPending: false,
    pausing: false, canResume: false, defaultStopAction: "pause" as const, defaultEnterAction: "queue" as const,
    ordinaryDelivery: "after_execution" as const };
  let renderer!: ReactTestRenderer;
  let menu: ChatItemMenuRequest | undefined;
  const view = (overrides: Partial<React.ComponentProps<typeof Actions>> = {}) => <ChatItemMenuContext.Provider value={value => { menu = value; }}>
    <Actions {...props} {...overrides} />
  </ChatItemMenuContext.Provider>;
  act(() => { renderer = create(view()); });
  const buttons = () => renderer.root.findAllByType("button");
  const primary = () => buttons().find(node => node.props["data-testid"] === "composer-send")!;
  const openMenu = () => act(() => primary().props.onContextMenu({ preventDefault() {} }));
  expect(buttons()).toHaveLength(1);
  expect(primary().props["aria-label"]).toBe("暂停");
  for (const hasActiveJob of [false, true]) {
    act(() => renderer.update(view({ hasContent: false, hasActiveJob })));
    openMenu();
    expect(menu?.actions.map(item => [item.id, item.enabled])).toEqual([
      ["steer", false], ["send", false], ["pause", hasActiveJob], ["interrupt", hasActiveJob], ["stop", true],
    ]);
    expect(menu?.submenus?.[0].actions.map(item => item.id)).toEqual([
      "default.pause", "default.interrupt", "enter.queue", "enter.steer",
      "delivery.after_execution", "delivery.after_execution_interrupt",
    ]);
  }
  act(() => renderer.update(view({ pausing: true, canResume: true })));
  openMenu();
  expect(menu?.actions.find(item => item.id === "interrupt")?.enabled).toBe(true);
  expect(menu?.actions.find(item => item.id === "stop")?.enabled).toBe(true);
  expect(menu?.actions.filter(item => item.id.startsWith("send")).map(item => item.label)).toEqual(["排队"]);
  const defaults = menu?.submenus?.[0].actions ?? [];
  expect(defaults.map(item => [item.id, item.checked])).toEqual([
    ["default.pause", true], ["default.interrupt", false], ["enter.queue", true], ["enter.steer", false],
    ["delivery.after_execution", true], ["delivery.after_execution_interrupt", false],
  ]);
  act(() => { void defaults.find(item => item.id === "default.interrupt")!.run(); });
  act(() => { void defaults.find(item => item.id === "enter.steer")!.run(); });
  act(() => { void defaults.find(item => item.id === "delivery.after_execution_interrupt")!.run(); });
  expect(calls).toEqual(["default:interrupt", "enter:steer", "delivery:after_execution_interrupt"]);
  act(() => renderer.update(view({ defaultStopAction: "interrupt" })));
  act(() => primary().props.onClick({}));
  act(() => renderer.update(view({ canResume: true })));
  expect(primary().props["aria-label"]).toBe("继续");
  act(() => primary().props.onClick({}));
  act(() => renderer.update(view({ hasActiveJob: false })));
  expect(primary().props["aria-label"]).toBe("发送消息");
  act(() => primary().props.onClick({}));
  expect(calls).toEqual(["default:interrupt", "enter:steer", "delivery:after_execution_interrupt", "interrupt", "resume", "send"]);
  act(() => renderer.unmount());
});
