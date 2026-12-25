import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import PendingQueueDetails from "./PendingQueueDetails";
import { queuedThreadMessages } from "../../../state/threadStatus";
import type { ConversationView } from "../../../types/frontend";

function queuedConversation(
  conversationId: string,
  sequence: number,
  content: string,
  waitingReason?: string,
): ConversationView {
  return {
    conversationId,
    displayMode: "live",
    sessionId: "ses_queue",
    userMessage: {
      message_id: conversationId,
      session_id: "ses_queue",
      thread_id: "thr_queue",
      role: "user",
      content,
      attachments: [],
      metadata: {},
      created_at: "2026-08-22T00:00:00Z",
      updated_at: "2026-08-22T00:00:00Z",
    },
    assistantMessages: [],
    events: [],
    status: "queued",
    jobId: null,
    queueOperationId: `op_${conversationId}`,
    pending: true,
    enqueueSequence: sequence,
    waitingReason,
    queueReorderable: true,
    queueWithdrawable: true,
    queueSteerable: true,
    queueThreadRevision: 8,
    source: "pending",
  };
}

describe("PendingQueueDetails", () => {
  test("未采用的引导与待发消息同列，行内显示状态、取回和丢弃", async () => {
    const stopped = { ...queuedConversation("stopped", 1, "待取回正文"), steeringNotApplied: true };
    const queued = queuedConversation("queued", 2, "待发正文");
    const recovered: string[] = [];
    const discarded: string[] = [];
    let renderer!: ReactTestRenderer;
    act(() => {
      renderer = create(<PendingQueueDetails queued={[queued]} recoverable={[stopped]}
        editAction={{ run: async message => { recovered.push(message.message_id); } }}
        onDiscard={async target => { discarded.push(target.messageId); }} />);
    });
    const list = renderer.root.findByProps({ role: "list" });
    const rows = list.findAllByProps({ role: "listitem" });
    expect(rows.map(row => row.props["data-message-id"])).toEqual(["queued", "stopped"]);
    expect(rows[1].findByProps({ className: "chat-pending-state-label" }).props.children).toBe("未生效");
    const [recover, more] = rows[1].findAllByType("button");
    expect(recover?.props["aria-label"]).toBe("取回");
    expect(more?.props["aria-label"]).toBe("更多操作");
    await act(async () => { recover!.props.onClick({}); });
    act(() => { more!.props.onClick({}); });
    const discard = renderer.root.findAllByType("button").find(button => button.props.role === "menuitem");
    expect(discard?.children).toContain("丢弃");
    await act(async () => { discard!.props.onClick({}); });
    expect(recovered).toEqual(["stopped"]);
    expect(discarded).toEqual(["stopped"]);
    act(() => renderer.unmount());
  });

  test("纯附件队列消息可查看文件名，带正文消息仍保留正文", () => {
    const first = queuedConversation("files", 1, "");
    const second = queuedConversation("text", 2, "也请参考附件");
    const file = { file_id: "one", name: "说明.pdf" };
    const picture = { file_id: "two", name: "截图.png" };
    const conversations = [
      { ...first, userMessage: { ...first.userMessage!, attachments: [file, picture] } },
      { ...second, userMessage: { ...second.userMessage!, attachments: [file] } },
    ];
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<PendingQueueDetails queued={conversations} />); });
    const rows = renderer.root.findAllByProps({ role: "listitem" });
    expect(rows).toHaveLength(2);
    expect(rows[0]!.findByProps({ tooltip: "说明.pdf\n截图.png" }).props["aria-label"]).toBe("2 个附件");
    expect(rows[1]!.findByProps({ tooltip: "也请参考附件" })).toBeDefined();
    act(() => renderer.unmount());
  });

  test("只允许待投递的用户 Composer 消息从更多菜单取回", async () => {
    let renderer!: ReactTestRenderer;
    const queued = { ...queuedConversation("draftable", 1, "准备修改"), jobId: null,
      queueOperationId: "native-input", queueEditable: true, queueThreadRevision: 8 };
    const edits: unknown[] = [];
    act(() => {
      renderer = create(<PendingQueueDetails
        queued={[queued, { ...queuedConversation("job", 2, "已绑定执行"), jobId: "job_bound" },
          { ...queued, conversationId: "background", queueOperationId: "background", queueEditable: false }]}
        editAction={{ run: async (message, operationId) => { edits.push([message, operationId]); } }}
      />);
    });
    const more = renderer.root.findAllByType("button").filter(button => button.props["aria-label"] === "更多操作");
    expect(more).toHaveLength(1);
    act(() => more[0]!.props.onClick({}));
    const edit = renderer.root.findAllByType("button").find(button => button.props.role === "menuitem");
    expect(edit?.children).toContain("编辑消息");
    await act(async () => { edit!.props.onClick({}); });
    expect(edits).toEqual([[queued.userMessage, "native-input"]]);
    act(() => renderer.unmount());
  });

  test("键盘乐观重排保留系统槽位，权威版本更新后以服务端为准", async () => {
    let renderer!: ReactTestRenderer;
    let finish!: () => void;
    const calls: unknown[] = [];
    const user = (id: string, position: number) => ({ ...queuedConversation(id, position + 1, id),
      pendingPosition: position, queueReorderable: true, queueThreadRevision: 8 });
    const conversations = [user("a", 0), { ...user("system", 1), queueReorderable: false }, user("b", 2)];
    const props = { onRemove: async () => {},
      onReorder: async (ids: string[], revision: number) => { calls.push([ids, revision]); await new Promise<void>(resolve => { finish = resolve; }); } };
    act(() => { renderer = create(<PendingQueueDetails {...props} queued={conversations} />); });
    const order = () => renderer.root.findAllByProps({ role: "listitem" }).map(node => node.props["data-message-id"]);
    expect(order()).toEqual(["a", "system", "b"]);
    act(() => {
      renderer.root.findAllByType("button").filter(node => node.props.className === "chat-pending-drag-handle")[1]!.props.onKeyDown({
        altKey: true, key: "ArrowUp", preventDefault() {}, stopPropagation() {},
      });
    });
    expect(order()).toEqual(["b", "system", "a"]);
    expect(calls).toEqual([[["b", "a"], 8]]);
    // 另一个客户端已推进队列；旧请求不能盖回权威顺序，也不添加错误行。
    act(() => { renderer.update(<PendingQueueDetails {...props} queued={conversations.map(item => ({ ...item, queueThreadRevision: 9 }))} />); });
    expect(order()).toEqual(["a", "system", "b"]);
    await act(async () => { finish(); });
    expect(order()).toEqual(["a", "system", "b"]);
    expect(renderer.root.findAllByProps({ role: "alert" })).toHaveLength(0);
    act(() => renderer.unmount());
  });
  test("只显示仍在队列中的消息，并位于 Composer 前的队列区域", async () => {
    let renderer!: ReactTestRenderer;
    const steered: [string, number][] = [];
    act(() => {
      renderer = create(
        <PendingQueueDetails
          queued={queuedThreadMessages([
            {
              ...queuedConversation("active", 1, "已经发送"),
              activeJobOverlay: true,
            },
            queuedConversation("queued_a", 2, "等待第一条完成"),
            queuedConversation("queued_b", 3, "等待执行结束", "等待当前执行结束"),
          ])}
          onRemove={async () => undefined}
          onSteer={async (messageId, revision) => { steered.push([messageId, revision]); }}
        />,
      );
    });
    const activeRenderer = renderer;

    const hasText = (text: string) => activeRenderer.root.findAll(
      (node) => typeof node.type === "string" && node.children.join("") === text,
    );
    const queue = activeRenderer.root.findAllByProps({ className: "chat-pending-composer-bar" });
    expect(queue).toHaveLength(1);
    expect(queue[0]?.props["data-queue-size"]).toBe(2);
    expect(hasText("已经发送")).toHaveLength(0);
    expect(hasText("等待第一条完成")).toHaveLength(1);
    expect(hasText("等待执行结束")).toHaveLength(1);
    expect(activeRenderer.root.findAllByType("textarea")).toHaveLength(0);
    expect(hasText("已排队")).toHaveLength(2);
    expect(activeRenderer.root.findAllByType("span").filter(node => node.props.className === "chat-pending-state")).toHaveLength(2);
    const clearAction = () => activeRenderer.root.findAllByProps({ role: "menuitem" })
      .find(button => button.children.includes("撤回全部排队消息"));
    expect(clearAction()).toBeUndefined();

    expect(activeRenderer.root.findAllByType("button").filter(node => node.props.className === "chat-pending-direction-button")).toHaveLength(2);
    const directionButtons = activeRenderer.root.findAllByType("button")
      .filter(node => node.props.className === "chat-pending-direction-button");
    await act(async () => directionButtons[0]!.props.onClick());
    expect(steered).toEqual([["queued_a", 8]]);
    expect(activeRenderer.root.findAllByProps({ role: "menu" })).toHaveLength(0);

    expect(clearAction()).toBeUndefined();
    activeRenderer.unmount();
  });
});
