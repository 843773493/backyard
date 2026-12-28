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
  stream.toolCalls[callId] = { model_call_id: "model", tool_name: "read_file",
    arguments_anchor: { item_id: "call", view_id: "view", view_revision: 4 },
    result_anchor: { item_id: "attempt-result", view_id: "view", view_revision: 5 } };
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
