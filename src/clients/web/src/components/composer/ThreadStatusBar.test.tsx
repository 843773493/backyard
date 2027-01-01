import PanelFeedback from "../feedback/PanelFeedback";
import { expect, mock, spyOn, test } from "bun:test";
import React, { useState } from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import ThreadStatusBar, { type ThreadStatusBarProps } from "./ThreadStatusBar";
import Actions from "./ComposerActionButtons";
import ComposerQuestions from "./ComposerQuestions";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { conversation } from "../chat/turn/chatTurnTestFixtures";
import { createSessionTurnTimeline } from "../../state/session/turnTimeline";
import { threadHistoryAvailability } from "../../state/threadStatus";
import { ChatItemMenuContext, type ChatItemMenuRequest } from "../chat/itemContextMenu";
import type { ComposerTasks } from "./ComposerTaskList";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { useActivityNoticePage } from "../../hooks/session/useActivityNoticePage";
import type { ConversationView } from "../../types/frontend";
import * as jobs from "../../api/jobs";
import * as sessions from "../../api/session/sessions";
import type { MessageStreamActivity } from "../../state/messageStream/types";
import { t } from "../../../../shared/core/i18n/index.js";

test("留言首行仅提取独立标题，跨日显示月日，复杂 Markdown 保留在正文", () => {
  const title = "维护窗口".repeat(50);
  const items = [`## ${title}\r\n请确认开始时间。`, "普通问题", "**请确认** 这是正文", "**[文档](https://example.org)**\n\n正文", "**只有标题**"]
    .map((markdown, index) => ({ markdown, question_id: String(index), sequence: index + 1,
      created_at: new Date(2022, 9, 26, 15, 7).toISOString() }));
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ComposerQuestions items={items} count={items.length} ready hasMore={false}
    loading={false} removing={false} removeFailed={false} remove={async () => {}} loadMore={async () => {}} retry={() => {}} />); });
  const rows = renderer.root.findAllByType("article");
  expect(rows.map(row => row.findByProps({ className: "composer-question-meta" }).findAllByType("strong").map(node => node.children[0])))
    .toEqual([[title], [], [], [], []]);
  expect(rows[0].findByType("time").children[0]).toMatch(/10.*26.*15:07/);
  expect(rows[1].findByProps({ className: "chat-markdown" }).findByType("p").children).toEqual(["普通问题"]);
  expect(rows[3].findByType("a").props.href).toBe("https://example.org");
  act(() => renderer.unmount());
});

function props(): ThreadStatusBarProps {
  return { conversations: [], timeline: { ...createSessionTurnTimeline("scope"), phase: "ready" }, activeJobId: null, active: true };
}
const workspaceKey = gatewayWorkspaceKey({ gatewayId: "gateway_00000000000040008000000000000001",
  workspaceId: "00000000-0000-4000-8000-000000000001" });
const menuSource = { ownerDocument: { defaultView: null }, getRootNode: () => ({}) };
const queued = { ...conversation("queued"), jobId: null, pending: true, queueReorderable: true, queueOperationId: "original-queued",
  queueWithdrawable: true, queueSteerable: true, waitingReason: "等待当前执行结清",
  queueSnapshotVersion: 41, queueThreadRevision: 7, source: "pending" as const };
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

test("模型等待直接可见，换模型先把原消息撤回草稿", async () => {
  const waiting = { ...queued, queueEditable: true, modelWait: {} };
  const completed: string[] = [];
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ThreadStatusBar {...props()} conversations={[waiting]}
    queueActions={{ onWithdraw: async () => ({}) }} queueEditAction={{
      run: async (message, operation) => { completed.push(`${message.message_id}:${operation}`); },
      pickModel: async () => { completed.push("picker"); },
    }} />); });
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  expect(renderer.root.findAllByProps({ "data-status-section": "queue" })).toHaveLength(0);
  expect(renderer.root.findAllByProps({ "aria-label": t("chat.pending.modelProbing") }).length).toBeGreaterThan(0);
  const change = renderer.root.findAllByType("button").find(button => button.props["aria-label"] === t("chat.pending.changeModel"));
  expect(change).toBeDefined();
  await act(async () => { change!.props.onClick(); });
  expect(completed).toEqual([`${waiting.userMessage?.message_id}:${waiting.queueOperationId}`, "picker"]);
  act(() => renderer.unmount());
});

