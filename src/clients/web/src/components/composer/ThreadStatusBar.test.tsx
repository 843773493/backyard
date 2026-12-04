import { expect, test } from "bun:test";
import React, { useState } from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import ThreadStatusBar, { type ThreadStatusBarProps } from "./ThreadStatusBar";
import Actions from "./ComposerActionButtons";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { conversation } from "../chat/turn/chatTurnTestFixtures";
import { createSessionTurnTimeline } from "../../state/session/turnTimeline";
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
  const view = (selected: Notice, notices: NonNullable<Notice>[]) =>
    <ThreadStatusBar {...props()} systemNotices={{ notices, selected }} />;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view(historical, [historical, latest])); });
  expect(visiblePanels(renderer)).toEqual(["system"]);
  click(renderer, "system");
  expect(panel(renderer, "system").props.hidden).toBe(true);
  expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示");
  click(renderer, "system");
  act(() => panel(renderer, "system").findAllByProps({ "aria-label": "关闭提示" })[0].props.onClick());
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["最新错误"]]);
  act(() => panel(renderer, "system").findByProps({ "aria-label": "清空系统提示" }).props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...historical }, [historical, latest])));
  expect(visiblePanels(renderer)).toEqual(["system"]);
  expect(panel(renderer, "system").findAllByType("p").map(row => row.children)).toEqual([["历史错误"]]);
  act(() => renderer.unmount());
});

test("执行阶段、缓存恢复和同步失败均不会凭空增加业务入口", () => {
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
  expect(renderer.toJSON()).toBeNull();
  expect(messages).toEqual(["同步失败: HTTP 503 原始错误"]);
  act(() => renderer.unmount());
});

test("只读缓存的同步状态和重试复用状态栏", () => {
  let retried = 0;
  let renderer!: ReactTestRenderer;
  const view = (error: string | null) => <ThreadStatusBar {...props()}
    historySync={{ error, onRetry: () => retried++, cached: true }} />;
  act(() => { renderer = create(view(null)); });
  const trigger = () => renderer.root.findByProps({ "data-status-section": "history-sync" });
  expect(trigger().props["aria-label"]).toBe("同步");
  expect(panel(renderer, "history-sync").findAllByType("p")[0].children).toContain("同步中");
  expect(panel(renderer, "history-sync").findAllByType("button")).toHaveLength(0);
  act(() => renderer.update(view("后端暂时无法同步")));
  expect(trigger().props["aria-label"]).toBe("同步");
  click(renderer, "history-sync");
  expect(panel(renderer, "history-sync").findAllByType("p")[0].children).toContain("同步失败");
  act(() => panel(renderer, "history-sync").findByType("button").props.onClick());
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
  expect(trigger().props["aria-label"]).toBe("提示");
  expect(trigger().props.className).not.toContain("needs-attention");
  click(renderer, "system");
  expect(panel(renderer, "system").findByType("strong").children).toContain("当前草稿已清空");
  act(() => panel(renderer, "system").findByProps({ "aria-label": "关闭提示" }).props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view("second")));
  expect(trigger().props["aria-label"]).toBe("提示");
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
  expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示");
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
  const before = JSON.stringify(renderer.toJSON());
  act(() => renderer.update(view("后端暂时无法同步")));
  expect(JSON.stringify(renderer.toJSON())).toBe(before);
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  expect(messages[0]).toContain("后端暂时无法同步");
  act(() => renderer.unmount());
});

test("空任务不占位；管理入口只属于展开后的任务简表", () => {
  let managed = 0;
  let renderer!: ReactTestRenderer;
  const view = (value: ComposerTasks) => <ThreadStatusBar {...props()} tasks={{ ...value, onManage: () => managed++ }} />;
  act(() => { renderer = create(view(tasks)); });
  expect(visiblePanels(renderer)).toEqual([]);
  expect(renderer.root.findByProps({ className: "thread-status-row" }).findAllByType("button")).toHaveLength(1);
  click(renderer, "tasks");
  expect(visiblePanels(renderer)).toEqual(["tasks"]);
  const manage = panel(renderer, "tasks").findAllByType("button").find(button => button.children.includes("管理任务"));
  act(() => manage!.props.onClick());
  expect(managed).toBe(1);
  act(() => renderer.update(view({ ...tasks, items: [] })));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view({ ...tasks, items: [], loaded: false })));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(tasks)));
  expect(visiblePanels(renderer)).toEqual([]);
  act(() => renderer.unmount());
});

