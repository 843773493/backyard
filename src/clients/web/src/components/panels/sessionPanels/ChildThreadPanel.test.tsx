import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { renderToStaticMarkup } from "react-dom/server";
import type { ChildThreadSummary, TurnDetail } from "../../../types/backend";
import type { useInlineThreadConversation } from "../../../hooks/session/useInlineThreadConversation";
import type { SessionForkSourceSelection } from "../../../types/frontend";
import {
  threadActivityClass,
  threadActivityLabel,
} from "./threadActivity";
import ChildThreadPanel from "./ChildThreadPanel";
import { ChatItemMenuContext, type ChatItemMenuRequest } from "../../chat/itemContextMenu";
import { VirtuosoMockContext } from "react-virtuoso";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";

let animationFrameDescriptors: [PropertyDescriptor | undefined, PropertyDescriptor | undefined] | null = null;
const animationFrames = new Set<number>();
afterEach(() => {
  if (!animationFrameDescriptors) return;
  for (const id of animationFrames) clearTimeout(id);
  animationFrames.clear();
  restoreGlobalDescriptor("requestAnimationFrame", animationFrameDescriptors[0]);
  restoreGlobalDescriptor("cancelAnimationFrame", animationFrameDescriptors[1]);
  animationFrameDescriptors = null;
});

test("会话展开后直接展示 Thread，不插入标题、计数、归属说明或空提示栏", () => {
  const html = renderToStaticMarkup(<ChildThreadPanel {...panelProps()} />);
  expect(html).toContain('data-child-owner-session="ses_parent"');
  expect(html).toContain('data-thread-id="thr_main_canonical"');
  for (const name of ["panel-header", "resource-total-count", "child-thread-notice-slot"]) {
    expect(html).not.toContain(`class="${name}"`);
  }
  expect(html).not.toContain("刷新会话线程");
});

test("子线程新回复只标记对应目录行，和委派报告独立", () => {
  const html = renderToStaticMarkup(<ChildThreadPanel {...panelProps()} threads={[thread(1), thread(2)]}
    unreadThreads={new Set(["thr_child_2"])} />);
  const [others, child] = html.split('data-thread-id="thr_child_2"');
  expect(others).not.toContain("session-status-unread");
  expect(child).toContain("session-status-unread");
  expect(child).toContain("有新回复");
  expect(child).not.toContain("child-thread-report-link");
});

/** 递归提取 react-test-renderer 节点的全部文本。 */
function textOf(node: { children: ReadonlyArray<unknown> }): string {
  return node.children
    .map((child) =>
      typeof child === "string"
        ? child
        : textOf(child as { children: ReadonlyArray<unknown> }),
    )
    .join("");
}

function thread(
  index: number,
  overrides: Partial<ChildThreadSummary> = {},
): ChildThreadSummary {
  return {
    archive_operation: undefined,
    thread_id: `thr_child_${index}`,
    delegation_id: `del_child_${index}`,
    title: `委派：子任务 ${index}`,
    created_at: "2026-09-15T12:00:00Z",
    admission_state: "bound",
    activity: { thread_id: `thr_child_${index}`, status: "running", paused: false },
    sort_at: "2026-09-15T12:00:00Z",
    subagent_type: "general-purpose",
    ...overrides,
  };
}