test("空闲首项经过权威队列不显示，后端确认需要等待才展开", () => {
  let renderer!: ReactTestRenderer;
  const view = (conversations: ConversationView[]) => <ThreadStatusBar {...props()} conversations={conversations}
    revealQueueOperationId={queued.queueOperationId} />;
  const starting = { ...queued, waitingReason: null };
  act(() => { renderer = create(view([starting])); });
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view([{ ...starting, waitingReason: "Thread 已暂停" }])));
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  act(() => renderer.update(view([starting])));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view([])));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("只在本地发送的消息确认出现在队列时展开一次", () => {
  let renderer!: ReactTestRenderer;
  const first = { ...queued, queueOperationId: "op_first" };
  const next = { ...queued, conversationId: "msg_next", queueOperationId: "op_next",
    userMessage: { ...queued.userMessage!, message_id: "msg_next" } };
  const render = (conversations: ConversationView[], revealQueueOperationId?: string) => {
    const view = <ThreadStatusBar {...props()} tasks={tasks} conversations={conversations}
      revealQueueOperationId={revealQueueOperationId} />;
    act(() => { if (renderer) renderer.update(view); else renderer = create(view); });
  };
  render([first]); // 另一端入队或刷新恢复。
  click(renderer, "tasks");
  render([first], next.queueOperationId); // 本地已发送，等待权威队列。
  expect(visiblePanels(renderer)).toEqual(["tasks"]);
  render([first, next], next.queueOperationId);
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  click(renderer, "queue");
  render([{ ...next }, { ...first }], next.queueOperationId);
  expect(visiblePanels(renderer)).toEqual([]);
  const third = { ...queued, conversationId: "msg_third", queueOperationId: "op_third",
    userMessage: { ...queued.userMessage!, message_id: "msg_third" } };
  render([next, first], third.queueOperationId);
  expect(visiblePanels(renderer)).toEqual([]);
  render([next, first, third], third.queueOperationId);
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  render([]);
  expect(visiblePanels(renderer)).toEqual([]);
  act(() => renderer.unmount());
});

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

test("二次压缩使用原订阅显示进度，容量失败提供模型切换提示", () => {
  const pickModel = mock((_anchor: HTMLButtonElement) => {});
  let publishStatus: Parameters<typeof sessions.observeThreadCompaction>[5] | undefined;
  const observe = spyOn(sessions, "observeThreadCompaction").mockImplementation(async (...args) => {
    publishStatus = args[5];
  });
  const owner = { port: 8027, workspaceKey, sessionId: "session", threadId: "thread" };
  const target = { session_id: owner.sessionId, thread_id: owner.threadId };
  let renderer!: ReactTestRenderer;
  try {
    act(() => { renderer = create(<ThreadStatusBar {...props()} threadOwner={owner} systemNotices={{ onPickModel: pickModel }} />); });
    act(() => publishStatus!({ ...target, status: "recompressing", task_id: "summary-2" }));
    click(renderer, "recompaction");
    const switching = panel(renderer, "recompaction").findByType("button");
    expect(switching.children).toEqual(["切换模型方案"]);
    const anchor = {};
    act(() => switching.props.onClick({ currentTarget: anchor }));
    expect(pickModel).toHaveBeenCalledWith(anchor);
    act(() => publishStatus!({ ...target, status: "idle" }));
    expect(renderer.root.findAllByProps({ "data-status-section": "recompaction" })).toHaveLength(0);
    for (const [limit, scope, expected] of [
      ["compaction", "request", "本地的压缩采用阈值"],
      ["capacity", "retained", "必须保留的内容已超出"],
    ]) {
      const notice = { id: limit, kind: "execution" as const, message: "context-capacity-exceeded",
        details: { context_budget: { input_tokens: 100, input_budget_tokens: 100, blocking_limit: limit, scope } } };
      act(() => renderer.update(<ThreadStatusBar {...props()} threadOwner={owner}
        systemNotices={{ onPickModel: pickModel, selected: notice }} />));
      const detail = panel(renderer, "system").findByType("p").children.join("");
      expect(detail).toContain(expected);
      expect(detail).toContain("有效输入预算更大的模型");
    }
    expect(observe).toHaveBeenCalledTimes(1);
  } finally {
    act(() => renderer?.unmount());
    observe.mockRestore();
  }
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
  act(() => renderer.update(<ThreadStatusBar {...props()} mcpAuthorizationHref={href} backendBlocked />));
  expect(visiblePanels(renderer)).toEqual(["mcp-authorization"]);
  expect(panel(renderer, "mcp-authorization").findAllByType("a")).toHaveLength(0);
  act(() => renderer.update(<ThreadStatusBar {...props()} mcpAuthorizationHref={href} />));
  expect(panel(renderer, "mcp-authorization").findByType("a").props.href).toBe(href);
  act(() => renderer.unmount());
});

