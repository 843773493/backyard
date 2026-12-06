import { TranscriptTestView } from "../../tests/fixtures/transcriptView";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { expect, test } from "bun:test";
import OriginalContextNotice from "./ContextNotice";
import { ChatItemMenuContext, ChatItemOwnerContext,
  ContextNoticeContinuationContext,
  type ChatItemMenuRequest } from "./itemContextMenu";
import type { TurnResponseItem } from "../../types/backend";
import { responseItemsToTimelineItems } from "../../state/timeline/responseItems";

const notice = { kind: "context_notice", id: "notice:context", projection: "summary",
  source: { message_sequence: 0, item_id: "notice", logical_item_ordinal: 4 },
  context_kind: "checkpoint_reminder", context_model_call_id: "call-2", context_before_item_id: "answer-2",
  context_content_ref: { kind: "item", item_id: "notice" }, context_content_length: 512,
  context_anchor: "before_model_call", context_anchor_ordinal: 4 } satisfies TurnResponseItem;

test("展开来源、键盘菜单及取消只消费元数据，不读取正文", async () => {
  let request: ChatItemMenuRequest | undefined;
  let renderer!: ReactTestRenderer;
  const second = { ...notice, id: "second:context", context_content_ref: {
    kind: "sealed_contribution", session_id: "original-session", thread_id: "original-thread",
    assembly_id: "assembly", contribution_id: "prompt",
  } } satisfies TurnResponseItem;
  await act(async () => { renderer = create(<>
    <ChatItemOwnerContext.Provider value={{ sessionId: "session", threadId: "thread" }}>
      <ChatItemMenuContext.Provider value={value => { request = value; }}>
        <ContextNotice notices={[notice, second]} />
      </ChatItemMenuContext.Provider>
    </ChatItemOwnerContext.Provider>
  </>); });
  try {
    const marker = renderer.root.findByProps({ className: "chat-context-marker" });
    await act(async () => marker.props.onClick());
    expect(renderer.root.findAllByProps({ className: "chat-context-source" })).toHaveLength(2);
    expect(renderer.root.findAllByType("pre")).toHaveLength(0);
    const element = { ownerDocument: { getSelection: () => null }, getRootNode: () => ({}), contains: () => true };
    marker.props.onKeyDown({ key: "F10", shiftKey: true, target: { closest: () => null }, currentTarget: element,
      preventDefault() {}, stopPropagation() {} });
    expect(request?.target?.contextSources?.map(source => source.reference)).toEqual([notice.context_content_ref, second.context_content_ref]);
    expect(request?.actions.map(action => action.id)).toEqual(["toggleContext"]);
    request = undefined;
    await act(async () => marker.props.onClick());
    expect(renderer.root.findAllByProps({ className: "chat-context-source" })).toHaveLength(0);
  } finally { act(() => renderer.unmount()); }
});

test("来源列表只显示可读名称，不暴露版本指纹、内部 ID 或裸长度", async () => {
  const kinds = ["csm_protocol", "agent_instructions", "runtime_identity", "todo-list",
    "filesystem-rules", "compact-tool-usage", "skill_catalog_metadata", "mcp_tool_catalog",
    "workspace_agents", "goal_control_policy", "goal_state", "goal_advance"];
  const names = ["上下文来源规则", "CSM 跟踪：Agent 指令", "CSM 跟踪：运行身份", "CSM 跟踪：任务列表规则",
    "CSM 跟踪：文件操作规则", "CSM 跟踪：上下文压缩规则", "CSM 跟踪：Skill 目录", "扩展工具目录",
    "CSM 跟踪：工作区指令", "Goal 控制规则", "Goal 状态快照", "Goal 推进指令"];
  const notices: TurnResponseItem[] = kinds.map((kind, index) => ({ ...notice,
    id: `context:${index}`, context_kind: kind, context_source_id: `instruction:${kind}`,
    context_source_revision: `sha256:jcs:v1:${"a".repeat(64)}`, context_content_length: 2693,
  }));
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<ContextNotice notices={notices} />); });
  try {
    const marker = renderer.root.findByProps({ className: "chat-context-marker" });
    expect(marker.props.title).toContain(names.join(" · "));
    await act(async () => marker.props.onClick());
    expect(renderer.root.findAllByProps({ className: "chat-context-heading" })
      .map(heading => heading.children.join(""))).toEqual(names.map((name, index) => `${index + 1}. ${name}`));
    const rendered = JSON.stringify(renderer.toJSON());
    for (const internal of ["sha256:", "instruction:", "2693", ...kinds]) expect(rendered).not.toContain(internal);
  } finally { act(() => renderer.unmount()); }
});

