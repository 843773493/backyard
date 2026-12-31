import { TranscriptTestView } from "../../../tests/fixtures/transcriptView";
import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import OriginalChatTurn, { areChatTurnPropsEqual, type ChatTurnProps } from "./ChatTurn";
import { chatTurnProps, conversation } from "./chatTurnTestFixtures";
import { ChatItemMenuContext, type ChatItemMenuRequest } from "../itemContextMenu";

describe("ChatTurn memo 比较", () => {
  test("同一历史页补齐组统计时刷新摘要", () => {
    const previous = conversation("done");
    const counts = { reasoning_count: 2, tool_count: 16, subcall_count: 1 };
    const stats = { duration_ms: 150, item_count: 34, counts };
    const props = chatTurnProps({ ...previous, activityStats: stats });
    expect(areChatTurnPropsEqual(props, { ...props, conversation: {
      ...props.conversation, activityStats: { ...stats, groups: { first: counts } },
    } })).toBe(false);
  });

  test.each(["终态帧", "同序号失败详情"])("Job 已失败后立即显示后到的消息流%s", (phase) => {
    const previous = conversation("error", "job_failed");
    previous.displayMode = "live";
    previous.turnRevision = 2;
    previous.responseItems = [];
    previous.assistantMessages = [];
    previous.messageStream = {
      connectionStatus: phase === "终态帧" ? "connected" : "terminal",
      streamStatus: phase === "终态帧" ? "open" : "failed",
      lastEventSeq: 2,
      failure: null,
      resumable: false,
    };
    const message = "自定义扩展工具 factory 必须返回 BaseTool";
    const next = { ...previous, messageStream: {
      ...previous.messageStream,
      connectionStatus: "terminal" as const,
      streamStatus: "failed" as const,
      failure: { code: "execution_error", message, details: {}, afterInterruptRequested: false, resumable: false },
    } };
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<ChatTurn {...chatTurnProps(previous)} />); });
    try {
      expect(JSON.stringify(renderer.toJSON())).not.toContain(message);
      act(() => { renderer.update(<ChatTurn {...chatTurnProps(next)} />); });
      expect(JSON.stringify(renderer.toJSON())).toContain(message);
    } finally { act(() => renderer.unmount()); }
  });

  test("同revision的执行证据或结果更新不会被正文复用挡住", () => {
    const previous = conversation("done");
    previous.turnRevision = 2;
    previous.responseItems = [{id: "call", kind: "tool_call", projection: "summary", status: "completed",
      tool_call_id: "call", source: {message_sequence: 1}}];
    const execution = {session_id: "s", thread_id: "t", turn_stream_id: "stream", tool_invocation_id: "inv",
      tool_attempt_id: "attempt", tool_execution_id: "attempt", started_seq: 1,
      started_at: undefined, execution_completed_at: undefined, status: "running"};
    for (const update of [{tool_execution: execution}, {tool_outcome: "failure" as const}]) {
      const next = {...previous, responseItems: [{...previous.responseItems[0]!, ...update}]};
      expect(areChatTurnPropsEqual(chatTurnProps(previous), chatTurnProps(next))).toBe(false);
    }
  });

  test("同 revision 新增来源标记不会被复用挡住，标记位于真实用户消息前", () => {
    const previous = conversation("done");
    previous.turnId = "turn-context";
    previous.threadId = "thread-context";
    previous.turnRevision = 1;
    const next = { ...previous, responseItems: [...previous.responseItems!, {
      id: "context-first", kind: "context_notice" as const, projection: "summary" as const,
      source: { message_sequence: 0 }, context_model_call_id: "call-context",
      context_content_ref: { kind: "sealed_contribution", session_id: "session", thread_id: "thread",
        assembly_id: "assembly", contribution_id: "prompt" },
      context_anchor: "before_user_message", context_before_item_id: "root-context", context_anchor_ordinal: 0,
    }] };
    expect(areChatTurnPropsEqual(chatTurnProps(previous), chatTurnProps(next))).toBe(false);
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<ChatTurn {...chatTurnProps(next)} />); });
    try {
      const nodes = renderer.root.findAll(node => typeof node.type === "string"
        && (node.props["data-context-marker"] || node.props.className === "chat-user-row"));
      expect(nodes.map(node => node.props["data-context-marker"] ?? "user")).toEqual(["context-first", "user"]);
      expect(renderer.root.findAllByProps({ "data-context-marker": "context-first" })).toHaveLength(1);
    } finally { act(() => renderer.unmount()); }
  });

  test("首请求的后置来源在用户之后，先于流内容且不会随终态折叠消失", () => {
    const live = conversation("running");
    live.displayMode = "live";
    live.rootLogicalItemOrdinal = 4;
    live.responseItems = [{
      id: "after-user", kind: "context_notice", projection: "summary",
      source: { message_sequence: 0, turn_id: live.turnId }, context_model_call_id: "after",
      context_call_order: 2, context_anchor: "before_model_call", context_anchor_ordinal: 5,
      context_content_ref: { kind: "sealed_contribution", session_id: "session", thread_id: "thread",
        assembly_id: "assembly", contribution_id: "source" },
    }];
    const settled = conversation("done");
    settled.rootLogicalItemOrdinal = live.rootLogicalItemOrdinal;
    const [final] = settled.responseItems!;
    settled.responseItems = [...live.responseItems, { ...final,
      source: { ...final.source, model_call_id: "after", logical_item_ordinal: 6 } }];
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<ChatTurn {...chatTurnProps(live)} />); });
    try {
      const assertOrder = () => {
        const nodes = renderer.root.findAll(node => typeof node.type === "string"
          && (node.props["data-context-marker"] || node.props.className === "chat-user-row"));
        expect(nodes.map(node => node.props["data-context-marker"] ?? "user")).toEqual(["user", "after-user"]);
      };
      assertOrder();
      act(() => { renderer.update(<ChatTurn {...chatTurnProps(settled)} />); });
      assertOrder();
    } finally { act(() => renderer.unmount()); }
  });

  test("历史回答点击携带展示 owner 与快照，同 Turn revision 更新绑定后不复用旧回调", () => {
    const value = conversation("done");
    value.turnId = "turn-visible-final";
    value.turnRevision = 1;
    value.threadId = "thread-display";
    value.sourceViewId = "view-display";
    value.sourceViewRevision = 8;
    value.userMessage = null;
    value.responseItems![0].source = {
      message_sequence: 2,
      item_id: "item-visible-final",
      logical_item_ordinal: 12,
    };
    const clicks: Parameters<NonNullable<ChatTurnProps["onForkConversation"]>>[0][] = [];
    const onForkConversation: NonNullable<ChatTurnProps["onForkConversation"]> = (selection) => {
      clicks.push(selection);
    };
    let renderer: ReactTestRenderer;
    let menu: ChatItemMenuRequest | undefined;
    const render = (current: typeof value) => <ChatItemMenuContext.Provider value={request => { menu = request; }}>
      <ChatTurn {...chatTurnProps(current)} onForkConversation={onForkConversation} />
    </ChatItemMenuContext.Provider>;
    const forkFromResponse = () => {
      const source = { isConnected: true, closest: () => null, getRootNode: () => ({}), ownerDocument: { getSelection: () => null } };
      renderer!.root.findByProps({ "aria-label": "模型回复" }).props.onKeyDown({
        key: "ContextMenu", target: source, currentTarget: source, preventDefault() {}, stopPropagation() {},
      });
      menu!.actions.find(action => action.id === "forkItem")!.run();
    };
    act(() => {
      renderer = create(render(value));
    });
    expect(renderer!.root.findAllByProps({ className: "chat-user-row" })).toHaveLength(0);
    expect(renderer!.root.findAllByProps({ "data-fork-item-id": "item-visible-final" })).toHaveLength(0);
    act(() => {
      forkFromResponse();
    });
    const next = { ...value, sourceViewId: "view-next", sourceViewRevision: 9 };
    act(() => {
      renderer!.update(render(next));
    });
    act(() => {
      forkFromResponse();
    });
    expect(clicks).toEqual([
      { workspaceId: "gw_test", sessionId: "ses_web_replay", threadId: "thread-display",
        sourceViewId: "view-display", sourceViewRevision: 8, itemId: "item-visible-final" },
      { workspaceId: "gw_test", sessionId: "ses_web_replay", threadId: "thread-display",
        sourceViewId: "view-next", sourceViewRevision: 9, itemId: "item-visible-final" },
    ]);
    act(() => renderer!.unmount());
  });

  test("其他 Turn revision 更新时已完成 Turn 不重新渲染", () => {
    let renderCount = 0;
    const MemoProbe = React.memo(
      ({ value }: { value: ChatTurnProps }) => {
        renderCount += 1;
        return <span>{value.conversation.conversationId}</span>;
      },
      (previous, next) => areChatTurnPropsEqual(previous.value, next.value),
    );
    const first = conversation("done");
    first.turnId = "job_1";
    first.turnRevision = 4;
    first.turnItemsView = "full";
    first.messageStream = {
      connectionStatus: "terminal", streamStatus: "completed", lastEventSeq: 3,
      failure: null, resumable: false,
    };
    let renderer: ReactTestRenderer;

    act(() => {
      renderer = create(<MemoProbe value={chatTurnProps(first)} />);
    });
    const reconstructed = conversation("done");
    reconstructed.turnId = "job_1";
    reconstructed.turnRevision = 4;
    reconstructed.turnItemsView = "full";
    reconstructed.activityOutline = first.activityOutline;
    reconstructed.messageStream = { ...first.messageStream };
    act(() => {
      renderer!.update(<MemoProbe value={chatTurnProps(reconstructed)} />);
    });
    expect(renderCount).toBe(1);

    const revised = { ...reconstructed, turnRevision: 5 };
    act(() => {
      renderer!.update(<MemoProbe value={chatTurnProps(revised)} />);
    });
    expect(renderCount).toBe(2);
    renderer!.unmount();
  });

  test("活动 Turn 同 revision 的 streaming 更新不会被 memo 阻挡", () => {
    const previous = conversation("running", "job_started");
    previous.turnId = "job_1";
    previous.turnRevision = 2;
    previous.turnItemsView = "full";
    const next = {
      ...previous,
      events: [
        ...previous.events,
        { ...previous.events[0], event_id: "evt_2" },
      ],
    };

    expect(areChatTurnPropsEqual(
      chatTurnProps(previous),
      chatTurnProps(next),
    )).toBe(false);
  });

  test("同 revision 的工具详情 response parts 更新不会被 memo 阻挡", () => {
    const previous = conversation("done");
    previous.turnId = "job_1";
    previous.turnRevision = 2;
    previous.turnItemsView = "full";
    const next = {
      ...previous,
      responseItems: [
        ...previous.responseItems!,
        {
          id: "tool-call:call-1",
          kind: "tool_call" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 1, call_index: 0 },
          tool_call_id: "call-1",
          tool_name: "inspect_fixture",
          arguments: '{"path":"fixture.json"}',
        },
      ],
    };

    expect(areChatTurnPropsEqual(
      chatTurnProps(previous),
      chatTurnProps(next),
    )).toBe(false);
  });
});

function ChatTurn(props: React.ComponentProps<typeof OriginalChatTurn>) { return <TranscriptTestView><OriginalChatTurn {...props} /></TranscriptTestView>; }