test("空任务读取失败只记录原始错误，不生成任务入口", () => {
  const messages: string[] = [];
  let renderer!: ReactTestRenderer;
  const report = (message: string) => messages.push(message);
  const view = (loaded: boolean) => <ComposerDiagnosticsContext.Provider value={report}>
    <ThreadStatusBar {...props()} tasks={{ ...tasks, items: [], loaded, error: "HTTP 503" }} />
  </ComposerDiagnosticsContext.Provider>;
  act(() => { renderer = create(view(false)); });
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(true)));
  expect(renderer.toJSON()).toBeNull();
  expect(messages).toEqual(["持续任务: HTTP 503"]);
  act(() => renderer.unmount());
});

test("已有任务同步失败保留任务和折叠状态，并记录原始错误", () => {
  const messages: string[] = [];
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ComposerDiagnosticsContext.Provider value={message => messages.push(message)}>
    <ThreadStatusBar {...props()} tasks={{ ...tasks, error: "HTTP 503" }} />
  </ComposerDiagnosticsContext.Provider>); });
  expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props.className).toContain("needs-attention");
  expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props["aria-label"]).toBe("任务");
  expect(visiblePanels(renderer)).toEqual([]);
  expect(messages).toEqual(["持续任务: HTTP 503"]);
  act(() => renderer.unmount());
});

test("持续任务首次出现不展开；和队列独立折叠，内容更新不重开", () => {
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[queued]} />); });
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} tasks={tasks} />));
  expect(renderer.root.findAllByType("button").filter(node => node.props["data-status-section"])
    .map(node => node.props["data-status-section"])).toEqual(["queue", "tasks"]);
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  click(renderer, "tasks");
  expect(visiblePanels(renderer)).toEqual(["tasks", "queue"]);
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[{ ...queued, waitingReason: "新的等待原因" }]} tasks={tasks} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  expect(panel(renderer, "tasks").props.hidden).toBe(false);
  click(renderer, "tasks");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} tasks={{ ...tasks, items: tasks.items.map(task => ({ ...task, revision: 2 })) }} />));
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "tasks");
  click(renderer, "queue");
  expect(visiblePanels(renderer)).toEqual(["queue", "tasks"]);
  act(() => renderer.unmount());
});

test("本地待确认消息与后端消息共用队列入口，折叠仍保留恢复草稿", () => {
  function Draft() {
    const [text, setText] = useState("");
    return <textarea value={text} onChange={event => setText(event.target.value)} />;
  }
  const submission = { count: 1, attention: true, content: <Draft /> };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[queued]} submission={submission} />); });
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列");
  expect(panel(renderer, "queue").findByType("p").children).toContain("排队 1 · 待处理 1");
  expect(renderer.root.findAllByProps({ "data-status-section": "submissions" })).toHaveLength(0);
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "保留的恢复输入" } }));
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} submission={{ ...submission, attention: false }} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  click(renderer, "queue");
  expect(renderer.root.findByType("textarea").props.value).toBe("保留的恢复输入");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={submission} />));
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列");
  expect(panel(renderer, "queue").findByType("p").children).toContain("待处理 1");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={{ count: 0, attention: true, content: null }} />));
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
  click(renderer, "tasks");
  const event = { key: "Escape", defaultPrevented: true, preventDefault() {}, stopPropagation() {} };
  act(() => panel(renderer, "queue").props.onKeyDown(event));
  expect(panel(renderer, "queue").props.hidden).toBe(false);
  act(() => panel(renderer, "queue").props.onKeyDown({ ...event, defaultPrevented: false }));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  expect(panel(renderer, "tasks").props.hidden).toBe(false);
  expect(focused).toBe("queue");
  act(() => renderer.unmount());
});