test("只有当前线程的活动确认等待才读取，终态与历史不触发查询", async () => {
  const read = spyOn(jobs, "getThreadToolApprovals").mockResolvedValue([]);
  const observe = spyOn(sessions, "observeThreadCompaction").mockResolvedValue();
  const activity: MessageStreamActivity = {
    activity_id: "wait-one", kind: "approval.wait", status: "waiting",
    scope_ref: "turn", cancellable: true, resumable: false,
    side_effect_policy: "none", resource_refs: [], detail_available: false,
  };
  const waiting: ConversationView = {
    conversationId: "live-turn", sessionId: "session-long", threadId: "thread-main",
    displayMode: "live", source: "pending", pending: true, status: "running",
    jobId: "job-one", userMessage: null, events: [],
    messageStream: {
      connectionStatus: "connected", streamStatus: "open", lastEventSeq: 10,
      failure: null, resumable: false, activities: [activity],
    },
  };
  let renderer: ReactTestRenderer | undefined;
  let menu: ChatItemMenuRequest | undefined;
  let measure = () => {};
  const row = { clientWidth: 380, ownerDocument: { defaultView: { ResizeObserver: class {
    constructor(callback: () => void) { measure = callback; }
    observe() {}
    disconnect() {}
  } } } };
  async function render(conversations: ConversationView[], threadId = "thread-main", blocked = false) {
    await act(async () => {
      const element = <ChatItemMenuContext.Provider value={request => { menu = request; }}>
        <ThreadStatusBar {...props()} conversations={conversations} mcpAuthorizationHref="/mcp/authorization" backendBlocked={blocked} active={!blocked}
          threadOwner={{ port: 8014, workspaceKey, sessionId: "session-long", threadId }} />
      </ChatItemMenuContext.Provider>;
      if (renderer) renderer.update(element);
      else renderer = create(element, { createNodeMock: element => element.props.role === "group" ? row : null });
    });
  }
  try {
    await render([]);
    await render([{ ...waiting, messageStream: undefined }]);
    await render([{ ...waiting, threadId: "other-thread" }]);
    await render([{ ...waiting, sessionId: "other-session" }]);
    await render([{ ...waiting, displayMode: "history", source: "turn" }]);
    await render([{ ...waiting, status: "done" }]);
    await render([{ ...waiting, messageStream: { ...waiting.messageStream!, activities: [{ ...activity, status: "completed" }] } }]);
    expect(read).not.toHaveBeenCalled();

    // SSE 与刷新恢复的快照都通过同一 ConversationView 入口。
    await render([waiting]);
    expect(read).toHaveBeenCalledTimes(1);
    expect(read.mock.calls[0].slice(0, 4)).toEqual([8014, workspaceKey, "session-long", "thread-main"]);
    const announcement = () => renderer!.root.findByProps({ className: "thread-status-announcement" });
    const approvalAnnouncement = announcement().findAllByType("span").at(1);
    expect(announcement().props["aria-atomic"]).toBe(false);
    expect(renderer!.root.findByProps({ "data-status-section": "approval" })).toBeTruthy();
    row.clientWidth = 80;
    act(measure);
    const overflow = renderer!.root.findByProps({ "data-status-menu": "" });
    expect(renderer!.root.findByProps({ role: "group" }).findAllByType("button")).toHaveLength(1);
    expect(announcement().findAllByType("span").at(1)).toBe(approvalAnnouncement);
    act(() => overflow.props.onClick({ currentTarget: menuSource }));
    expect(menu?.actions.map(action => action.id)).toEqual(["approval", "mcp-authorization"]);
    act(() => { void menu!.actions[0].run(); });
    expect(visiblePanels(renderer!)).toEqual(["approval"]);
    await render([waiting]);
    expect(read).toHaveBeenCalledTimes(1);
    const firstSignal = read.mock.calls[0][4];
    await render([waiting], "thread-main", true);
    expect(visiblePanels(renderer!)).toEqual(["approval"]);
    expect(read).toHaveBeenCalledTimes(1);
    const next = { ...waiting, messageStream: { ...waiting.messageStream!, activities: [{ ...activity, activity_id: "wait-two" }] } };
    await render([next]);
    expect(firstSignal?.aborted).toBe(true);
    expect(read).toHaveBeenCalledTimes(2);
    const nextSignal = read.mock.calls[1][4];
    await render([next], "other-thread");
    expect(nextSignal?.aborted).toBe(true);
    expect(read).toHaveBeenCalledTimes(2);
    await render([waiting]);
    expect(read).toHaveBeenCalledTimes(3);
    const restoredSignal = read.mock.calls[2][4];
    await render([{ ...waiting, status: "error" }]);
    expect(restoredSignal?.aborted).toBe(true);
  } finally {
    if (renderer) act(() => renderer!.unmount());
    read.mockRestore();
    observe.mockRestore();
  }
});

