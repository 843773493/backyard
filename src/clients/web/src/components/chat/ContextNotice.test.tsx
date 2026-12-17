import { TranscriptTestView } from "../../tests/fixtures/transcriptView";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { expect, test } from "bun:test";
import OriginalContextNotice from "./ContextNotice";
import TooltipButton from "../overlays/TooltipButton";
import { ChatItemMenuContext, ChatItemOwnerContext, OpenChatItemContentContext,
  ContextNoticeContinuationContext,
  type ChatItemMenuRequest } from "./itemContextMenu";
import type { TurnResponseItem } from "../../types/backend";
import { responseItemsToTimelineItems } from "../../state/timeline/responseItems";

const notice = { kind: "context_notice", id: "notice:context", projection: "summary",
  source: { message_sequence: 0, item_id: "notice", logical_item_ordinal: 4 },
  context_kind: "checkpoint_reminder", context_model_call_id: "call-2", context_before_item_id: "answer-2",
  context_content_ref: { kind: "item", item_id: "notice" }, context_content_length: 512,
  context_anchor: "before_model_call", context_anchor_ordinal: 4 } satisfies TurnResponseItem;

test("展开与菜单不读取正文，选择一条只打开该来源", async () => {
  let request: ChatItemMenuRequest | undefined;
  const opened: unknown[] = [];
  let renderer!: ReactTestRenderer;
  const second = { ...notice, id: "second:context", context_content_ref: {
    kind: "sealed_contribution", session_id: "original-session", thread_id: "original-thread",
    assembly_id: "assembly", contribution_id: "prompt",
  } } satisfies TurnResponseItem;
  await act(async () => { renderer = create(<>
    <ChatItemOwnerContext.Provider value={{ sessionId: "session", threadId: "thread" }}>
      <ChatItemMenuContext.Provider value={value => { request = value; }}>
        <OpenChatItemContentContext.Provider value={(target) => { opened.push(target); }}>
          <ContextNotice notices={[notice, second]} />
        </OpenChatItemContentContext.Provider>
      </ChatItemMenuContext.Provider>
    </ChatItemOwnerContext.Provider>
  </>); });
  try {
    const marker = renderer.root.findByType("button");
    await act(async () => marker.props.onClick());
    expect(renderer.root.findAllByProps({ className: "chat-context-source" })).toHaveLength(2);
    expect(renderer.root.findAllByType("pre")).toHaveLength(0);
    const element = { ownerDocument: { getSelection: () => null }, getRootNode: () => ({}), contains: () => true };
    marker.props.onKeyDown({ key: "F10", shiftKey: true, target: { closest: () => null }, currentTarget: element,
      preventDefault() {}, stopPropagation() {} });
    expect(request?.target?.contextSources?.map(source => source.reference)).toEqual([notice.context_content_ref, second.context_content_ref]);
    expect(request?.actions.map(action => action.id)).toEqual(["toggleContext"]);
    expect(opened).toEqual([]);
    const selected = renderer.root.findAllByProps({ className: "chat-context-heading" })[1];
    await act(async () => selected.props.onClick());
    expect(opened).toMatchObject([{ sessionId: "session", threadId: "thread",
      contextSources: [{ reference: second.context_content_ref }] }]);
    await act(async () => marker.props.onClick());
    expect(renderer.root.findAllByProps({ className: "chat-context-source" })).toHaveLength(0);
  } finally { act(() => renderer.unmount()); }
});

