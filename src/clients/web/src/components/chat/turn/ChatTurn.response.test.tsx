import { TranscriptTestView } from "../../../tests/fixtures/transcriptView";
import { describe, expect, test } from "bun:test";
import type { ContextType } from "react";
import { act, create } from "react-test-renderer";
import { renderToStaticMarkup } from "react-dom/server";
import { ChatHoverContext } from "../itemContextMenu";
import { OpenHistoricalNoticeContext } from "../TranscriptViewContext";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";
import { formatDateTime } from "../../../utils/format";
import OriginalChatTurn from "./ChatTurn";
import { chatTurnProps, conversation } from "./chatTurnTestFixtures";
import type { TurnResponseItem } from "../../../types/backend";
import { WorkspaceFileReferenceProvider } from "../../workspace/WorkspaceFileReferenceContext";

function mockVisibility() {
  const original = Object.getOwnPropertyDescriptor(globalThis, "IntersectionObserver");
  const observations = new Map<Element, (ratio: number) => void>();
  class Observer {
    private target?: Element;
    constructor(private readonly callback: IntersectionObserverCallback) {}
    observe(target: Element) {
      this.target = target;
      observations.set(target, ratio => this.callback(
        [{target, isIntersecting: ratio > 0, intersectionRatio: ratio} as IntersectionObserverEntry],
        this as unknown as IntersectionObserver,
      ));
    }
    disconnect() { if (this.target) observations.delete(this.target); }
  }
  Object.defineProperty(globalThis, "IntersectionObserver", {configurable: true, value: Observer});
  return {
    show: (target: Element, ratio = 1) => observations.get(target)?.(ratio),
    restore: () => restoreGlobalDescriptor("IntersectionObserver", original),
  };
}

