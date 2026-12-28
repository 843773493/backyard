import { describe, expect, test } from "bun:test";
import type { ConversationView } from "../../types/frontend";
import type { InternalExecutionHistory, TurnResponseItem } from "../../types/backend";
import { chatTranscriptItems } from "./transcriptItems";

function turn(
  turnId: string,
  turnOrdinal: number,
  rootLogicalItemOrdinal: number,
  firstItemSequence: number,
  lastItemSequence: number,
): ConversationView {
  return {
    conversationId: turnId,
    displayMode: "history",
    turnId,
    turnRevision: 1,
    turnOrdinal,
    turnItemsView: "summary",
    rootLogicalItemOrdinal,
    turnStatus: "completed",
    activityStats: {
      duration_ms: null,
      item_count: 1,
      first_item_sequence: firstItemSequence,
      last_item_sequence: lastItemSequence,
    },
    sessionId: "session-main",
    userMessage: null,
    assistantMessages: [],
    events: [],
    status: "done",
    jobId: turnId,
    pending: false,
    source: "turn",
  };
}

const internalExecution: InternalExecutionHistory = {
  execution_id: "execution-private",
  job_id: "job-private",
  session_id: "ses_internal",
  thread_id: "thr_internal",
  status: "completed",
  created_at: "2026-10-03T00:00:00Z",
  updated_at: "2026-10-03T00:00:01Z",
  response_items: [],
};

describe("internal execution transcript items", () => {
  test("独立执行缺口不拆开同一分段，也不跨越其它轮次", () => {
    const gap = (ordinal: number) => ({ item_id: `missing-${ordinal}`, logical_item_ordinal: ordinal, reason: "invalid_record" });
    const parts = [1, 4].map((ordinal): TurnResponseItem => ({
      kind: "text", projection: "detail", id: `part-${ordinal}`, text: "正文",
      source: { item_id: `id-${ordinal}`, message_sequence: ordinal, logical_item_ordinal: ordinal, process_segment_item_id: "id-1" },
    }));
    const items = chatTranscriptItems([turn("next", 1, 5, 5, 5)], [{ ...internalExecution,
      response_items: parts, history_gaps: [gap(3), gap(6), gap(2)] }], true);
    expect(items.map(item => item.kind)).toEqual(["execution_response", "turn", "execution_gap"]);
    expect(items[0]).toMatchObject({ parts, historyGaps: [gap(2)] });
    expect(items[2]).toMatchObject({ gap: gap(6) });
  });

  test("输出前后的上下文补页补齐身份，但不越过中间的消息", () => {
    const placeholder: TurnResponseItem = {
      kind: "context_notice", id: "notice-before-output", projection: "summary",
      source: { message_sequence: 0, execution_id: internalExecution.execution_id },
      context_model_call_id: "model-call", context_anchor: "before_model_call",
      context_anchor_ordinal: 2, context_plan_ordinal: 1, context_call_order: 8,
    };
    const positioned: TurnResponseItem = {
      ...placeholder, id: "notice-later-page", context_plan_ordinal: 129,
      context_before_item_id: "answer",
    };
    const answer: TurnResponseItem = {
      kind: "text", id: "answer", projection: "detail", text: "输出",
      source: { message_sequence: 1, item_id: "answer", logical_item_ordinal: 10, model_call_id: "model-call", execution_id: internalExecution.execution_id },
    };
    const initial = chatTranscriptItems([], [{ ...internalExecution, response_items: [placeholder] }], true)
      .find(item => item.kind === "context_event");
    expect(initial).toBeDefined();
    const sharedBoundary = chatTranscriptItems([turn("next-turn", 1, 2, 2, 2)], [{ ...internalExecution,
      response_items: [placeholder] }], true);
    expect(sharedBoundary.map(item => item.kind)).toEqual(["execution_header", "context_event", "turn"]);
    for (const notices of [[placeholder, positioned], [positioned, placeholder]]) {
      const items = chatTranscriptItems([turn("other-turn", 1, 5, 5, 5)], [{ ...internalExecution,
        response_items: [...notices, answer] }], true);
      expect(items.map(item => item.kind)).toEqual(["context_event", "turn", "execution_response"]);
      expect(items[0].key).toBe(initial!.key);
      expect(items[0].kind === "context_event" && items[0].notices).toHaveLength(2);
    }
    const later: InternalExecutionHistory = { ...internalExecution, execution_id: "execution-later",
      response_items: [{ ...placeholder, id: "later-notice", context_call_order: 9,
        context_model_call_id: "later-call", source: { ...placeholder.source, execution_id: "execution-later" } }] };
    const earlier = { ...internalExecution, response_items: [placeholder] };
    const markers = chatTranscriptItems([], [later, earlier]);
    expect(markers.map(item => item.kind === "context_event" && item.notices[0].id))
      .toEqual([placeholder.id, "later-notice"]);
  });

  test("没有 internal execution 时也按 root membership 排列逆序到达的 Turn", () => {
    const conversations = [turn("turn-after", 2, 17, 17, 20), turn("turn-before", 1, 1, 1, 4)];
    expect(chatTranscriptItems(conversations, []).map((item) => item.key))
      .toEqual(["turn-before", "turn-after"]);
  });

  test("keeps an empty Turn at its root coordinate despite diagnostic activity ranges", () => {
    const emptyTurn = turn("turn-empty", 1, 3, 100, 100);
    emptyTurn.activityStats = {
      duration_ms: null,
      item_count: 0,
    };
    const items = chatTranscriptItems([emptyTurn, turn("turn-later", 2, 9, 1, 1)], []);

    expect(items.map((item) => item.key)).toEqual([
      "turn-empty",
      "turn-later",
    ]);
  });

  test("Turn root 必须和 Turn ordinal 保持严格同序", () => {
    expect(() => chatTranscriptItems([
      turn("turn-1", 1, 20, 1, 1),
      turn("turn-2", 2, 10, 2, 2),
    ], [])).toThrow("Turn ordinal 与 root membership ordinal 顺序冲突");
  });

  test("重复或缺失的 membership ordinal 显式报 projection integrity", () => {
    expect(() => chatTranscriptItems([
      turn("turn-1", 1, 4, 1, 1),
      turn("turn-2", 2, 4, 2, 2),
    ], [])).toThrow("root membership ordinal 重复: 4");

    const missingRoot = turn("turn-missing", 1, 10, 1, 1);
    missingRoot.rootLogicalItemOrdinal = undefined;
    expect(() => chatTranscriptItems([missingRoot], []))
      .toThrow("history projection integrity");
  });
});
