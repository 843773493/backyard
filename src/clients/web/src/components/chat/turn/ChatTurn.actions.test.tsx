import { TranscriptTestView } from "../../../tests/fixtures/transcriptView";
import { conversationFromTurn } from "../../../state/conversations/turnProjection";
import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import OriginalChatTurn from "./ChatTurn";
import {
  chatTurnProps,
  conversation,
  loadAgentStateMessageRawContent,
  mediaProps,
} from "./chatTurnTestFixtures";

describe("ChatTurn 用户动作", () => {
  for (const displayMode of ["history", "live"] as const) {
    test(`${displayMode} 的真实用量进入摘要行，未知用量不创建占位`, () => {
      const value = conversation("done");
      value.turnId = "turn-usage";
      const tokenUsage = { total_tokens: 0, input_tokens: 0, output_tokens: 0,
        cache_read_input_tokens: 0, model_calls: 1, reported_model_calls: 1 };
      const view = displayMode === "history" ? conversationFromTurn({
        turn_id: value.turnId, job_id: "job-usage", session_id: value.sessionId,
        ordinal: 1, root_logical_item_ordinal: 1, revision: 1, status: "completed",
        created_at: "2026-12-05T10:00:00Z", updated_at: "2026-12-05T10:00:01Z",
        source_view_id: "view-usage", source_view_revision: 1, items_view: "summary",
        last_model_request: { usage: tokenUsage },
      }, value.threadId!) : { ...value, displayMode, messageStream: {
        connectionStatus: "connected" as const, streamStatus: "completed" as const, failure: null, lastEventSeq: 3,
        resumable: false,
        currentModelCallId: "call-1", modelCalls: { "call-1": { model_call_id: "call-1", usage: tokenUsage } },
      } };
      let renderer!: ReactTestRenderer;
      act(() => { renderer = create(<ChatTurn {...chatTurnProps(view)} />); });
      try {
        const header = renderer.root.findByProps({ className: "chat-thinking-toggle" });
        const usage = header.findByProps({ className: "chat-response-token-usage" });
        expect(usage.findByProps({ className: "chat-usage-total" }).children).toEqual(["Token 0"]);
        expect(usage.findAllByProps({ className: "chat-usage-cache" })).toHaveLength(0);
        expect(usage.props["aria-label"]).toContain("非整个 Thread 总计");
        expect(usage.props["aria-label"]).toContain("输入：0");
        expect(usage.props["aria-label"]).toContain("输出：0");
        expect(renderer.root.findAllByProps({ className: "chat-response-actions" })).toHaveLength(0);
        if (displayMode === "live") expect(JSON.stringify(renderer.toJSON())).not.toContain("Item 计数同步中");
        act(() => renderer.update(<ChatTurn {...chatTurnProps({ ...view, events: [], lastModelRequest: undefined, messageStream: undefined })} />));
        expect(renderer.root.findAllByProps({ className: "chat-response-token-usage" })).toHaveLength(0);
      } finally { act(() => renderer.unmount()); }
    });
  }

  test("空内部用户消息默认隐藏原文并提供消息操作菜单", () => {
    const value = conversation("done");
    value.userMessage = {
      ...value.userMessage!,
      content: "",
      metadata: { internal: true },
    };

    const html = renderToStaticMarkup(<ChatTurn {...chatTurnProps(value)} />);

    expect(html).toContain('aria-label="空用户消息，右键菜单可查看原始消息"');
    expect(html).not.toContain("chat-user-action-menu");
    expect(html).not.toContain("codicon-add");
    expect(html).not.toContain("<system_reminder>原始消息</system_reminder>");
  });

  test("完成轮次保留用户消息且不再占用回复工具栏", () => {
    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={conversation("done")}
        showRawDetails={false}
        isLastTurn
        sessionBusy={false}
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).toContain('aria-label="用户消息"');
    expect(html).not.toContain("codicon-add");
    expect(html).not.toContain('class="chat-response-actions"');
    expect(html).not.toContain("暂未开放");
    expect(html).not.toContain("重新生成最后回复");
  });

  test("会话有运行中任务时禁用历史轮次编辑且不展示重新生成", () => {
    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={conversation("done")}
        showRawDetails={false}
        isLastTurn
        sessionBusy
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).toContain('aria-label="用户消息"');
    expect(html).not.toContain("重新生成最后回复");
  });

  test("最后一个失败轮次不展示独立重试入口", () => {
    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={conversation("error", "job_failed")}
        showRawDetails={false}
        isLastTurn
        sessionBusy={false}
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).not.toContain("重试失败轮次");
  });

  test("同一轮后续系统 Job 的短回复不得覆盖较完整的最终答复", () => {
    const value = conversation("done");
    value.assistantMessages = [
      {
        ...value.assistantMessages![0],
        message_id: "msg_complete",
        content: "完整团队汇报：团队、成员、任务状态、子会话和审查结论均已确认。",
        metadata: { phase: "final_answer" },
      },
      {
        ...value.assistantMessages![0],
        message_id: "msg_short_notification",
        content: "已查看团队面板。",
        metadata: { phase: "final_answer" },
      },
    ];
    value.responseItems = [{
      ...value.responseItems![0],
      text: "完整团队汇报：团队、成员、任务状态、子会话和审查结论均已确认。",
    }];

    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={value}
        showRawDetails={false}
        isLastTurn
        sessionBusy={false}
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).toContain("完整团队汇报");
    expect(html).not.toContain("已查看团队面板");
  });

  test("会话轮次不重复提供队列操作", () => {
    const value = conversation("queued");
    value.pending = true;
    value.queueDispatchPolicy = "after_execution_interrupt";
    value.source = "pending";
    value.assistantMessages = [];
    value.events = [];

    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={value}
        showRawDetails={false}
        isLastTurn
        sessionBusy
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).toContain("原始问题");
    expect(html).not.toContain("中断边界后投递");
    expect(html).not.toContain('title="编辑待处理消息"');
    expect(html).not.toContain('title="从 FIFO 队列撤回"');
  });

  test("内部委派任务使用专用展示且不允许编辑或重新生成", () => {
    const value = conversation("done");
    value.userMessage = {
      ...value.userMessage!,
      content: "检查认证模块",
      metadata: { internal_display_kind: "delegated_task" },
    };

    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={value}
        showRawDetails={false}
        isLastTurn
        sessionBusy={false}
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).toContain("委派任务");
    expect(html).toContain("检查认证模块");
    expect(html).not.toContain("编辑并从此处继续");
    expect(html).not.toContain("重新生成最后回复");
  });

  test("生成分支回报显示为内部会话生成状态", () => {
    const value = conversation("done");
    value.userMessage = {
      ...value.userMessage!,
      content: "生成分支已结束，主会话正在处理返回结果。",
      metadata: { internal_display_kind: "generated_session_result" },
    };

    const html = renderToStaticMarkup(
      <ChatTurn
        {...mediaProps}
        conversation={value}
        showRawDetails={false}
        isLastTurn
        sessionBusy={false}
        onLoadAgentStateMessageRawContent={loadAgentStateMessageRawContent}
        onReplayTurn={async () => {}}
      />,
    );

    expect(html).toContain("会话生成");
    expect(html).not.toContain("generated_session_result");
  });
});

function ChatTurn(props: React.ComponentProps<typeof OriginalChatTurn>) { return <TranscriptTestView><OriginalChatTurn {...props} /></TranscriptTestView>; }