function panelProps(overrides: {
  onRefresh?: () => void;
  onOpenMainThread?: () => void;
} = {}) {
  return {
    threads: [] as ChildThreadSummary[],
    loading: false,
    error: null as string | null,
    loaded: true,
    sessionId: "ses_parent",
    mainThreadId: "thr_main_canonical",
    activeThreadId: "thr_main_canonical",
    onRefresh: overrides.onRefresh ?? (() => {}),
    onOpenThread: (_thread: ChildThreadSummary) => {},
    onOpenMainThread: overrides.onOpenMainThread ?? (() => {}),
    conversation: {
      selectedThread: null,
      owner: null,
      media: { apiPort: 0, workspaceId: "workspace" },
      streams: undefined, streamFailure: undefined,
      selectionIntent: null,
      submissionRecovery: null,
      snapshot: { history: null, report: null, view: "history" as const, draft: "", loading: false, sending: false, error: null, accepted: null, paged: false },
      submitBlocked: null, selectThread: () => {}, selectThreadForOwner: () => {}, close: () => {}, setDraft: () => {},
    loadProcessDetails: async () => {}, refresh: async () => {}, refreshAfterSubmission: async () => {}, openReport: async () => {}, loadEarlier: async () => {}, send: async () => {}, isUnread: () => false,
      retainExecutionBodies: async () => {}, reportHistoryError: () => {}, retainProcess: () => ({ dispose() {}, readingChanged() {} }),
    },
  };
}

function openThreadMenu(renderer: ReactTestRenderer, threadId: string) {
  const row = renderer.root.findByProps({ "data-thread-id": threadId });
  const button = row.findAllByType("button").find(node => node.props.className.includes("child-thread-main"))!;
  const source = { isConnected: true, closest: () => null, getRootNode: () => ({}), ownerDocument: { getSelection: () => null } };
  button.props.onKeyDown({ key: "ContextMenu", target: source, currentTarget: source, preventDefault() {}, stopPropagation() {} });
}

