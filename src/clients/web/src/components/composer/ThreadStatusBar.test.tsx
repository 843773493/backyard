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

test("系统提示折叠后可重开，逐条及清空只隐藏对应提示", () => {
  const historical = { id: "old-turn", kind: "execution", message: "历史错误" } as const;
  const latest = { id: "new-turn", kind: "execution", message: "最新错误" } as const;
  type Notice = NonNullable<ThreadStatusBarProps["systemNotices"]>["selected"];
  let menu: ChatItemMenuRequest | undefined;
  const view = (selected: Notice, notices: NonNullable<Notice>[]) =>
    <ChatItemMenuContext.Provider value={value => { menu = value; }}>
      <ThreadStatusBar {...props()} systemNotices={{ notices, selected }} />
    </ChatItemMenuContext.Provider>;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view(historical, [historical, latest])); });
  expect(visiblePanels(renderer)).toEqual(["system"]);
  click(renderer, "system");
  expect(panel(renderer, "system").props.hidden).toBe(true);
  expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示 2");
  const trigger = () => renderer.root.findByProps({ "data-status-section": "system" });
  act(() => trigger().props.onKeyDown({ key: "F10", shiftKey: true, preventDefault() {}, stopPropagation() {} }));
  expect(menu?.actions.map(action => action.label)).toEqual(["清空全部提示"]);
  expect(panel(renderer, "system").props.hidden).toBe(true);
  click(renderer, "system");
  act(() => panel(renderer, "system").findAllByProps({ "aria-label": "关闭提示" })[0].props.onClick());
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["最新错误"]]);
  expect(trigger().props["aria-haspopup"]).toBeUndefined();
  act(() => panel(renderer, "system").findByProps({ "aria-label": "关闭提示" }).props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...historical }, [historical, latest])));
  expect(visiblePanels(renderer)).toEqual(["system"]);
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["历史错误"]]);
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

test("运行操作的未知和失败结果进入提示，正常完成不占用状态栏", () => {
  const latest = conversation("done");
  const activity = { activity_id: "resource", kind: "resource.operation", scope_ref: "turn",
    cancellable: false, resumable: false, side_effect_policy: "unknown", resource_refs: [], detail_available: true };
  const view = (status: "completed" | "unknown" | "failed") => <ThreadStatusBar {...props()}
    conversations={[{ ...latest, messageStream: {
      connectionStatus: "terminal", streamStatus: "completed", lastEventSeq: 4, failure: null, resumable: false,
      activities: [{ ...activity, status, summary: "工作区操作结果待确认" }],
    } }]} />;
  const renderer = create(view("completed"));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view("unknown")));
  const trigger = () => renderer.root.findByProps({ "data-status-section": "system" });
  expect(trigger().props.className).toContain("needs-attention");
  click(renderer, "system");
  expect(panel(renderer, "system").findAllByType("p").flatMap(node => node.children)).toContain("工作区操作结果待确认");
  act(() => renderer.update(view("failed")));
  expect(panel(renderer, "system").findAllByType("p").flatMap(node => node.children)).toContain("工作区资源操作 · 处理失败");
  act(() => renderer.update(view("completed")));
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
  click(renderer, "queue");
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
    clientX: 12, clientY: 24, preventDefault() {}, stopPropagation() {},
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
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列 1 · 待处理 1");
  expect(renderer.root.findAllByProps({ "data-status-section": "submissions" })).toHaveLength(0);
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "保留的恢复输入" } }));
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} submission={{ ...submission, attention: false }} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  click(renderer, "queue");
  expect(renderer.root.findByType("textarea").props.value).toBe("保留的恢复输入");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={submission} />));
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("待处理 1");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={{ ...submission, rows: [] }} />));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("条目移除后不留空详情，重新出现及切换 owner 后默认展开", () => {
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar key="a" {...props()} conversations={[queued]} />); });
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar key="a" {...props()} />));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(<ThreadStatusBar key="a" {...props()} conversations={[queued]} />));
  expect(panel(renderer, "queue").props.hidden).toBe(false);
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar key="b" {...props()} conversations={[queued]} />));
  expect(panel(renderer, "queue").props.hidden).toBe(false);
  act(() => renderer.unmount());
});

test("Escape 只折叠当前详情并归焦，子控件已处理的 Escape 不抢占", () => {
  let focused: string | undefined;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[queued]} tasks={tasks} />, {
    createNodeMock: element => element.type === "button" ? { focus: () => { focused = element.props["data-status-section"]; } } : null,
  }); });
  const event = { key: "Escape", defaultPrevented: true, nativeEvent: { isComposing: false }, preventDefault() {}, stopPropagation() {} };
  act(() => panel(renderer, "queue").props.onKeyDown(event));
  expect(panel(renderer, "queue").props.hidden).toBe(false);
  act(() => panel(renderer, "queue").props.onKeyDown({ ...event, defaultPrevented: false }));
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
  const view = (conversations: typeof value.conversations) => <ChatItemMenuContext.Provider value={value => { menu = value; }}>
    <ThreadStatusBar {...value} conversations={conversations} />
  </ChatItemMenuContext.Provider>;
  act(() => { renderer = create(view([queued])); });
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
  act(() => renderer.root.findByProps({ "data-status-section": "queue" }).props.onKeyDown({
    key: "F10", shiftKey: true, preventDefault() {}, stopPropagation() {},
  }));
  expect(menu?.actions.map(item => item.label)).toEqual(["撤回全部排队消息"]);
  await act(async () => menu!.actions[0].run());
  expect(calls[2]).toBe("clear");
  act(() => renderer.update(view([])));
  expect(renderer.toJSON()).toBeNull();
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