test("紧凑栏、溢出菜单和详情区域使用同一标题，原因更新不改变展开状态", () => {
  let renderer!: ReactTestRenderer;
  let menu: ChatItemMenuRequest | undefined;
  const view = (message: string) => <ChatItemMenuContext.Provider value={request => { menu = request; }}>
    <ThreadStatusBar {...props()} availability={{ kind: "connection", message }} conversations={[queued]} tasks={tasks}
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

test("极窄状态栏只保留一个入口，菜单仍可打开待授权详情", () => {
  let menu: ChatItemMenuRequest | undefined;
  class ResizeObserver {
    observe() {}
    disconnect() {}
  }
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(
    <ChatItemMenuContext.Provider value={request => { menu = request; }}>
      <ThreadStatusBar {...props()} mcpAuthorizationHref="/mcp/authorization" conversations={[queued]} />
    </ChatItemMenuContext.Provider>, {
      createNodeMock: element => element.props.role === "group"
        ? { clientWidth: 86, ownerDocument: { defaultView: { ResizeObserver } } } : null,
    }); });
  const buttons = renderer.root.findByProps({ className: "thread-status-row" }).findAllByType("button");
  expect(buttons).toHaveLength(1);
  expect(buttons[0].props["aria-label"]).toContain("MCP 授权");
  act(() => buttons[0].props.onClick({ currentTarget: menuSource }));
  expect(menu?.actions.map(action => action.label)).toEqual(["MCP 授权", "队列 1"]);
  act(() => { void menu!.actions[0].run(); });
  expect(visiblePanels(renderer)).toEqual(["mcp-authorization"]);
  act(() => renderer.unmount());
});

test("返回已缓存的活动页会取消在途翻页，迟到响应不改变当前页", async () => {
  const owner = {
    port: 49867, sessionId: "session", threadId: "thread",
    workspaceKey,
  };
  let current!: ReturnType<typeof useActivityNoticePage>;
  function ActivityPage() {
    current = useActivityNoticePage(owner, "turn", undefined, undefined, true);
    return null;
  }
  const page = (id: string, previous_before?: string, next_after?: string) => Response.json({
    request_id: `request-${id}`,
    data: { items: [{ notice_id: id, kind: "resource.operation", status: "failed" }], previous_before, next_after },
  });
  const received = Promise.withResolvers<AbortSignal>();
  const late = Promise.withResolvers<Response>();
  const requested: string[] = [];
  let thirdAttempts = 0;
  const original = globalThis.fetch;
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    if (url.pathname === "/api/gateway/auth/local-credential") {
      return Response.json({ request_id: "auth", data: { token: "test" } });
    }
    const after = url.searchParams.get("after");
    requested.push(after ?? "initial");
    if (!after) return page("first", undefined, "first");
    if (after === "first") return page("second", "second", "second");
    if (++thirdAttempts === 2) return Response.json({ detail: "历史续页暂不可用" }, { status: 503 });
    if (thirdAttempts === 3) return page("third", "third");
    received.resolve(init!.signal!);
    return late.promise;
  }, { preconnect: original.preconnect });
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<ActivityPage />); });
    expect(current.items[0].notice_id).toBe("first");
    await act(async () => current.next!());
    expect(current.items[0].notice_id).toBe("second");
    await act(async () => { current.next!(); await received.promise; });
    expect(current.loading).toBe(true);
    act(() => current.previous!());
    expect((await received.promise).aborted).toBe(true);
    await act(async () => late.resolve(page("third", "third")));
    expect(current.loading).toBe(false);
    expect(current.items[0].notice_id).toBe("first");
    await act(async () => current.next!());
    expect(current.items[0].notice_id).toBe("second");
    await act(async () => current.next!());
    expect(current.items[0].notice_id).toBe("second");
    expect(current.error).toContain("历史续页暂不可用");
    await act(async () => current.retry());
    expect(current.items[0].notice_id).toBe("third");
    expect(current.error).toBeUndefined();
    expect(requested).toEqual(["initial", "first", "second", "second", "second"]);
  } finally {
    act(() => renderer?.unmount());
    globalThis.fetch = original;
  }
});