describe("ChatTurn response 展示", () => {
  test("同轮只有最新图片组默认打开，用户选择在实时转历史后继续生效", () => {
    const value = { ...conversation("running"), threadId: "thr_web_replay" };
    const read = (name: string, sequence: number, canonical = false): TurnResponseItem[] => {
      const modelCall = `model-${name}`;
      const toolCall = canonical ? `${modelCall}:tool-call:${name}` : name;
      const source = { message_sequence: sequence, model_call_id: modelCall };
      return [
        { id: name, kind: "tool_call", source, projection: "summary", status: "completed", tool_call_id: toolCall, tool_name: "read_file" },
        { id: `${name}-result`, kind: "tool_result", source: { ...source, item_id: canonical ? `stored-${name}` : `${name}-result` },
          projection: "summary", status: "completed", tool_call_id: toolCall, tool_name: "read_file", carrier_type: "image" },
      ];
    };
    const divider = (sequence: number): TurnResponseItem => ({ id: `separator-${sequence}`, kind: "text",
      source: { message_sequence: sequence }, projection: "detail", status: "completed", text: "接着读另一组" });
    const show = (parts: TurnResponseItem[], displayMode: "live" | "history" = "live") => <TranscriptTestView>
      <WorkspaceFileReferenceProvider apiPort={0} workspaceId="workspace" onOpenInEditor={() => {}}
        onOpenInFiles={() => {}} onRevealInFiles={() => {}} onCopyUri={async () => {}}>
        <OriginalChatTurn {...chatTurnProps({ ...value, displayMode, responseItems: parts })} />
      </WorkspaceFileReferenceProvider>
    </TranscriptTestView>;
    const first = [...read("a", 1), ...read("b", 2)];
    const second = [...first, divider(3), ...read("c", 4)];
    const third = [...second, divider(5), ...read("d", 6)];
    let renderer!: ReturnType<typeof create>;
    act(() => { renderer = create(show(read("a", 1))); });
    const toggles = () => renderer.root.findAllByProps({ className: "chat-thinking-toggle chat-read-images-toggle" });
    const expanded = () => toggles().map(button => button.props["aria-expanded"]);
    const thumbnails = () => renderer.root.findAllByProps({ className: "chat-read-image" }).length;
    try {
      expect(expanded()).toEqual([true]);
      act(() => renderer.update(show(first)));
      expect(expanded()).toEqual([true]);
      expect(thumbnails()).toBe(2);

      act(() => renderer.update(show(second)));
      expect(expanded()).toEqual([false, true]);
      expect(thumbnails()).toBe(1);
      act(() => toggles()[0].props.onClick());
      act(() => toggles()[1].props.onClick());
      expect(expanded()).toEqual([true, false]);

      act(() => renderer.update(show(third)));
      expect(expanded()).toEqual([true, false, true]);
      const history = [...read("older", 0, true), divider(0), ...read("a", 1, true), ...read("b", 2, true),
        divider(3), ...read("c", 4, true), divider(5), ...read("d", 6, true)];
      act(() => renderer.update(show(history, "history")));
      expect(expanded()).toEqual([false, true, false, true]);
    } finally { act(() => renderer.unmount()); }
  });

  test("气泡悬停使用发送、执行开始和最终输出的独立时间", async () => {
    const value = conversation("queued");
    const sent = value.userMessage!.created_at;
    const started = "2026-07-16T00:00:04Z";
    const replied = "2026-07-16T00:00:13Z";
    const final = value.responseItems![0]!;
    const hovers = new Map<string, () => readonly { label: string; value: string }[]>();
    const show = (current: typeof value) => <ChatHoverContext.Provider value={bind}>
      <ChatTurn {...chatTurnProps(current)} />
    </ChatHoverContext.Provider>;
    const bind: NonNullable<ContextType<typeof ChatHoverContext>> = (node, rows) => {
      hovers.set(node.className, rows);
      return () => { hovers.delete(node.className); };
    };
    let renderer!: ReturnType<typeof create>;
    await act(async () => { renderer = create(show({ ...value, responseItems: [] }), {
      createNodeMock: ({ props }) => props.className === "chat-user-bubble" || props.className === "chat-markdown chat-response-bubble"
        ? { className: props.className } : null,
    }); });
    try {
      expect(hovers.get("chat-user-bubble")?.()).toEqual([{ label: "发送时间", value: formatDateTime(sent) }]);
      expect(hovers.has("chat-markdown chat-response-bubble")).toBe(false);
      await act(async () => renderer.update(show({
        ...value, status: "done", turnStatus: "completed", turnStartedAt: started,
        responseItems: [{ ...final, source: { ...final.source, created_at: replied } }],
      })));
      const rows = hovers.get("chat-user-bubble")?.();
      expect(rows?.slice(0, 2)).toEqual([
        { label: "发送时间", value: formatDateTime(sent) },
        { label: "本轮开始执行", value: formatDateTime(started) },
      ]);
      expect(rows?.[2]).toMatchObject({ label: "开始前等待", value: expect.stringContaining("4") });
      expect(hovers.get("chat-markdown chat-response-bubble")?.()).toEqual([{ label: "回复时间", value: formatDateTime(replied) }]);
    } finally { act(() => renderer.unmount()); }
  });

  test("回退来源元数据不会在回读历史时重播操作回执", () => {
    const value = conversation("done");
    value.userMessage = { ...value.userMessage!, metadata: { replay_action: "edit_and_continue", replaced_message_id: "old" } };
    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);
    expect(html).not.toContain("已回退上下文，从编辑后的消息继续");
  });

  test("最终媒体按单Item补读并在原定位节点展示，不藏入过程或降为Markdown", async () => {
    const value = conversation("done");
    value.responseItems = [{id: "image", kind: "content", projection: "summary", status: "completed",
      final: true, carrier_type: "image_url", content: null,
      source: {item_id: "image", message_sequence: 2, item_sequence: 2}}];
    const calls: Parameters<NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]>>[] = [];
    const props = () => ({...chatTurnProps(value), onLoadTurnDetails: async (...args: typeof calls[number]) => {calls.push(args);}});
    const visibility = mockVisibility();
    const body = {} as Element;
    const className = "chat-response-bubble chat-output-content";
    const renderer = create(<ChatTurn {...props()} />, {
      createNodeMock: ({props}) => props.className === className ? body : null,
    });
    try {
      const section = renderer.root.findByProps({className});
      const node = section.props["data-transcript-node"];
      expect(JSON.parse(node)).toEqual({source_ref: {kind: "item", id: "image"}, slot: "body"});
      expect(section.findAllByType("button")).toHaveLength(0);
      await act(async () => visibility.show(body, 0));
      expect(calls).toHaveLength(0);
      await act(async () => visibility.show(body));
      expect(calls).toHaveLength(1);
      expect(calls[0]![3]).toContain("final_response");
      expect(calls[0]![5]).toMatchObject({sourceViewId: "view_fixture", sourceViewRevision: 1, itemIds: ["image"]});
      value.responseItems = [{...value.responseItems[0]!, projection: "detail",
        content: {type: "image_url", image_url: {url: "https://example.test/image.png"}}}];
      await act(async () => renderer.update(<ChatTurn {...props()} />));
      expect(renderer.root.findByType("img").props.src).toBe("https://example.test/image.png");
      expect(renderer.root.findByProps({className}).props["data-transcript-node"]).toBe(node);
      expect(renderer.root.findAllByProps({className: "chat-thinking-body"})).toHaveLength(0);
    } finally {
      renderer.unmount();
      visibility.restore();
    }
  });

  test("只有最终文本且过程页标记截断时，进入视区只补一次末页", async () => {
    const value = {...conversation("done"), activityStats: {duration_ms: 100, item_count: 0},
      activityOutline: undefined, historyTruncated: true};
    const calls: Parameters<NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]>>[] = [];
    const visibility = mockVisibility();
    const body = {} as Element;
    const renderer = create(<ChatTurn {...chatTurnProps(value)} onLoadTurnDetails={async (...args) => {calls.push(args);}} />, {
      createNodeMock: ({props}) => props.className === "chat-final-responses" ? body : null,
    });
    try {
      await act(async () => {});
      expect(calls).toHaveLength(0);
      await act(async () => visibility.show(body));
      expect(calls).toHaveLength(1);
      expect(calls[0]![3]).toEqual(["activity_outline", "assistant_text"]);
      await act(async () => visibility.show(body));
      expect(calls).toHaveLength(1);
      expect(JSON.stringify(renderer.toJSON())).toContain("原始回答");
    } finally {
      renderer.unmount();
      visibility.restore();
    }
  });

  test("只有权威 final 独立展示，长中间消息不会被猜作最终回答", () => {
    const value = conversation("done");
    value.responseItems = [
      {id:"middle", kind:"text", projection:"detail", status:"completed",
        source:{item_id:"item_middle", item_sequence:2, message_sequence:2, }, text:"长中间消息".repeat(5000)},
      {...value.responseItems![0], text:"权威最终回答"},
    ];
    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);
    expect(html).toContain("权威最终回答");
    expect(html).not.toContain("长中间消息");
  });

  test("回复正文使用圆角气泡，摘要独立展示且没有头像占位", () => {
    const value = conversation("done");
    value.turnId = "turn-compact";
    value.activityStats = { duration_ms: 27000, item_count: 1 };
    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).toContain('class="chat-assistant-row chat-assistant-content"');
    expect(html).toContain('class="chat-markdown chat-response-bubble"');
    expect(html).toContain("原始回答");
    expect(html).toContain('class="chat-thinking chat-turn-activity');
    expect(html).not.toContain("chat-assistant-avatar");
    expect(html).not.toContain("codicon-copilot");
  });

  test("消息流关闭后未经 final 确认的正文仍留在过程内", () => {
    const value = conversation("done");
  value.displayMode = "live";
  value.source = "pending";
  value.responseItems = [];
  value.messageStream = {
    connectionStatus: "terminal",
    streamStatus: "completed",
    terminalOutcome: "completed_empty",
    lastEventSeq: 3,
    failure: null,
    resumable: false,
  };
  value.assistantMessages = [];
  value.responseItems = [{
    id: "part_bounded_end",
    kind: "text",
    projection: "streaming",
    status: "completed",
    source: { message_sequence: 0 },
    text: "Turn detail 最终正文",
    final: false,
  }];

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("Turn detail 最终正文");
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("尚未开始");
  });

  test("重试仅展示已确认的当前尝试，不以失败码推断整轮，也不把重试当作切换模型", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.turnStatus = "running";
    value.messageStream = {
      connectionStatus: "connected", streamStatus: "open", agentLoopStatus: "retrying",
      lastEventSeq: 3, failure: { code: "job_timeout", message: "旧请求" }, resumable: true,
    };
    const render = () => renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);
    expect(render()).toContain("正在重试模型请求");
    expect(render()).not.toMatch(/已切换|turn-timed-out|旧请求/);
    value.messageStream.connectionStatus = "disconnected";
    expect(render()).not.toContain("正在重试模型请求");
    value.turnStatus = "failed";
    value.messageStream.streamStatus = "failed";
    expect(render()).toContain("turn-timed-out");
    expect(render()).not.toContain("正在重试模型请求");
  });

  test("有最终回答的消息流等权威正文到达再显示成功", () => {
    const value = conversation("done");
    value.displayMode = "live";
    value.source = "pending";
    value.turnStatus = "completed";
    value.activityStats = { duration_ms: 2600, item_count: 1 };
    value.messageStream = {
      connectionStatus: "terminal", streamStatus: "completed", terminalOutcome: "completed",
      lastEventSeq: 3, failure: null, resumable: false,
    };
    const final = value.responseItems![0]!;
    const streaming = { ...final, kind: "text" as const, projection: "streaming" as const, final: false };
    const waiting = renderToStaticMarkup(<ChatTurn {...chatTurnProps({ ...value, responseItems: [streaming] })} />);
    expect(waiting).not.toContain("codicon-check");
    expect(waiting).toContain('aria-expanded="true"');
    const settled = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);
    expect(settled).toContain("codicon-check");
    expect(settled).toContain('class="chat-markdown chat-response-bubble"');
  });

  test("消息流已完成时不显示残留的 snapshot 缺口提示", () => {
    const value = conversation("done");
    value.displayMode = "live";
    value.source = "pending";
    value.messageStream = {
      connectionStatus: "gap",
      streamStatus: "completed",
      lastEventSeq: 1290,
      failure: null,
      resumable: false,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("实时消息流出现缺口");
  });

  test("流式正文使用实时内容，摘要从首段回复到完成始终位于正文前", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
  value.responseItems = [{
    ...value.responseItems![0],
    text: "旧历史正文",
  }];
  value.messageStream = {
    connectionStatus: "connected",
    streamStatus: "open",
    lastEventSeq: 3,
    failure: null,
    resumable: true,
  };
  value.responseItems = [{
    id: "live_text",
    kind: "text",
    projection: "streaming",
    status: "running",
    source: { message_sequence: 0 },
    text: "实时正文",
    final: false,
  }];
  value.assistantMessages = [];

    for (const status of ["running", "done"] as const) {
      value.status = status;
      const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);
      expect(html).toContain("实时正文");
      expect(html).not.toContain("旧历史正文");
      const summaryPosition = html.indexOf('class="chat-thinking chat-turn-activity');
      expect(summaryPosition).toBeGreaterThanOrEqual(0);
      expect(summaryPosition).toBeLessThan(html.indexOf("实时正文"));
      if (status === "running") {
        expect(html).toContain('aria-expanded="true"');
        expect(html).not.toContain("耗时 —");
      }
    }
  });

  test("过程默认展开时活动仅在二层展示，不挂载第三层 reasoning 正文", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "connected",
      streamStatus: "open",
      lastEventSeq: 4,
      failure: null,
      activeState: {
        kind: "model_output",
        phase: "reasoning",
        entity_id: "reasoning_block_1",
        carrier_type: "reasoning_items",
        block_id: "reasoning_block_1",
        status: "running",
      },
      resumable: true,
    };
    const rawReasoning = "I am checking the repository before answering.";
    value.responseItems = [{
      id: "reasoning-live",
      kind: "reasoning",
      projection: "streaming",
      status: "running",
      started_at: "2026-11-26T00:00:00Z",
      source: { message_sequence: 1, content_block_index: 0 },
      text: rawReasoning,
      carrier_type: "reasoning_items",
      final: false,
    }];

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain('data-status-kind="work-summary"');
    expect(html).toContain("正在思考");
    expect(html.indexOf("chat-live-activity-description")).toBeGreaterThan(html.indexOf("chat-activity-group"));
    expect(html).not.toContain(rawReasoning);
    expect(html).toContain("chat-activity-group");
  });

  test("用户中断显示为中性状态且不重复渲染取消事件", () => {
    const value = conversation("error", "session_interrupted");
  value.displayMode = "live";
  value.source = "pending";
  value.responseItems = [];
  value.messageStream = {
    connectionStatus: "terminal",
    streamStatus: "interrupted",
    lastEventSeq: 4,
    failure: null,
    resumable: false,
  };
  value.assistantMessages = [];
    value.events.push({
      ...value.events[0],
      event_id: "evt_cancelled",
      type: "job_cancelled",
    });

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).toContain("已由用户中断");
    expect(html).not.toContain("运行失败");
    expect(html.match(/>已由用户中断</g)?.length).toBe(1);
    expect(html).toContain('data-status-kind="user-interrupted"');
    expect(html).not.toContain("chat-inline-cancelled");
  });

  test("压缩 Activity 的终态只在展开该轮过程后显示", async () => {
    const value = conversation("done");
    value.displayMode = "live";
    value.source = "pending";
    value.turnStatus = undefined;
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "terminal",
      streamStatus: "completed",
      lastEventSeq: 12,
      failure: null,
      activeState: {
        // 后端终态 active_state 的 kind 恒为 "terminal"，旧 fixture 的
        // "stream" 是已下线字面量的过期残留，不参与任何判断。
        kind: "terminal",
        phase: "completed",
        entity_id: "stream",
        status: "completed",
      },
      activities: [
        {
          activity_id: "compaction_1",
          kind: "context.compaction",
          scope_ref: "turn",
          status: "completed",
          summary: "第一次压缩完成",
          cancellable: false,
          resumable: false,
          side_effect_policy: "none",
          resource_refs: [],
          detail_available: true,
        },
        {
          activity_id: "compaction_2",
          kind: "context.compaction",
          scope_ref: "turn",
          status: "failed",
          cancellable: false,
          resumable: false,
          side_effect_policy: "none",
          resource_refs: [],
          detail_available: false,
        },
      ],
      resumable: false,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("第一次压缩完成");
    expect(html).not.toContain("上下文压缩失败");
    const renderer = create(<ChatTurn {...chatTurnProps(value)} />);
    const heading = renderer.root.find(node => node.type === "button" && node.props.className === "chat-thinking-toggle");
    await act(async () => heading.props.onClick());
    const details = renderer.root.findByProps({ className: "chat-thinking-body" });
    const activities = details.findAllByType("li");
    expect(activities.map(item => item.props["data-activity-id"])).toEqual(["compaction_1", "compaction_2"]);
    act(() => renderer.unmount());
  });

  test("进行中的 Activity 不再占用消息正文", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "connected",
      streamStatus: "open",
      lastEventSeq: 8,
      failure: null,
      activeState: {
        kind: "activity",
        phase: "running",
        entity_id: "compaction_running",
        activity_id: "compaction_running",
        activity_kind: "context.compaction",
        status: "running",
      },
      activities: [
        {
          activity_id: "compaction_running",
          kind: "context.compaction",
          scope_ref: "turn",
          status: "running",
          cancellable: false,
          resumable: false,
          side_effect_policy: "none",
          resource_refs: [],
          detail_available: false,
        },
      ],
      resumable: true,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("正在压缩上下文");
    expect(html).not.toContain('class="chat-activity-result is-running"');
    expect(html).not.toContain('data-activity-id="compaction_running"');
  });

  test("通用终态明细不平铺，仍可展开查看原结果", async () => {
    const value = conversation("done");
    value.displayMode = "live";
    value.source = "pending";
    value.turnStatus = undefined;
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "terminal",
      streamStatus: "completed",
      lastEventSeq: 18,
      failure: null,
      activities: [
        {
          activity_id: "approval_done",
          kind: "approval.wait",
          scope_ref: "turn",
          status: "completed",
          cancellable: false,
          resumable: false,
          side_effect_policy: "none",
          resource_refs: [],
          detail_available: false,
        },
        {
          activity_id: "unknown_provider",
          kind: "provider.private",
          scope_ref: "turn",
          status: "unknown",
          cancellable: false,
          resumable: false,
          side_effect_policy: "unknown",
          resource_refs: [],
          detail_available: false,
        },
      ],
      resumable: false,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("审批已完成");
    expect(html).not.toContain("结果未知 provider.private");
    const renderer = create(<ChatTurn {...chatTurnProps(value)} />);
    await act(async () => renderer.root.find(node => node.type === "button" && node.props.className === "chat-thinking-toggle").props.onClick());
    const details = renderer.root.findByProps({ className: "chat-thinking-body" });
    expect(details.findAllByType("li").map(item => item.props["data-activity-id"])).toEqual(["approval_done", "unknown_provider"]);
    act(() => renderer.unmount());
  });

  test("正在中断提示移入状态栏，正文不提前显示已中断", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "connected",
      streamStatus: "interrupting",
      lastEventSeq: 19,
      failure: null,
      resumable: true,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain('data-status-kind="interrupting"');
    expect(html).not.toContain("正在中断本轮任务");
    expect(html).not.toContain("正在等待模型、工具和 Activity 完成停止确认");
    expect(html).not.toContain("已由用户中断");
  });

  test("消息流失败时区分执行丢失，并在缺少失败详情时仍显示错误", () => {
    const lost = conversation("error");
    lost.displayMode = "live";
    lost.source = "pending";
    lost.responseItems = [];
    lost.assistantMessages = [];
    lost.messageStream = {
      connectionStatus: "terminal",
      streamStatus: "failed",
      lastEventSeq: 20,
      failure: {
        code: "execution_lost",
        message: "工作区后端已退出",
        afterInterruptRequested: true,
        resumable: false,
      },
      resumable: false,
    };
    const lostHtml = renderToStaticMarkup(<ChatTurn {...chatTurnProps(lost)} />);
    expect(lostHtml).toContain("执行丢失");
    expect(lostHtml).toContain("工作区后端已退出");
    expect(lostHtml).not.toContain("重试本轮");
    expect(lostHtml).not.toContain("原 AgentLoop 已安全终止");

    const historical = conversation("error", "session_interrupted");
    historical.turnStatus = "cancelled";
    historical.events[0].payload = { phase: "process_exit" };
    const historyHtml = renderToStaticMarkup(<OpenHistoricalNoticeContext.Provider value={() => {}}>
      <ChatTurn {...chatTurnProps(historical)} />
    </OpenHistoricalNoticeContext.Provider>);
    expect(historyHtml).toContain("任务已取消");
    expect(historyHtml).toContain("原始回答");
    expect(historyHtml).not.toContain("已保留本轮已经生成的内容");
    expect(historyHtml).not.toContain("重试本轮");

    const missing = conversation("error");
    missing.displayMode = "live";
    missing.source = "pending";
    missing.responseItems = [];
    missing.assistantMessages = [];
    missing.messageStream = {
      connectionStatus: "terminal",
      streamStatus: "failed",
      lastEventSeq: 21,
      failure: null,
      resumable: false,
    };
    const missingHtml = renderToStaticMarkup(<ChatTurn {...chatTurnProps(missing)} />);
    expect(missingHtml).toContain("消息流失败，但后端没有提供失败详情");
  });

  test("历史失败 Turn 在中间消息折叠时也显示终态", () => {
    const value = conversation("error", "job_failed");
    value.turnId = "job_failed_history";
    value.turnStatus = "failed";
    value.assistantMessages = [];
    value.responseItems = [];
    value.activityStats = { duration_ms: 30, item_count: 2 };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).toContain("本轮执行失败");
    expect(html).toContain("该记录未保存失败详情");
    expect(html).toContain('data-status-kind="turn-failed"');
  });

  test("连接缺口和协议诊断不重复到正文", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "gap",
      streamStatus: "open",
      lastEventSeq: 7,
      failure: null,
      protocolError: "消息流 event_seq 不连续: expected=8 actual=10",
      resumable: true,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("实时消息流出现缺口，正在读取权威快照补齐");
    expect(html).not.toContain("诊断：消息流 event_seq 不连续: expected=8 actual=10");
  });

  test("消息流断开提示移入状态栏", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "disconnected",
      streamStatus: "open",
      lastEventSeq: 8,
      failure: null,
      protocolError: "SSE 心跳超时",
      resumable: true,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("实时消息流已断开，正在重连");
    expect(html).not.toContain("诊断：SSE 心跳超时");
  });

  test("消息流耗尽重连上限不作为正文的执行终态", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "retry_exhausted",
      streamStatus: "open",
      lastEventSeq: 8,
      failure: null,
      protocolError: "无法连接 Turn 消息流: 404 Not Found",
      resumable: true,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain("已停止自动重连");
    expect(html).not.toContain("实时消息流已断开，正在重连");
    expect(html).not.toContain("诊断：无法连接 Turn 消息流: 404 Not Found");
  });

  test("缺少 Activity 实体的实时状态不占用正文", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.responseItems = [];
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "connected",
      streamStatus: "open",
      lastEventSeq: 8,
      failure: null,
      activeState: {
        kind: "activity",
        phase: "running",
        entity_id: "missing_activity",
        activity_id: "missing_activity",
        activity_kind: "provider.private",
        status: "running",
      },
      activities: [],
      resumable: true,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).not.toContain('data-status-kind="activity"');
    expect(html).not.toContain("正在处理 Activity");
    expect(html).not.toContain("provider.private 的详细状态暂不可用");
  });

  test("历史 snapshot 已提供中断事实时不重复显示历史取消行", () => {
    const value = conversation("error");
    value.messageStream = {
      connectionStatus: "terminal",
      streamStatus: "interrupted",
      lastEventSeq: 9,
      failure: null,
      resumable: false,
    };
    value.turnStatus = "cancelled";
    value.responseItems![0] = {
      ...value.responseItems![0],
      kind: "text",
      text: "已提交的半截回答",
      partial: true,
      completion_reason: "user_interrupt",
      final: false,
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html.match(/>已由用户中断</g)?.length).toBe(1);
    expect(html).toContain('data-status-kind="user-interrupted"');
    expect(html).not.toContain("chat-inline-cancelled");
    expect(html).not.toContain("生成已中断");
  });

  test("仅关联 Job 完成时过程保持打开，工具不暴露未经展开的结果", () => {
    const value = conversation("running");
    value.displayMode = "live";
    value.source = "pending";
    value.status = "done";
    value.turnStatus = "completed";
    value.assistantMessages = [];
    value.messageStream = {
      connectionStatus: "connected",
      streamStatus: "open",
      lastEventSeq: 22,
      failure: null,
      resumable: true,
    };
    value.responseItems = [{
      id: "unknown-tool-execution",
      kind: "tool_call",
      projection: "streaming",
      status: "completed",
      source: { message_sequence: 0 },
      tool_call_id: "call-unknown",
      tool_name: "shell",
      arguments: '{"command":"touch side-effect"}',
      outcome_unknown: true,
      final: true,
    }];

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);
    expect(html).not.toContain("耗时 —");
    expect(html).not.toContain("shell 结果未知");
    expect(html).toContain("chat-thinking-body");
    expect(html).toContain('aria-expanded="true"');
  });

  test("完成态 reasoning 折叠行只显示耗时和 Item 计数", () => {
    const value = conversation("done");
    value.displayMode = "live";
    value.source = "pending";
    value.activityStats = { duration_ms: 7100, item_count: 4 };
    value.assistantMessages = [{
      ...value.assistantMessages![0],
      content: "OK",
    }];
    value.responseItems = [
      {
        id: "reasoning-complete",
        kind: "reasoning",
        projection: "streaming",
        status: "completed",
        source: { message_sequence: 1 },
        text: "Confirming test tool success with results",
        final: false,
      },
      {
        id: "final-complete",
        kind: "final_text",
        projection: "streaming",
        status: "completed",
        source: { message_sequence: 2 },
        text: "OK",
        final: true,
      },
    ];

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).toContain("耗时 7.1s");
    expect(html).toContain("Item 4 项");
    expect(html).not.toContain("Confirming test tool success with results");
    expect(html).not.toContain("chat-thinking-body");
    expect(html).toContain("OK");
  });
});

function ChatTurn(props: React.ComponentProps<typeof OriginalChatTurn>) { return <TranscriptTestView><OriginalChatTurn {...props} /></TranscriptTestView>; }
