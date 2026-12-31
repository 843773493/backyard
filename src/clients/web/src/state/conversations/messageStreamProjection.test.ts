import { expect, test } from "bun:test";

import { applyMessageStreamProjection, releaseHistoricalBlocks } from "./messageStreamProjection";
import type { ConversationView } from "../../types/frontend";
import type { TurnResponseItem } from "../../types/backend";
import { createMessageStreamState } from "../messageStream/state";
import { responseItemsToTimelineItems } from "../timeline/responseItems";
import { mergeConversation } from "./conversationMerge";

test("权威上下文标记在活动与终态流保持唯一，不混入历史正文", () => {
  const notice: TurnResponseItem = { id: "notice:context", kind: "context_notice", projection: "summary",
    source: { message_sequence: 0, item_id: "notice" }, context_model_call_id: "call-2" };
  const live: ConversationView = { conversationId: "turn", sessionId: "session", threadId: "thread", turnId: "turn",
    jobId: "job", displayMode: "live", status: "running", userMessage: null, assistantMessages: [], events: [],
    source: "pending", pending: true, responseItems: [notice] };
  const persisted: ConversationView = { ...live, source: "turn", responseItems: [notice] };
  const merged = mergeConversation(persisted, live);
  expect(merged.responseItems).toEqual([notice]);
  const stream = createMessageStreamState("session", "turn", "stream", "scope", "thread");
  for (const terminal of [false, true]) {
    const value: ConversationView = { ...merged, ...(terminal ? { turnStatus: "completed" } : {}) };
    const streams = new Map([["stream", { ...stream, streamStatus: terminal ? "completed" as const : "open" as const }]]);
    expect(applyMessageStreamProjection([value], streams, "scope")[0].responseItems).toEqual([notice]);
  }
});

test("只交接同一模型调用中唯一且已闭合的正文，保留仍在生成和身份有歧义的块", () => {
  const canonical: TurnResponseItem = { id: "canonical", kind: "text", projection: "detail", text: "已提交",
    source: { item_id: "item", model_call_id: "current", content_block_index: 0, message_sequence: 0 } };
  const turn: ConversationView = { conversationId: "turn", sessionId: "session", threadId: "thread", turnId: "turn",
    jobId: "job", displayMode: "live", status: "running", userMessage: null, assistantMessages: [], events: [],
    source: "turn", pending: false, responseItems: [canonical] };
  const stream = createMessageStreamState("session", "turn", "stream", "scope", "thread");
  const block: (typeof stream.blocks)[number] = { block_id: "block", block_index: 0, model_call_id: "current",
    carrier_type: "text", status: "completed", started_seq: 1, text: "流式正文", items: [],
    redacted: false, projection: "streaming" };
  const ids = (blocks: typeof stream.blocks) => applyMessageStreamProjection([turn],
    new Map([["stream", { ...stream, blocks }]]), "scope")[0].responseItems?.map(part => part.id);
  expect(ids([block])).toEqual(["canonical"]);
  expect(ids([{ ...block, status: "running" }])).toEqual(["canonical", "block"]);
  expect(ids([{ ...block, block_id: "previous", model_call_id: "previous" }, { ...block, started_seq: 2 }])).toEqual(["previous", "canonical"]);
  expect(ids([block, { ...block, block_id: "ambiguous", started_seq: 2 }])).toEqual(["canonical", "block", "ambiguous"]);
  const scalar = { ...canonical, source: { ...canonical.source, content_block_index: undefined } };
  const project = (blocks: typeof stream.blocks, responseItems: TurnResponseItem[] = [scalar]) =>
    applyMessageStreamProjection([{ ...turn, responseItems }], new Map([["stream", { ...stream, blocks }]]), "scope")[0].responseItems;
  expect(project([block])).toEqual([scalar]);
  const reasoning = { ...scalar, kind: "reasoning" as const, source: { ...scalar.source,
    message_group: { message_group_id: "message", ordinal: 0, size: 3 } } };
  const pending = { ...block, carrier_type: "reasoning_content" };
  expect(project([pending], [reasoning])).toEqual([reasoning]);
  expect(project([{ ...pending, block_index: 1 }], [reasoning])).toHaveLength(2);
  expect(project([{ ...pending, model_call_id: "other" }], [reasoning])).toHaveLength(2);
  expect(project([{ ...block, status: "running" }])).toHaveLength(2);
  expect(project([{ ...block, model_call_id: "other" }])).toHaveLength(2);
  expect(project([block, { ...block, block_index: 1, block_id: "another" }])).toHaveLength(3);
  expect(project([block], [scalar, { ...scalar, id: "other", source: { ...scalar.source, item_id: "other" } }])).toHaveLength(3);
  const active = { ...stream, executionId: "execution", blocks: [block,
    { ...block, block_index: 1, block_id: "unfinished", status: "running" as const, text: "继续生成" }] };
  const history = { turn_id: "turn", job_id: "job", session_id: "session", execution_id: "execution",
    status: "running" as const, ordinal: 1, revision: 1, created_at: "", updated_at: "",
    source_view_id: "view", source_view_revision: 7, response_items: [canonical] };
  const handedOff = releaseHistoricalBlocks(active, history);
  expect(handedOff.blocks[0]).toMatchObject({ text: "", items: [],
    historySource: { item_id: "item", fork_point: { view_id: "view", view_revision: 7 } } });
  expect(handedOff.blocks[1]).toBe(active.blocks[1]);
  expect(releaseHistoricalBlocks(active, { ...history, execution_id: "old" })).toBe(active);
  expect(releaseHistoricalBlocks(active, { ...history, response_items: [{ ...canonical, projection: "summary" }] })).toBe(active);
});