test("同一执行转入历史时保留当前活动页，按原游标接管并随执行切换释放", async () => {
  const owner = {
    port: 49868, sessionId: "session", threadId: "thread",
    workspaceKey,
  };
  const activities: MessageStreamActivity[] = Array.from({ length: 65 }, (_, index) => ({
    activity_id: String(index), kind: "resource.operation", scope_ref: "test", status: "failed",
    cancellable: false, resumable: false, side_effect_policy: "none", resource_refs: [], detail_available: false,
  }));
  const stream = {
    turnStreamId: "stream", connectionStatus: "terminal", streamStatus: "completed",
    lastEventSeq: 0, failure: null, resumable: false, activities,
  } satisfies NonNullable<ConversationView["messageStream"]>;
  let current!: ReturnType<typeof useActivityNoticePage>;
  function ActivityPage({ live, added, ready, execution }: { live?: boolean; added?: boolean; ready?: boolean; execution: string }) {
    const snapshot = added ? { ...stream, activities: [...stream.activities, { ...stream.activities[0], activity_id: "new" }] } : stream;
    current = useActivityNoticePage(owner, "turn", execution, live ? snapshot : undefined, ready);
    return null;
  }
  const received = Promise.withResolvers<string | null>();
  const delayed = Promise.withResolvers<Response>();
  const original = globalThis.fetch;
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    if (url.pathname === "/api/gateway/auth/local-credential") {
      return Response.json({ request_id: "auth", data: { token: "test" } });
    }
    received.resolve(url.searchParams.get("after"));
    return delayed.promise;
  }, { preconnect: original.preconnect });
  let renderer!: ReactTestRenderer;
  try {
    act(() => { renderer = create(<ActivityPage execution="original" live />); });
    act(() => current.next!());
    expect(current.items.map(item => item.notice_id)).toEqual(["activity:stream:0"]);
    act(() => renderer.update(<ActivityPage execution="original" live added />));
    expect(current.items.map(item => item.notice_id)).toEqual(["activity:stream:0"]);
    act(() => current.previous!());
    expect(current.items[0].notice_id).toBe("activity:stream:new");
    act(() => current.next!());
    expect(current.items.map(item => item.notice_id)).toEqual(["activity:stream:1", "activity:stream:0"]);
    act(() => renderer.update(<ActivityPage execution="original" ready={false} added />));
    expect(current.loading).toBe(true);
    expect(current.items.map(item => item.notice_id)).toEqual(["activity:stream:1", "activity:stream:0"]);
    await act(async () => renderer.update(<ActivityPage execution="original" live ready added />));
    expect(await received.promise).toBe("activity:stream:2");
    expect(current.items.map(item => item.notice_id)).toEqual(["activity:stream:1", "activity:stream:0"]);
    await act(async () => delayed.resolve(Response.json({
      request_id: "history",
      data: { items: ["1", "0"].map(id => ({ notice_id: `activity:stream:${id}`, kind: "resource.operation", status: "failed", message: "历史正文" })),
        previous_before: "activity:stream:1" },
    })));
    expect(current.items[0].message).toBe("历史正文");
    expect(current.loading).toBe(false);
    act(() => renderer.update(<ActivityPage execution="retry" ready={false} />));
    expect(current.items).toEqual([]);
  } finally {
    act(() => renderer?.unmount());
    globalThis.fetch = original;
  }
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
  act(() => renderer.update(view({ ...props(), syncIssues: {execution: {id: "stopped", category: "stopped", message: "HTTP 503 原始错误"}} })));
  expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示 1");
  expect(panel(renderer, "system").findByType("strong").children).toContain("执行控制与队列同步失败");
  expect(messages).toEqual(["执行控制与队列同步失败: HTTP 503 原始错误"]);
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

test("冷启动和正式缓存共用可用性提示，去重并保留同步重试", () => {
  let retried = 0;
  let renderer!: ReactTestRenderer;
  const retryLoad = () => retried++;
  const view = (error: string | null, initializing = false, cached = true) => <ThreadStatusBar {...props()}
    timeline={{ ...props().timeline!, error, restoredFromCache: cached ? true : undefined }}
    availability={threadHistoryAvailability({ cached, initializing, error, retry: retryLoad })} />;
  act(() => { renderer = create(view(null, true)); });
  const trigger = () => renderer.root.findByProps({ "data-status-section": "availability" });
  const title = trigger().props["aria-label"];
  click(renderer, "availability");
  expect(panel(renderer, "availability").findByType("p").children.join("")).toContain("缓存");
  expect(panel(renderer, "availability").findAllByType("button")).toHaveLength(0);
  act(() => renderer.update(view("后端暂时无法同步")));
  expect(trigger().props["aria-label"]).toBe(title);
  expect(trigger().props["aria-expanded"]).toBe(true);
  expect(renderer.root.findAllByProps({ "data-status-section": "system" })).toHaveLength(0);
  expect(panel(renderer, "availability").findByType("p").children.join("")).toContain("后端暂时无法同步");
  act(() => panel(renderer, "availability").findByType("button").props.onClick());
  expect(retried).toBe(1);
  act(() => renderer.update(view("一次历史续页同步失败", false, false)));
  expect(trigger().props["aria-label"]).toBe(title);
  expect(panel(renderer, "availability").findByType("p").children.join("")).toContain("一次历史续页同步失败");
  expect(renderer.root.findAllByProps({ "data-status-section": "system" })).toHaveLength(0);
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

test("同文案分来源，关闭当前发生不写业务确认，诊断编号更新不复现，新发生仍可见", () => {
  const retry = mock(() => {});
  const issue = { id:"a", category:"stopped" as const, message:"连接已关闭", retry };
  const view = (id: string, diagnostic: string, execution = true) => <ThreadStatusBar {...props()}
    syncIssues={{transcript:{...issue,id,diagnostic}, ...(execution && {execution:issue})}} />;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view("a", "request_id=first")); });
  click(renderer, "system");
  const titles = () => panel(renderer, "system").findAllByType("strong").map(node => node.children.join(""));
  expect(titles()).toEqual(["会话正文同步失败", "执行控制与队列同步失败"]);
  act(() => panel(renderer, "system").findAllByProps({"aria-label":"关闭提示"})[0].props.onClick());
  act(() => renderer.update(view("a", "request_id=second")));
  expect(titles()).toEqual(["执行控制与队列同步失败"]);
  act(() => renderer.update(view("b", "request_id=third", false)));
  expect(titles()).toEqual(["会话正文同步失败"]);
  expect(retry).not.toHaveBeenCalled();
  act(() => renderer.unmount());
});