test("队列菜单复用投递边界、撤回和清空 writer", async () => {
  const calls: unknown[] = [];
  const value = { ...props(), conversations: [queued], queueActions: {
    onClear: async () => { calls.push("clear"); }, onRemove: async (id: string) => { calls.push(id); },
    onChangePolicy: async (...args: unknown[]) => { calls.push(args); } } };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...value} />); });
  click(renderer, "queue"); click(renderer, "queue");
  const openActions = () => act(() => renderer.root.findAllByProps({ className: "chat-pending-direction-button" })[0]!.props.onClick());
  const action = (text: string) => renderer.root.findAllByProps({ role: "menuitem" }).find(button => button.children.includes(text));
  openActions();
  expect(renderer.root.findAllByProps({ role: "menuitemradio" })).toHaveLength(2);
  expect(action("全部撤回")).toBeUndefined();
  await act(async () => renderer.root.findAllByProps({ role: "menuitemradio" })[1]!.props.onClick());
  expect(calls[0]).toEqual([queued.userMessage!.message_id, "after_execution_interrupt", 7]);
  openActions();
  await act(async () => action("撤回排队消息")!.props.onClick());
  expect(calls[1]).toBe(queued.userMessage!.message_id);
  const second = { ...queued, conversationId: "queued_later", jobId: "job_2",
    userMessage: { ...queued.userMessage!, message_id: "queued_later" } };
  act(() => renderer.update(<ThreadStatusBar {...value} conversations={[queued, second]} />));
  openActions();
  await act(async () => action("全部撤回")!.props.onClick());
  expect(calls[2]).toBe("clear");
  act(() => renderer.update(<ThreadStatusBar {...value} conversations={[]} />));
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
  await act(async () => renderer.root.findAllByProps({ role: "menuitemradio" })[1]!.props.onClick());
  expect(renderer.root.findByProps({ className: "chat-pending-direction-button" }).props["aria-label"]).toBe("投递时机：执行结束后");
  expect(renderer.root.findAllByProps({ role: "listitem" })).toHaveLength(1);
  expect(renderer.root.findAllByType("span").filter(node => node.props.role === "alert")).toHaveLength(1);
  expect(JSON.stringify(renderer.toJSON())).not.toContain("HTTP 409");
  expect(messages).toEqual([`message_id=${queued.userMessage!.message_id}: HTTP 409 snapshot_version=7, current=8`]);
  act(() => renderer.unmount());
});

test("停止请求只改变原停止按钮的忙碌状态，不增加菜单或提示块", () => {
  const callbacks = { onClear() {}, onControl() {}, onRefreshControl() {}, onSend() {}, onAlternate() {}, onToggleDefault() {} };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<Actions {...callbacks} hasContent={false} showInterrupt controlReady stopPending defaultQueueDispatchPolicy="after_execution" />); });
  const stop = renderer.root.findByProps({ id: "interruptButton" });
  expect(stop.props.disabled).toBe(true);
  expect(stop.props["aria-busy"]).toBe(true);
  expect(stop.props.title).toBe("正在请求停止");
  expect(renderer.root.findAllByProps({ "data-status-section": "execution" })).toHaveLength(0);
  act(() => renderer.update(<Actions {...callbacks} hasContent={false} showInterrupt controlReady defaultQueueDispatchPolicy="after_execution" />));
  expect(renderer.root.findByProps({ id: "interruptButton" }).props.disabled).toBe(false);
  act(() => renderer.unmount());
});

test("空输入仅在后端允许时继续；右键立即动作和默认选择彼此独立", () => {
  const calls: string[] = [];
  const callbacks = { onClear() {}, onControl(action: string) { calls.push(action); }, onRefreshControl() {}, onSend() { calls.push("send"); }, onAlternate() {}, onToggleDefault() {} };
  const props = { ...callbacks, hasContent: false, showInterrupt: true, controlReady: true, defaultQueueDispatchPolicy: "after_execution" as const };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<Actions {...props} />); });
  const send = () => renderer.root.findByProps({ id: "sendButton" });
  expect(send().props["aria-disabled"]).toBe(true);
  act(() => send().props.onClick());
  expect(calls).toEqual([]);
  const context = renderer.root.findAllByProps({ className: "composer-more-control" }).find(node => node.props.onContextMenu)!;
  act(() => context.props.onContextMenu({ preventDefault() {}, clientX: 4, clientY: 8 }));
  act(() => renderer.update(<Actions {...props} pausing advancementPaused />));
  const immediate = renderer.root.findAllByProps({ role: "menuitem" });
  expect(immediate.find(node => node.children.includes("打断当前执行"))?.props.disabled).toBe(false);
  expect(immediate.find(node => node.children.includes("完全打断整个会话"))?.props.disabled).toBe(false);
  const defaults = renderer.root.findAllByProps({ role: "menuitemradio" });
  act(() => defaults[1]!.props.onClick());
  expect(calls).toEqual([]);
  act(() => renderer.root.findByProps({ id: "interruptButton" }).props.onClick());
  expect(calls).toEqual(["interrupt"]);
  act(() => renderer.update(<Actions {...props} canResume />));
  expect(send().props["aria-label"]).toBe("继续执行");
  act(() => send().props.onClick());
  act(() => renderer.update(<Actions {...props} hasContent canResume />));
  act(() => send().props.onClick());
  expect(calls).toEqual(["interrupt", "resume", "send"]);
  act(() => renderer.unmount());
});