describe("子会话线程面板", () => {
  test("首个可见行被删除后，同一分屏按下一个保留行恢复偏移，另一分屏仍停在顶部", () => {
    const props = panelProps();
    const panel = (rows: ChildThreadSummary[]) => <ChildThreadPanel {...props} threads={rows} />;
    const previous = [thread(3), thread(2), thread(1)];
    const next = [thread(6), thread(5), thread(4), thread(3), thread(1)];
    const split = (scrollTop: number) => {
      let committed = false;
      const list = {
        scrollTop,
        getBoundingClientRect: () => ({ top: 100, bottom: 160 }),
        children: previous.map((item, index) => ({
          getAttribute: () => item.thread_id,
          getBoundingClientRect: () => {
            const position = committed ? next.findIndex(row => row.thread_id === item.thread_id) : index;
            const top = 100 + position * 20 - list.scrollTop;
            return { top, bottom: top + 20 };
          },
        })),
      };
      function View({ rows }: { rows: ChildThreadSummary[] }) {
        React.useInsertionEffect(() => { committed = rows === next; }, [rows]);
        return panel(rows);
      }
      let renderer!: ReactTestRenderer;
      act(() => { renderer = create(<View rows={previous} />, {
        createNodeMock: element => element.props.className === "child-thread-children" ? list : null,
      }); });
      act(() => renderer.update(<View rows={next} />));
      act(() => renderer.unmount());
      return list.scrollTop;
    };
    expect(split(25)).toBe(65);
    expect(split(0)).toBe(0);
  });

  test("打开菜单后报告更新保持原行和 Fork 目标，关闭后恢复目录排序", async () => {
    const children = [thread(1), thread(2)];
    const forks: { threadId: string; point: SessionForkSourceSelection }[] = [];
    const opened: ChildThreadSummary[] = [];
    const selected: string[] = [];
    const props = panelProps();
    let menu: ChatItemMenuRequest | undefined;
    let renderer!: ReactTestRenderer;
    const view = (rows: ChildThreadSummary[]) => <ChatItemMenuContext.Provider value={request => { menu = request; }}>
      <ChildThreadPanel {...props} threads={rows} onOpenThread={value => opened.push(value)}
        onForkFromThread={(threadId, point) => forks.push({ threadId, point })}
        conversation={{ ...props.conversation, selectThread: id => selected.push(id) }} />
    </ChatItemMenuContext.Provider>;
    try {
      act(() => { renderer = create(view(children)); });
      expect(renderer.root.findAllByProps({ className: "child-thread-report-link" })).toHaveLength(0);
      const row = renderer.root.findByProps({ "data-thread-id": children[1].thread_id });
      expect(row.findAllByType("button")).toHaveLength(1);
      act(() => openThreadMenu(renderer, children[1].thread_id));
      act(() => menu?.onVisibilityChange?.(true));
      const completed = { ...children[1], activity: { ...children[1].activity, status: "completed" }, report_turn_id: "turn_report", report_status: "completed" } as const;
      act(() => renderer.update(view([completed, children[0]])));
      const childRows = () => renderer.root.findAllByType("article")
        .map(item => item.props["data-thread-id"]).filter(id => id?.startsWith("thr_child_"));
      expect(childRows()).toEqual([children[0].thread_id, completed.thread_id]);
      await act(async () => { await menu?.actions.find(action => action.id === "forkThread")?.run(); });
      expect(forks).toEqual([{ threadId: children[1].thread_id, point: {} }]);
      act(() => menu?.onVisibilityChange?.(false));
      expect(childRows()).toEqual([completed.thread_id, children[0].thread_id]);
      const report = row.findAllByType("button").find(node => node.props.className === "resource-icon-button child-thread-report-link")!;
      act(() => report.props.onClick());
      expect(opened).toEqual([]);
      expect(selected).toEqual([completed.thread_id]);
    } finally { act(() => renderer?.unmount()); }
  });

  test("原生工作台通过回调打开完整 Thread 编辑器", () => {
    const child = thread(1);
    const opened: ChildThreadSummary[] = [];
    const embedded: string[] = [];
    const props = panelProps();
    let renderer!: ReactTestRenderer;
    try {
      act(() => { renderer = create(<ChildThreadPanel {...props} threads={[child]}
        onOpenThread={value => opened.push(value)} conversation={{ ...props.conversation,
          selectThread: id => embedded.push(id),
        }} />); });
      const button = renderer.root.findByProps({ "data-thread-id": child.thread_id }).findByType("button");
      act(() => button!.props.onClick());
      expect(opened).toEqual([child]);
      expect(embedded).toEqual([]);
    } finally { act(() => renderer?.unmount()); }
  });
  test("列表已确认缺少所选报告来源时明确提示，不回退主线程", () => {
    const props = panelProps();
    const html = renderToStaticMarkup(<ChildThreadPanel {...props} conversation={{ ...props.conversation,
      selectionIntent: { workspaceId: "workspace", sessionId: "ses_parent", threadId: "missing-child", view: "report" },
    }} />);
    expect(html).toContain("所选子线程已不可用");
    expect(html).toContain('role="alert"');
    expect(html).not.toContain("child-thread-conversation");
  });

  test("子线程逐层展开时保持压缩前后的正文顺序和分支来源", async () => {
    animationFrameDescriptors = [Object.getOwnPropertyDescriptor(globalThis, "requestAnimationFrame"),
      Object.getOwnPropertyDescriptor(globalThis, "cancelAnimationFrame")];
    Object.defineProperty(globalThis, "requestAnimationFrame", { configurable: true, value: (callback: FrameRequestCallback) => {
      const id = Number(setTimeout(() => { animationFrames.delete(id); callback(0); }, 0));
      animationFrames.add(id);
      return id;
    } });
    Object.defineProperty(globalThis, "cancelAnimationFrame", { configurable: true, value: (id: number) => {
      animationFrames.delete(id); clearTimeout(id);
    } });
    const selected = thread(1);
    const turn: TurnDetail = {
      turn_id: "turn_child_order", job_id: "job_child_order", session_id: "ses_parent",
      source_view_id: "view_child_order", source_view_revision: 3,
      ordinal: 1, root_logical_item_ordinal: 0, revision: 1, status: "completed", items_view: "full",
      created_at: "2026-09-15T12:00:00Z", updated_at: "2026-09-15T12:00:01Z",
      user_messages: [{ message_id: "child_user_message", content: "子线程输入", attachments: [], created_at: "2026-09-15T12:00:00Z" }],
      final_response: "最终响应", items: [],
      activity_stats: { duration_ms: 100, item_count: 4 },
      response_items: [
        { id: "child_before", kind: "reasoning", projection: "detail", status: "completed",
          source: { message_sequence: 1, item_id: "child_item_before", logical_item_ordinal: 1 }, text: "压缩前思考" },
        { id: "child_summary", kind: "compaction_summary", projection: "detail", status: "completed",
          source: { message_sequence: 2, item_id: "child_item_summary", logical_item_ordinal: 2 }, text: "压缩摘要正文" },
        { id: "child_after", kind: "reasoning", projection: "detail", status: "completed",
          source: { message_sequence: 3, item_id: "child_item_after", logical_item_ordinal: 3 }, text: "压缩后思考" },
        { id: "child_final", kind: "final_text", projection: "detail", status: "completed", final: true,
          source: { message_sequence: 4, item_id: "child_item_final", logical_item_ordinal: 4,
            fork_point: { view_id: "view_child_final", view_revision: 4 } }, text: "最终响应" },
        { id: "child_context", kind: "context_notice", projection: "summary", context_kind: "agent_instructions",
          source: { message_sequence: 0, turn_id: "turn_child_order" }, context_model_call_id: "child_call",
          context_anchor: "before_user_message", context_anchor_ordinal: 0,
          context_content_ref: { kind: "item", item_id: "child_source" } },
      ],
    };
    const props = panelProps();
    const conversation: ReturnType<typeof useInlineThreadConversation> = {
      ...props.conversation,
      selectedThread: selected,
      snapshot: { ...props.conversation.snapshot, history: {
        thread_id: selected.thread_id, source_view_id: "view_child_order", source_view_revision: 3,
        projection_epoch: 1, items: [turn], internal_executions: [],
      } },
    };
    const clicks: { threadId: string; point: SessionForkSourceSelection }[] = [];
    let renderer: ReactTestRenderer;
    let menu: ChatItemMenuRequest | undefined;
    const forkAt = (kind: string) => {
      const node = renderer!.root.find(node => typeof node.type === "string" && (
        kind === "user" ? node.props.className === "child-thread-user chat-user-text"
          : typeof node.props["data-response-sources"] === "string"
            && JSON.parse(node.props["data-response-sources"])[0].source.item_id === kind
      ));
      const source = { isConnected: true, closest: () => null, getRootNode: () => ({}), ownerDocument: { getSelection: () => null } };
      node.props.onKeyDown({ key: "ContextMenu", target: source, currentTarget: source, preventDefault() {}, stopPropagation() {} });
      menu!.actions.find(action => action.id === "forkItem")!.run();
    };
    act(() => {
      renderer = create(<VirtuosoMockContext.Provider value={{ viewportHeight: 420, itemHeight: 100 }}><ChatItemMenuContext.Provider value={request => { menu = request; }}>
        <ChildThreadPanel {...props} threads={[selected]} conversation={conversation}
          onForkFromThread={(threadId, point) => { clicks.push({ threadId, point }); }} />
      </ChatItemMenuContext.Provider></VirtuosoMockContext.Provider>, { createNodeMock: () => ({
        offsetHeight: 420, offsetWidth: 400, scrollHeight: 420, scrollTop: 0, style: {},
        addEventListener: () => {}, removeEventListener: () => {},
        getRootNode: () => ({}),
        getBoundingClientRect: () => ({ width: 400, height: 420 }),
        querySelector: () => null,
        closest: () => null,
      }) });
    });
    const html = JSON.stringify(renderer!.toJSON());
    expect(html).toContain("child_context");
    expect(html.indexOf("child_context")).toBeLessThan(html.indexOf("子线程输入"));
    const sources = () => renderer!.root.findAll((node) =>
      typeof node.type === "string" && typeof node.props["data-response-sources"] === "string",
    ).flatMap((node) => (JSON.parse(node.props["data-response-sources"]) as NonNullable<TurnDetail["response_items"]>)
      .map(({ id, kind, source }) => ({ id, kind, source })));
    const expected = turn.response_items!.map(({ id, kind, source }) => ({ id, kind, source }));
    expect(sources()).toEqual([expected[3]]);
    act(() => { forkAt("child_item_final"); });
    expect(clicks).toEqual([{ threadId: selected.thread_id, point: {
      sourceViewId: "view_child_final", sourceViewRevision: 4, itemId: "child_item_final",
    } }]);
    const toggle = renderer!.root.findByProps({ className: "chat-thinking-toggle" });
    await act(async () => { await toggle.props.onClick(); });
    expect(sources()).toEqual([expected[3]]);
    const groups = renderer!.root.findAllByProps({ className: "chat-activity-group" });
    expect(groups).toHaveLength(2);
    for (const group of groups) {
      await act(async () => { group.findByType("button").props.onClick(); });
      const thought = group.findByProps({ className: "chat-activity-item" });
      await act(async () => { thought.findByType("button").props.onClick(); });
    }
    const compaction = renderer!.root.findByProps({ className: "chat-compaction-summary" });
    await act(async () => { compaction.findByType("button").props.onClick(); });
    expect(sources()).toEqual([expected[0], expected[2], expected[3]]);
    expect(textOf(renderer!.root).match(/压缩前思考|压缩摘要正文|压缩后思考|最终响应/g)).toEqual([
      "压缩前思考", "压缩摘要正文", "压缩后思考", "最终响应",
    ]);
    act(() => {
      const item = renderer!.root.findByProps({ "data-chat-item-id": "child_after" });
      const source = { isConnected: true, closest: () => null, getRootNode: () => ({}), ownerDocument: { getSelection: () => null } };
      item.props.onKeyDown({ key: "ContextMenu", target: source, currentTarget: source, preventDefault() {}, stopPropagation() {} });
      menu!.actions.find(action => action.id === "forkItem")!.run();
    });
    expect(clicks).toEqual([{ threadId: selected.thread_id, point: {
      sourceViewId: "view_child_final", sourceViewRevision: 4, itemId: "child_item_final",
    } }, { threadId: selected.thread_id, point: {
      sourceViewId: turn.source_view_id, sourceViewRevision: turn.source_view_revision, itemId: "child_item_after",
    } }]);
    await act(async () => { await toggle.props.onClick(); });
    expect(sources()).toEqual([expected[3]]);
    act(() => { forkAt("user"); });
    expect(clicks[clicks.length - 1]).toEqual({ threadId: selected.thread_id, point: {
      sourceViewId: turn.source_view_id, sourceViewRevision: turn.source_view_revision, turnId: turn.turn_id,
    } });
    const threadFork = renderer!.root.findAllByType("button").find((node) => node.props.children === "从此线程创建分支");
    expect(threadFork).toBeDefined();
    act(() => { threadFork!.props.onClick(); });
    expect(clicks[clicks.length - 1]).toEqual({ threadId: selected.thread_id, point: {} });
    act(() => renderer!.unmount());
  });

  test("单行列表只渲染标题、状态及可用的报告入口", () => {
    const html = renderToStaticMarkup(
      <ChildThreadPanel
        {...panelProps()}
        threads={[
          thread(1, { report_turn_id: "turn_report", report_status: "completed" }),
          thread(2, {
            admission_state: "pending",
            activity: { thread_id: "thr_child_2", status: "pending", paused: false },
            title: "委派：等待中任务",
          }),
          thread(3, {
            admission_state: "cancelled",
            activity: { thread_id: "thr_child_3", status: "failed", paused: false },
          }),
        ]}
      />,
    );

    expect(html).toContain("委派：子任务 1");
    expect(html).toContain("委派：等待中任务");
    expect(html).not.toContain("general-purpose");
    expect(html).toContain("等待启动");
    expect(html).toContain("运行中");
    expect(html).toContain("失败");
    // created_at 走 formatDateTime（本地时区），断言包含日期部分即可。
    expect(html).not.toContain("2026/09/15");
    expect(html.match(/child-thread-report-link/g)).toHaveLength(1);
    expect(html).toContain('data-activity-status="failed"');
    expect(html).toContain("child-thread-status-failed");
    expect(html).toContain("child-thread-status-pending");
    expect(html).toContain('data-thread-id="thr_main_canonical"');
    expect(html).toContain("主线程");
  });

  test("空态与错误态互斥展示", () => {
    const emptyHtml = renderToStaticMarkup(<ChildThreadPanel {...panelProps()} mainThreadId={null} />);
    expect(emptyHtml).toContain("当前会话还没有子线程");

    const errorHtml = renderToStaticMarkup(
      <ChildThreadPanel
        {...panelProps()}
        error="请求失败 409 Conflict: 会话目录索引异常"
      />,
    );
    expect(errorHtml).toContain("会话线程加载失败");
    expect(errorHtml).toContain("会话目录索引异常");
    expect(errorHtml).not.toContain("当前会话还没有子线程");

    const noSessionHtml = renderToStaticMarkup(
      <ChildThreadPanel {...panelProps()} sessionId="" />,
    );
    expect(noSessionHtml).toContain("选择会话后查看其线程");
  });

  test("主 Thread 直接展示为列表项并打开对话", () => {
    const opened: string[] = [];
    const props = panelProps();
    let tree!: ReactTestRenderer;
    try {
      act(() => { tree = create(<ChildThreadPanel {...props}
        onOpenMainThread={() => opened.push(props.mainThreadId)} />); });
      expect(tree.root.findAllByProps({ "data-thread-id": props.mainThreadId })).toHaveLength(1);
      expect(tree.root.findAllByProps({ className: "empty-state" })).toHaveLength(0);
      act(() => tree.root.findByProps({ "aria-label": "打开主线程对话" }).props.onClick());
      expect(opened).toEqual([props.mainThreadId]);
    } finally { act(() => tree?.unmount()); }
  });

  test("只在加载失败时显示重试按钮，会话缺失时不提供重试", () => {
    let refreshes = 0;
    let renderer: ReactTestRenderer;
    act(() => {
      renderer = create(
        <ChildThreadPanel
          {...panelProps({ onRefresh: () => { refreshes += 1; } })}
          threads={[thread(1)]}
          error="请求失败"
        />,
      );
    });

    act(() => renderer!.root.findByProps({ className: "panel-feedback-toggle" }).props.onClick());
    const refreshButton = renderer!.root.findAllByType("button").find(button => button.props["aria-label"] === "重试")!;
    act(() => refreshButton.props.onClick());
    expect(refreshes).toBe(1);
    expect(refreshButton.props.disabled).toBeFalsy();
    renderer!.unmount();

    let disabledRenderer: ReactTestRenderer;
    act(() => {
      disabledRenderer = create(
        <ChildThreadPanel {...panelProps()} sessionId="" error="请求失败" />,
      );
    });
    act(() => disabledRenderer!.root.findByProps({ className: "panel-feedback-toggle" }).props.onClick());
    expect(disabledRenderer!.root.findAllByProps({ "aria-label": "重试" })).toHaveLength(0);
    disabledRenderer!.unmount();
  });

  test("main thread ID 尚未解析时不允许选择主线程", () => {
    const selected: string[] = [];
    let renderer: ReactTestRenderer;
    act(() => {
      renderer = create(
        <ChildThreadPanel
          {...panelProps({
            onOpenMainThread: () => { selected.push("thr_main_canonical"); },
          })}
          mainThreadId={null}
        />,
      );
    });

    const mainRow = renderer!.root.findAllByType("button").find(node => node.props["aria-label"] === "打开主线程对话")!;
    expect(mainRow.props.disabled).toBe(true);
    act(() => mainRow.props.onClick());
    expect(selected).toEqual([]);
    renderer!.unmount();
  });

  test("Thread 列表只提供对话打开及资源操作，不提供调试跳转", () => {
    const selected: string[] = [];
    let renderer: ReactTestRenderer;
    act(() => {
      renderer = create(
        <ChildThreadPanel
          {...panelProps({
            onOpenMainThread: () => { selected.push("thr_main_canonical"); },
          })}
          threads={[thread(1), thread(2)]}
          activeThreadId="thr_child_2"
          onOpenThread={child => selected.push(child.thread_id)}
        />,
      );
    });

    const rows = renderer!.root.findAllByType("button").filter(node => node.props.className?.split(" ").includes("child-thread-main")).slice(1);
    expect(rows).toHaveLength(2);
    expect(renderer!.root.findAllByProps({ className: "codicon codicon-debug" })).toHaveLength(0);
    expect(renderer!.root.findAllByType("button").filter(node => String(node.props["aria-label"]).startsWith("调试子线程："))).toHaveLength(0);
    act(() => rows[0]!.props.onClick());
    const mainRow = renderer!.root.findAllByType("button").find(node => node.props["aria-label"] === "打开主线程对话")!;
    act(() => mainRow.props.onClick());
    expect(selected).toEqual(["thr_child_1", "thr_main_canonical"]);
    // 打开对话仍保留真实执行状态与当前编辑器的选中态。
    const statuses = renderer!.root.findAll(
      (node) => typeof node.props.className === "string"
        && node.props.className.split(" ").includes("child-thread-status"),
    );
    expect(statuses.map((node) => textOf(node))).toEqual(["运行中", "运行中"]);
    expect(rows[1]!.props["aria-current"]).toBe("page");
    renderer!.unmount();
  });

  test("复制 ID 菜单把子会话 ID 写入剪贴板并提示", async () => {
    const written: string[] = [];
    // 测试环境没有真实剪贴板，mock 顶层 Clipboard API。
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", {
      value: {
        writeText: async (text: string) => {
          written.push(text);
        },
      },
      configurable: true,
    });

    try {
      let menu: ChatItemMenuRequest | undefined;
      let renderer: ReactTestRenderer;
      act(() => {
        renderer = create(
          <ChatItemMenuContext.Provider value={request => { menu = request; }}>
            <ChildThreadPanel {...panelProps()} threads={[thread(1)]} />
          </ChatItemMenuContext.Provider>,
        );
      });
      expect(
        renderer!.root.findAllByProps({ className: "child-thread-notice-slot" }),
      ).toHaveLength(0);
      act(() => openThreadMenu(renderer, "thr_child_1"));
      await act(async () => {
        await menu!.actions.find(action => action.id === "copyThreadId")!.run();
      });
      expect(written).toEqual(["thr_child_1"]);
      expect(renderer!.root.findByProps({ className: "feedback-announcement" }).children).toEqual(["已复制 child thread ID: thr_child_1"]);
      expect(renderer!.root.findByProps({ className: "codicon child-thread-icon codicon-check" })).toBeDefined();
      expect(renderer!.root.findAllByProps({ className: "child-thread-notice-slot" })).toHaveLength(0);
      renderer!.unmount();
    } finally {
      Object.defineProperty(navigator, "clipboard", {
        value: originalClipboard,
        configurable: true,
      });
    }
  });
});

describe("子会话线程状态展示口径", () => {
  test("协议状态映射中文标签和配色", () => {
    expect(threadActivityLabel({ status: "pending", paused: false })).toBe("等待启动");
    expect(threadActivityLabel({ status: "running", paused: false })).toBe("运行中");
    expect(threadActivityLabel({ status: "completed", paused: false })).toBe("已完成");
    expect(threadActivityLabel({ status: "failed", paused: false })).toBe("失败");
    expect(threadActivityLabel({ status: "waiting_user", paused: true })).toBe("等待用户 · 后续已暂停");
    expect(threadActivityLabel({ status: "interrupted", paused: false })).toBe("已中断");
    expect(threadActivityClass("pending")).toBe("child-thread-status-pending");
    expect(threadActivityClass("running")).toBe("child-thread-status-running");
    expect(threadActivityClass("failed")).toBe("child-thread-status-failed");
  });
});