test("执行控制失败可重新读取状态，并在恢复后重新报告同一故障", () => {
  let refreshed = 0;
  let renderer!: ReactTestRenderer;
  const notice = { id: "execution-control", kind: "execution-control", message: "执行控制不可用", onRetry: () => refreshed++ } as const;
  const view = (failed: boolean) => <ThreadStatusBar {...props()}
    systemNotices={{ notices: failed ? [notice] : [] }} />;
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
    <ThreadStatusBar {...props()} conversations={[queued]} syncIssues={syncError ? {queue: {id: "read", category: "stopped", message: syncError}} : undefined} />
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
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列 2");
  expect(renderer.root.findAllByProps({ "data-status-section": "submissions" })).toHaveLength(0);
  click(renderer, "queue");
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "保留的恢复输入" } }));
  click(renderer, "queue");
  act(() => renderer.update(<ThreadStatusBar {...props()} conversations={[queued]} submission={{ ...submission, attention: false }} />));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  click(renderer, "queue");
  expect(renderer.root.findByType("textarea").props.value).toBe("保留的恢复输入");
  act(() => renderer.update(<ThreadStatusBar {...props()} submission={submission} />));
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列 1");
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

test("队列菜单复用原 writer，绑定菜单展示时的撤回目标", async () => {
  const calls: unknown[] = [];
  const value = { ...props(), conversations: [queued], queueActions: {
    onWithdraw: async (targets: readonly { messageId: string }[]) => {
      calls.push(targets.map(target => target.messageId));
      return Object.fromEntries(targets.map(target => [target.messageId, "withdrawn"]));
    },
    onSteer: async (...args: unknown[]) => { calls.push(args); } } };
  let renderer!: ReactTestRenderer;
  let menu: ChatItemMenuRequest | undefined;
  const view = (conversations: ThreadStatusBarProps["conversations"], backendBlocked = false) => <ChatItemMenuContext.Provider value={value => { menu = value; }}>
    <ThreadStatusBar {...value} conversations={conversations} backendBlocked={backendBlocked} />
  </ChatItemMenuContext.Provider>;
  act(() => { renderer = create(view([queued])); });
  click(renderer, "queue");
  const steerButton = () => renderer.root.findAllByType("button").find(button => button.props["aria-label"] === "引导")!;
  expect(steerButton().props["aria-haspopup"]).toBeUndefined();
  await act(async () => steerButton().props.onClick());
  expect(calls[0]).toEqual([queued.userMessage!.message_id, 7]);
  await act(async () => renderer.root.findAllByType("button").find(button =>
    button.props["aria-label"] === "撤回排队消息")!.props.onClick());
  expect(calls[1]).toEqual([queued.userMessage!.message_id]);
  const second = { ...queued, conversationId: "queued_later", jobId: "job_2", queueOperationId: "op_later", queueSteerable: false,
    userMessage: { ...queued.userMessage!, message_id: "queued_later" } };
  act(() => renderer.update(view([queued, second])));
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
  const previousScope = menu!.actions[0];
  const third = { ...queued, conversationId: "queued_new", jobId: "job_3",
    userMessage: { ...queued.userMessage!, message_id: "queued_new" } };
  act(() => renderer.update(view([queued, second, third])));
  await act(async () => previousScope.run());
  expect(calls).toHaveLength(3);
  expect(calls[2]).toEqual([queued.userMessage!.message_id, "queued_later"]);
  expect(panel(renderer, "queue").findAllByProps({ role: "alert" })).toHaveLength(0);
  act(() => renderer.update(view([third])));
  expect(panel(renderer, "queue").findAllByProps({ role: "listitem" }).map(row => row.props["data-message-id"])).toEqual(["queued_new"]);
  const toggleQueue = renderer.root.findByProps({ "data-status-section": "queue" }).props.onClick;
  act(() => renderer.update(view([])));
  act(() => toggleQueue());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view([queued])));
  expect(panel(renderer, "queue").props.hidden).toBe(true);
  act(() => renderer.unmount());
});