test("来源列表只显示可读名称，不暴露版本指纹、内部 ID 或裸长度", async () => {
  const kinds = ["csm_protocol", "agent_instructions", "runtime_identity", "todo-list",
    "filesystem-rules", "compact-tool-usage", "skill_catalog_metadata", "mcp_tool_catalog",
    "workspace_agents", "goal_control_policy", "goal_state", "goal_advance", "unrecognized-kind",
    "persistent_task_policy", "skill", "skill"];
  const names = ["上下文来源规则", "Agent 指令", "运行身份", "任务列表规则",
    "文件操作规则", "上下文压缩规则", "Skill 目录", "扩展工具目录",
    "工作区指令", "Goal 控制规则", "Goal 状态快照", "Goal 推进指令", "运行时上下文",
    "持久任务说明", "Skill 正文（第 15 项）", "Skill 正文（第 16 项）"];
  const notices: TurnResponseItem[] = kinds.map((kind, index) => ({ ...notice,
    id: `context:${index}`, context_kind: kind, context_source_id: `instruction:${kind}`,
    context_source_revision: `sha256:jcs:v1:${"a".repeat(64)}`, context_content_length: 2693,
    context_source_tracking_at_seal: [7, 12, 13, 14].includes(index) ? "tracked" : index === 15 ? "untracked" : undefined,
  }));
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<ContextNotice notices={notices} />); });
  try {
    const marker = renderer.root.findByType("button");
    expect(marker.props["aria-label"]).toBe("上下文来源 · 16 项");
    expect(marker.props.title).toBeUndefined();
    const tooltip = renderer.root.findByType(TooltipButton).props.tooltip;
    expect(tooltip).toContain("上下文来源 · 16 项 · 上下文来源规则 · Agent 指令");
    expect(tooltip).not.toContain(names[2]);
    await act(async () => marker.props.onClick());
    expect(renderer.root.findByType(TooltipButton).props.tooltip).toBeUndefined();
    expect(renderer.root.findAllByProps({ className: "chat-source-name" })
      .map(heading => heading.children.join(""))).toEqual(names);
    expect(renderer.root.findAllByProps({ className: "chat-context-source" })
      .filter(row => row.findAllByProps({ className: "chat-source-detail" }).length > 0)
      .map(row => [row.findByProps({ className: "chat-source-name" }).children.join(""),
        row.findByProps({ className: "chat-source-detail" }).children.join("")]))
      .toEqual([7, 12, 13, 14].map(index => [names[index], "CSM 跟踪"]));
    const rendered = JSON.stringify(renderer.toJSON());
    for (const internal of ["sha256:", "instruction:", "2693", ...kinds]) {
      expect(tooltip).not.toContain(internal);
      expect(rendered).not.toContain(internal);
    }
  } finally { act(() => renderer.unmount()); }
});

test("注入来源按 structured_prompt_kind 显示各自的简短标题", async () => {
  const expectations: Array<[string, string]> = [
    ["task_input", "任务输入"],
    ["generated_session_result", "子任务结果"],
    ["delegated_task", "委派任务"],
    ["persistent_task", "持久任务"],
    ["persistent_task_check", "持久任务判定"],
    ["session_message", "会话消息"],
    ["team_state", "协作信息更新"],
    ["team_membership", "团队加入"],
    ["team_task_assignment", "团队任务"],
    ["team_task_update", "团队任务更新"],
    ["team_task_steer", "团队任务补充"],
    ["terminal_execution_completed", "终端命令结束"],
    ["mcp_connection_completed", "MCP 连接完成"],
    ["execution_resume", "执行恢复"],
    ["checkpoint_reminder", "执行恢复提示"],
    ["empty_response_retry", "重试与纠偏提示"],
    ["team_unrecognized_kind", "运行时上下文（第 17 项）"],
    ["unrecognized-kind", "运行时上下文（第 18 项）"],
  ];
  const notices: TurnResponseItem[] = expectations.map(([kind], index) => ({ ...notice,
    id: `injected:${index}`, context_kind: kind, context_source_id: `injected:${kind}` }));
  const renderer = create(<ContextNotice notices={notices} />);
  try {
    const marker = renderer.root.findByType("button");
    await act(async () => marker.props.onClick());
    expect(renderer.root.findAllByProps({ className: "chat-source-name" })
      .map(heading => heading.children.join(""))).toEqual(expectations.map(([, name]) => name));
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

test("同一输入边界按实际派发顺序，不随补页和时钟变化", () => {
  const first = { ...notice, context_anchor_ordinal: 4, context_call_order: 9,
    source: { message_sequence: 0, created_at: "2026-12-08T00:00:01Z" } };
  const second = { ...first, id: "second-call-context", context_model_call_id: "call-later", context_call_order: 10,
    source: { message_sequence: 0, created_at: "2026-12-08T00:00:00Z" } };
  const items = responseItemsToTimelineItems([second, first]);
  expect(items.flatMap(item => item.kind === "context_event" ? item.notices.map(part => part.id) : []))
    .toEqual([first.id, second.id]);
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
