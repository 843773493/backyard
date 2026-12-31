import { expect, test } from "bun:test";
import type { TraceEvent } from "../../types/backend";
import type { ConversationView, FrontendReceivedEvent } from "../../types/frontend";
import { buildTraceTimelineItems } from "../timeline/chatTimeline";
import { buildKeyTraceSummary, orderedTraceItems } from "./eventQueueDisplay";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) {
    throw new Error(message);
  }
}

function event(
  index: number,
  type: TraceEvent["type"],
  payload: Record<string, unknown>,
  partId: string | null = null,
): TraceEvent {
  return {
    event_id: `evt_${index}`,
    part_id: partId,
    session_id: "ses_event_display",
    thread_id: "thr_00000000700070008000000000000001",
    job_id: "job_event_display",
    type,
    phase: type.startsWith("tool_") ? "tool" : "text",
    title: type,
    content: "",
    timestamp: `2026-07-06T00:00:0${index}.000Z`,
    payload,
    raw: { payload },
  };
}

function receivedTrace(
  trace: TraceEvent,
  receivedAt = trace.timestamp,
): FrontendReceivedEvent {
  return {
    id: trace.event_id,
    kind: "trace",
    source: "initial_load",
    sessionId: trace.session_id,
    receivedAt,
    event: trace,
  };
}

test("Trace排序优先事件时间，非法时间回退接收时间并保留重复ID首次记录", () => {
  const late = event(4, "agent_end", {});
  const invalidTime = { ...event(2, "agent_end", {}), timestamp: "invalid" };
  const early = event(1, "agent_end", {});
  const duplicateLate = { ...late, timestamp: "2026-07-06T00:00:00.000Z" };

  const ordered = orderedTraceItems([
    receivedTrace(late, "2026-07-06T00:00:01.000Z"),
    receivedTrace(invalidTime, "2026-07-06T00:00:02.000Z"),
    receivedTrace(early, "2026-07-06T00:00:03.000Z"),
    receivedTrace(duplicateLate),
  ]);

  expect(ordered.map((item) => item.id)).toEqual([
    early.event_id,
    invalidTime.event_id,
    late.event_id,
  ]);
  expect(
    ordered.map((item) => item.kind === "trace" ? item.event.timestamp : null),
  ).toEqual([early.timestamp, invalidTime.timestamp, late.timestamp]);
});

test("事件汇总只接受 Skill 加载成功回执，普通文件和失败回执不算激活", () => {
  const receipt = { name: "actual", mode: "tracked", status: "loaded", append_status: "appended", error: null };
  const events = [
    event(1, "tool_call_start", { tool_name: "read_file", args: { path: ".bkyd/skills/fake/SKILL.md" } }),
    event(2, "tool_call_end", { tool_name: "read_file", result: receipt }),
    event(3, "tool_call_end", { tool_name: "different_name", loaded_skill: "actual", result: JSON.stringify(receipt) }),
    event(4, "tool_call_end", { tool_name: "skill_load", result: { ...receipt, name: "failed", status: "error" } }),
    event(5, "tool_call_end", { tool_name: "skill_load", result: { ...receipt, name: "untracked", mode: "untrack" } }),
  ];
  const summary = buildKeyTraceSummary(events.map((trace) => receivedTrace(trace)));
  expect(summary.acceptedSkillLoads).toEqual(["actual"]);
});

const customToolEvents: TraceEvent[] = [
  event(1, "tool_call_start", {
    tool_name: "test_tool_2",
    args: {},
    invocation_tool_name: "invoke_extension_tool",
  }, "run_test_tool_2"),
  event(2, "tool_call_end", {
    tool_name: "test_tool_2",
    result: "4568",
    invocation_tool_name: "invoke_extension_tool",
  }, "run_test_tool_2"),
  event(3, "text_start", { kind: "markdown" }, "final_1"),
  event(4, "text_delta", { kind: "markdown", text: "4568" }, "final_1"),
  event(5, "text_end", { kind: "markdown", text: "4568" }, "final_1"),
  event(6, "agent_end", { final_text: "4568" }),
];

const eventSummary = buildKeyTraceSummary(
  customToolEvents.map((trace) => receivedTrace(trace)),
);
assert(
  eventSummary.keyFlowToolResults.some(
    (result) =>
      result.invocationToolName === "invoke_extension_tool" &&
      result.toolName === "test_tool_2" &&
      result.resultText === "4568",
  ),
  "事件视图关键链路应直接显示 invoke_extension_tool -> test_tool_2 -> 4568",
);

const failedItems = buildTraceTimelineItems([
  {
    conversationId: "conv_failed_tool",
    displayMode: "history",
    sessionId: "ses_failed_tool",
    userMessage: null,
    events: [
      event(5, "tool_call_start", {
        tool_name: "test_tool_2",
        args: {},
        invocation_tool_name: "invoke_extension_tool",
      }, "run_failed_tool"),
      event(6, "error", {
        error: "未知扩展工具: test_tool_2。当前可用扩展工具: 无",
        phase: "agent_execution",
      }),
      event(7, "job_failed", {
        error: "未知扩展工具: test_tool_2。当前可用扩展工具: 无",
      }),
    ],
    status: "error",
    jobId: "job_failed_tool",
    pending: false,
    source: "turn",
  } satisfies ConversationView,
]);
assert(
  failedItems.some((item) => item.kind === "aggregated_tool" && item.failed),
  "失败时未完成工具应收束为失败工具卡",
);
assert(
  !failedItems.some(
    (item) => item.kind === "trace" && item.eventType === "tool_call_start",
  ),
  "失败时不应残留正在调用的 tool_call_start 卡片",
);
assert(
  failedItems.filter(
    (item) => item.kind === "trace" && ["error", "job_failed"].includes(item.eventType),
  ).length === 1,
  "相同错误不应重复显示两张执行异常卡",
);