test("工具结果的历史请求载体与实时 attempt 只展示一次并保留执行摘要", () => {
  const stream = createMessageStreamState("session", "turn", "stream", "scope", "thread");
  const callId = "model:tool-call:read";
  stream.toolCalls[callId] = { model_call_id: "model", tool_name: "read_file", completed_seq: 1,
    arguments_anchor: { item_id: "call", view_id: "view", view_revision: 4 },
    result_anchor: { tool_attempt_id: "attempt", item_id: "attempt-result", view_id: "view", view_revision: 5 } };
  stream.toolExecutions = [{ tool_call_id: callId, tool_name: "read_file", tool_execution_id: "tool-execution",
    tool_invocation_id: "invocation", tool_attempt_id: "attempt", status: "completed", outcome: "success", started_seq: 1 }];
  const declared: TurnResponseItem = { kind: "tool_call", id: "call", projection: "detail", tool_call_id: "read",
    arguments: '{"path":"README.md"}',
    source: { item_id: "call", model_call_id: "model", message_sequence: 1 } };
  const result: TurnResponseItem = { kind: "tool_result", id: "request-result", projection: "summary", tool_call_id: "read",
    source: { item_id: "request-result", model_call_id: "model", message_sequence: 2 } };
  const turn: ConversationView = { conversationId: "turn", sessionId: "session", threadId: "thread", turnId: "turn",
    jobId: "job", displayMode: "live", status: "running", userMessage: null, assistantMessages: [], events: [],
    source: "turn", pending: false, sourceViewId: "earlier-root", sourceViewRevision: 3, responseItems: [declared, result] };
  const parts = applyMessageStreamProjection([turn], new Map([["stream", stream]]), "scope")[0].responseItems ?? [];
  expect(parts.map(part => part.id)).toEqual(["call", "request-result"]);
  expect(parts[0]?.arguments).toBe(declared.arguments);
  expect(parts[0]?.source).toEqual({ ...declared.source, fork_point: { view_id: "view", view_revision: 4 } });
  expect(parts[1]?.source).toEqual(result.source);
  expect(parts[1]?.tool_execution?.tool_attempt_id).toBe("attempt");
  expect(responseItemsToTimelineItems(parts)).toHaveLength(1);
});

test("历史先到、回执先到和声明已交接但未结束都只计算新增的一次工具", () => {
  const stream = createMessageStreamState("session", "turn", "stream", "scope", "thread");
  const call = "model:tool-call:read";
  const history = { view_id: "view-15", view_revision: 15, snapshot_seq: 90,
    tool_count: 15, reasoning_count: 3, subcall_count: 2, item_count: 33 };
  const next = { ...history, view_id: "view-16", view_revision: 16, tool_count: 16, item_count: 35, snapshot_seq: 94 };
  const turn: ConversationView = { conversationId: "turn", sessionId: "session", threadId: "thread", turnId: "turn",
    jobId: "job", displayMode: "live", status: "running", userMessage: null, assistantMessages: [], events: [],
    source: "turn", pending: false, sourceViewId: history.view_id, sourceViewRevision: history.view_revision,
    activityStats: { counts: history, item_count: 33, duration_ms: null } };
  const active = { ...stream, historyHandoff: history,
    toolCalls: { [call]: { model_call_id: "model", tool_name: "read_file", arguments_complete: true } } };
  const stats = (current: ConversationView, state: typeof stream) =>
    applyMessageStreamProjection([current], new Map([["stream", state]]), "scope")[0].activityStats;
  const declared: TurnResponseItem = { kind: "tool_call", id: "decl", projection: "summary", tool_call_id: "read",
    source: { item_id: "decl", model_call_id: "model", message_sequence: 1, activity_group_item_id: "group" } };
  const committed = { ...turn, responseItems: [declared], sourceViewId: next.view_id, sourceViewRevision: next.view_revision,
    activityStats: { counts: next, item_count: 34, duration_ms: null } };
  const finished = { ...stream, historyHandoff: next };
  // 已保存的是模型声明，工具尚未开始。重开时正文和位置用历史，等待状态用本次快照。
  for (const adopted of [false, true]) {
    const state = { ...active, toolCalls: { [call]: { ...active.toolCalls[call], adopted } } };
    const page = { ...committed, responseItems: [{ ...declared, status: "completed" as const,
      projection: "detail" as const, arguments: "已冻结参数" }] };
    const view = applyMessageStreamProjection([page], new Map([["stream", state]]), "scope")[0];
    expect(view.messageStream?.waitingToolCount).toBe(adopted ? 1 : 0);
    expect(view.responseItems).toMatchObject([{ id: "decl", arguments: "已冻结参数", status: adopted ? "pending" : "running" }]);
  }
  expect(stats(turn, active)).toMatchObject({ item_count: 34, counts: { tool_count: 16 } });
  expect(stats(committed, active)).toMatchObject({ item_count: 34, counts: { tool_count: 16 } });
  expect(stats(turn, finished)).toMatchObject({ item_count: 35, counts: { tool_count: 16 } });
  expect(stats({ ...committed, activityStats: { counts: next, item_count: 35, duration_ms: null } }, finished))
    .toMatchObject({ item_count: 35, counts: { tool_count: 16 } });
});