test("重连恢复引导按钮，本机恢复草稿继续保留", () => {
  function Draft() {
    const [text, setText] = useState("");
    return <textarea value={text} onChange={event => setText(event.target.value)} />;
  }
  const queueActions = { onSteer: async () => {} };
  const submission = { rows: [<Draft key="draft" />], attention: false, feedback: null };
  const view = (backendBlocked: boolean) => <ThreadStatusBar {...props()} conversations={[queued]}
    queueActions={queueActions} submission={submission} backendBlocked={backendBlocked} />;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view(false)); });
  click(renderer, "queue");
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "我编辑的恢复草稿" } }));
  const delivery = () => renderer.root.findByProps({ className: "chat-pending-direction-button" });
  expect(delivery().props["aria-haspopup"]).toBeUndefined();
  act(() => renderer.update(view(true)));
  expect(renderer.root.findAllByProps({ className: "chat-pending-direction-button" })).toHaveLength(0);
  act(() => renderer.update(view(false)));
  expect(delivery().props["aria-label"]).toBe("引导");
  expect(renderer.root.findByType("textarea").props.value).toBe("我编辑的恢复草稿");
  expect(visiblePanels(renderer)).toEqual(["queue"]);
  act(() => renderer.unmount());
});

test("边界切换失败只标记原消息，保留原边界，详细原因交给输出", async () => {
  const messages: string[] = [];
  const queueActions = { onSteer: async () => { throw new Error("HTTP 409 snapshot_version=7, current=8"); } };
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ComposerDiagnosticsContext.Provider value={message => messages.push(message)}>
    <ThreadStatusBar {...props()} conversations={[queued]} queueActions={queueActions} />
  </ComposerDiagnosticsContext.Provider>); });
  await act(async () => renderer.root.findByProps({ className: "chat-pending-direction-button" }).props.onClick());
  expect(renderer.root.findByProps({ className: "chat-pending-direction-button" }).props["aria-label"]).toBe("引导");
  expect(renderer.root.findAllByProps({ role: "listitem" })).toHaveLength(1);
  expect(renderer.root.findAllByType("span").filter(node => node.props.role === "alert")).toHaveLength(1);
  expect(JSON.stringify(renderer.toJSON())).not.toContain("HTTP 409");
  expect(messages).toEqual([`message_id=${queued.userMessage!.message_id}: HTTP 409 snapshot_version=7, current=8`]);
  act(() => renderer.unmount());
});

test("引导回执迟到且原行已离开时在队列内保留反馈", async () => {
  const change = Promise.withResolvers<void>();
  const reported: string[] = [];
  const queueActions = { onSteer: () => change.promise };
  const view = (conversations: ThreadStatusBarProps["conversations"]) =>
    <ComposerDiagnosticsContext.Provider value={message => reported.push(message)}>
      <ThreadStatusBar {...props()} conversations={conversations} queueActions={queueActions} />
    </ComposerDiagnosticsContext.Provider>;
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(view([queued])); });
  click(renderer, "queue");
  act(() => renderer.root.findByProps({ className: "chat-pending-direction-button" }).props.onClick());
  act(() => renderer.update(view([])));
  await act(async () => { change.reject(new Error("引导回执丢失")); });
  expect(visiblePanels(renderer)).toEqual([]);
  expect(renderer.root.findByProps({ "data-status-section": "queue" }).props["aria-label"]).toBe("队列");
  expect(renderer.root.findAllByProps({ "data-status-section": "system" })).toHaveLength(0);
  click(renderer, "queue");
  expect(panel(renderer, "queue").findAllByProps({ role: "alert" })).toHaveLength(0);
  expect(renderer.root.findByType(PanelFeedback).props.message).toContain("引导回执丢失");
  expect(reported).toEqual([`message_id=${queued.userMessage!.message_id}: 引导回执丢失`]);
  act(() => renderer.unmount());
});