test("同请求同锚点合成一条标记，在历史和实时模型输出前展示", () => {
  const earlier: TurnResponseItem = { kind: "text", id: "answer-1", projection: "detail", text: "之前",
    source: { message_sequence: 1, item_id: "answer-1", logical_item_ordinal: 1, model_call_id: "call-1" } };
  for (const projection of ["detail", "streaming"] as const) {
    const answer: TurnResponseItem = { kind: "text", id: "answer-2", projection, text: "之后",
      source: { message_sequence: 2, ...(projection === "detail" ? { item_id: "answer-2" } : {}), model_call_id: "call-2" } };
    const items = responseItemsToTimelineItems([earlier, answer, notice, { ...notice, id: "second:context" }]);
    expect(items.map(item => item.kind)).toEqual(["aggregated_text", "context_event", "aggregated_text"]);
  }
  const failed = responseItemsToTimelineItems([earlier, { ...notice, context_before_item_id: undefined, context_anchor_ordinal: 2 }]);
  expect(failed.map(item => item.kind)).toEqual(["aggregated_text", "context_event"]);
  const first = { ...notice, context_before_item_id: undefined, context_anchor_ordinal: 2, context_plan_ordinal: 1 };
  const latePage = { ...first, id: "source-2", context_plan_ordinal: 2 };
  const last = { ...first, id: "notice:call-3", context_model_call_id: "call-3", context_anchor_ordinal: 3 };
  const merged = responseItemsToTimelineItems([earlier, last, latePage, first]);
  expect(merged.flatMap(item => item.kind === "context_event" ? item.notices.map(source => source.id) : [item.id]))
    .toEqual([earlier.id, first.id, latePage.id, last.id]);
  const streamed: TurnResponseItem = { ...earlier, id: "stream-after-retry", projection: "streaming",
    source: { message_sequence: 0, model_call_id: "call-3" } };
  const retryOrder = responseItemsToTimelineItems([earlier, streamed, first], {
    modelCalls: { "call-2": { attempt: 2 }, "call-3": { attempt: 3 } },
  });
  expect(retryOrder.map(item => item.kind)).toEqual(["aggregated_text", "context_event", "aggregated_text"]);
  const beforeUser = responseItemsToTimelineItems([earlier, { ...notice, context_anchor: "before_user_message" }]);
  expect(beforeUser.map(item => item.kind)).toEqual(["aggregated_text"]);
});

test("元数据续页只由显式按钮触发，加载中禁用并展示失败", async () => {
  const calls: string[] = [];
  let reject!: (error: Error) => void;
  const pending = new Promise<void>((_, no) => { reject = no; });
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<>
    <ContextNoticeContinuationContext.Provider value={cursor => { calls.push(cursor); return pending; }}>
      <ContextNotice notices={[{ ...notice, context_cursor: "original-page-remainder" }]} />
    </ContextNoticeContinuationContext.Provider>
  </>); });
  try {
    expect(calls).toEqual([]);
    const button = renderer.root.findAllByType("button").at(-1)!;
    let request!: Promise<void>;
    await act(async () => { request = button.props.onClick(); });
    expect(calls).toEqual(["original-page-remainder"]);
    expect(button.props.disabled).toBe(true);
    await act(async () => { reject(new Error("原历史视图已变化")); await request; });
    expect(renderer.root.findByProps({ role: "alert" }).children).toEqual(["原历史视图已变化"]);
    expect(button.props.disabled).toBe(false);
  } finally { act(() => renderer.unmount()); }
});

function ContextNotice(props: React.ComponentProps<typeof OriginalContextNotice>) { return <TranscriptTestView><OriginalContextNotice {...props} /></TranscriptTestView>; }
