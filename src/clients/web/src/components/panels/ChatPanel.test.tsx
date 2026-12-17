import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import ChatPanel, { transcriptConversationsForDisplay } from "./ChatPanel";
import type { ConversationView } from "../../types/frontend";

function emptyPanelProps() {
  return {
    apiPort: 8014,
    workspaceId: "workspace-long",
    sessionId: "session-long",
    threadId: "thread-main",
    conversations: [],
    expandDetails: false,
    hasActiveSession: true,
    hasNewerMessages: false,
    hasOlderMessages: false,
    loadingNewerMessages: false,
    loadingOlderMessages: false,
    historyLoading: false,
    projectionState: "ready" as const,
    historyError: "Turn 投影索引损坏：manifest ordinal 不连续",
    onLoadAroundTurn: async () => {},
    onLoadNewerMessages: async () => {},
    onLoadLatestMessages: async () => {},
    onLoadOlderMessages: async () => {},
    onLoadTurnDetails: async () => {},
    onLoadAgentStateMessageRawContent: async () => "",
    onReplayTurn: async () => {},
  };
}

describe("ChatPanel 历史错误", () => {
  test("读取失败时聊天区不重复显示错误，也不伪装成暂无历史", () => {
    let renderer: ReactTestRenderer;
    act(() => {
      renderer = create(
        <ChatPanel {...emptyPanelProps()} />,
      );
    });

    const alerts = renderer!.root.findAllByProps({ role: "alert" });
    expect(alerts).toHaveLength(0);
    expect(renderer!.root.findAll(
      (node) => node.children.includes("该会话暂无历史消息"),
    )).toHaveLength(0);

    act(() => renderer!.unmount());
  });

  test("partial 空时间线明确显示迁移状态", () => {
    let renderer: ReactTestRenderer;
    act(() => {
      renderer = create(
        <ChatPanel
          {...emptyPanelProps()}
          historyError={null}
          projectionState="partial"
        />,
      );
    });

    expect(renderer!.root.findAll(
      (node) => node.children.includes("旧 Turn 正在迁移"),
    )).toHaveLength(1);
    expect(renderer!.root.findAll(
      (node) => node.children.includes("该会话暂无历史消息"),
    )).toHaveLength(0);
    act(() => renderer!.unmount());
  });

});

describe("ChatPanel transcript 投影", () => {
  test("首发回显可进入 transcript，普通排队和拒绝输入留在 Composer", () => {
    const queued = {
      pending: true,
      activeJobOverlay: false,
    } as ConversationView;
    const active = {
      pending: true,
      activeJobOverlay: true,
    } as ConversationView;
    const history = {
      pending: false,
      activeJobOverlay: false,
    } as ConversationView;

    const echo: ConversationView = { ...queued, pendingSubmissionId: "opening", localTranscriptEcho: true };
    const rejected: ConversationView = { ...queued, pendingSubmissionId: "rejected", status: "error", pending: false };

    expect(transcriptConversationsForDisplay([queued, active, history, echo, rejected])).toEqual([
      active,
      history,
      echo,
    ]);
  });

  test("空历史保留显式 owner，切换线程不显示轮次跳转表单", () => {
    let renderer: ReactTestRenderer;
    act(() => { renderer = create(<ChatPanel {...emptyPanelProps()} historyError={null} />); });
    expect(renderer!.root.findAllByType("form")).toHaveLength(0);
    expect(renderer!.root.findAllByType("datalist")).toHaveLength(0);
    act(() => renderer!.update(<ChatPanel {...emptyPanelProps()} historyError={null} threadId="thread-next" />));
    expect(renderer!.root.findAllByType("form")).toHaveLength(0);
    const shell = renderer!.root.findByProps({ className: "chat-stream-virtual-shell" });
    expect(shell.props["data-owner-session-id"]).toBe("session-long");
    expect(shell.props["data-owner-thread-id"]).toBe("thread-next");
    act(() => renderer!.unmount());
  });
});