test("撤回失败使队列入口重新出现，但详情保持折叠", async () => {
  const removal = Promise.withResolvers<Record<string, string>>();
  const queueActions = { onWithdraw: () => removal.promise };
  let renderer!: ReactTestRenderer;
  const view = (conversations: ThreadStatusBarProps["conversations"], backendBlocked = false) => <ThreadStatusBar {...props()}
    conversations={conversations} queueActions={queueActions} backendBlocked={backendBlocked}
    availability={backendBlocked ? { kind: "connection", message: "会话正在同步" } : undefined} />;
  act(() => { renderer = create(view([queued])); });
  click(renderer, "queue");
  const button = renderer.root.findAllByType("button").find(node => node.props["aria-label"] === "撤回排队消息")!;
  act(() => button.props.onClick());
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view([])));
  await act(async () => removal.reject(new Error("撤回回执丢失")));
  expect(visiblePanels(renderer)).toEqual([]);
  click(renderer, "queue");
  expect(panel(renderer, "queue").findAllByProps({ role: "alert" })).toHaveLength(0);
  expect(renderer.root.findByType(PanelFeedback).props.message).toContain("撤回回执丢失");
  act(() => renderer.update(view([], true)));
  expect(renderer.root.findAllByProps({ "data-status-section": "queue" })).toHaveLength(0);
  act(() => renderer.update(view([])));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("重连后迟到的撤回错误只写入诊断，不恢复队列提示", async () => {
  const removal = Promise.withResolvers<Record<string, string>>();
  const messages: string[] = [];
  const report = (message: string) => messages.push(message);
  const queueActions = { onWithdraw: () => removal.promise };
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
  const oldRemoval = Promise.withResolvers<Record<string, string>>();
  const newRemoval = Promise.withResolvers<Record<string, string>>();
  let calls = 0;
  const queueActions = { onWithdraw: () => (++calls === 1 ? oldRemoval : newRemoval).promise };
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
  await act(async () => oldRemoval.resolve({ queued: "withdrawn" }));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.update(view(false, [])));
  await act(async () => newRemoval.resolve({ queued: "withdrawn" }));
  expect(renderer.toJSON()).toBeNull();
  act(() => renderer.unmount());
});

test("停止请求只改变原停止按钮的忙碌状态，不增加菜单或提示块", () => {
  const callbacks = { onControl() {}, onRefreshControl() {}, onSend() {} };
  const controls = { ...callbacks, hasContent: false, sendBlocked: false, hasActiveJob: true, controlReady: true,
    canResume: false, defaultStopAction: "pause" as const, defaultEnterAction: "queue" as const,
  };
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
    onSend() { calls.push("send"); },
    onSetDefaultStopAction(action: string) { calls.push(`default:${action}`); },
    onSetDefaultEnterAction(action: string) { calls.push(`enter:${action}`); },
  };
  const props = { ...callbacks, hasContent: true, sendBlocked: false, hasActiveJob: true, controlReady: true, stopPending: false,
    canResume: false, defaultStopAction: "pause" as const, defaultEnterAction: "queue" as const,
  };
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
      ["send", false], ["pause", hasActiveJob], ["interrupt", hasActiveJob], ["stop", true],
    ]);
    expect(menu?.submenus?.[0].actions.map(item => item.id)).toEqual([
      "default.pause", "default.interrupt", "enter.queue", "enter.steer",
    ]);
  }
  act(() => renderer.update(view({ canResume: true })));
  expect(primary().props["aria-label"]).toBe("继续");
  expect(primary().props["aria-disabled"]).toBe(false);
  openMenu();
  expect(menu?.actions.find(item => item.id === "resume")?.enabled).toBe(true);
  expect(menu?.actions.find(item => item.id === "interrupt")?.enabled).toBe(true);
  expect(menu?.actions.find(item => item.id === "stop")?.enabled).toBe(true);
  expect(menu?.actions.filter(item => item.id.startsWith("send")).map(item => item.label)).toEqual(["排队"]);
  const defaults = menu?.submenus?.[0].actions ?? [];
  expect(defaults.map(item => [item.id, item.checked])).toEqual([
    ["default.pause", true], ["default.interrupt", false], ["enter.queue", true], ["enter.steer", false],
  ]);
  act(() => { void defaults.find(item => item.id === "default.interrupt")!.run(); });
  act(() => { void defaults.find(item => item.id === "enter.steer")!.run(); });
  expect(calls).toEqual(["default:interrupt", "enter:steer"]);
  act(() => renderer.update(view({ defaultStopAction: "interrupt" })));
  act(() => primary().props.onClick({}));
  act(() => renderer.update(view({ canResume: true })));
  expect(primary().props["aria-label"]).toBe("继续");
  act(() => primary().props.onClick({}));
  act(() => renderer.update(view({ hasActiveJob: false })));
  expect(primary().props["aria-label"]).toBe("发送消息");
  act(() => primary().props.onClick({}));
  expect(calls).toEqual(["default:interrupt", "enter:steer", "interrupt", "resume", "send"]);
  act(() => renderer.unmount());
});
