import { expect, test } from "bun:test";

import { applyMessageStreamProjection } from "./messageStreamProjection";
import type { ConversationView } from "../../types/frontend";
import type { TurnResponseItem } from "../../types/backend";
import { createMessageStreamState } from "../messageStream/state";
import { mergeConversation } from "./conversationMerge";

test("权威上下文标记在活动与终态流保持唯一，不混入历史正文", () => {
  const notice: TurnResponseItem = { id: "notice:context", kind: "context_notice", projection: "summary",
    source: { message_sequence: 0, item_id: "notice" }, context_model_call_id: "call-2" };
  const live: ConversationView = { conversationId: "turn", sessionId: "session", threadId: "thread", turnId: "turn",
    jobId: "job", displayMode: "live", status: "running", userMessage: null, assistantMessages: [], events: [],
    source: "pending", pending: true, responseItems: [notice] };
  const persisted: ConversationView = { ...live, source: "turn", responseItems: [notice,
    { kind: "text", id: "history", projection: "detail", text: "不混入实时视图", source: { message_sequence: 1 } }] };
  const merged = mergeConversation(persisted, live);
  expect(merged.responseItems).toEqual([notice]);
  const stream = createMessageStreamState("session", "turn", "stream", "scope", "thread");
  for (const terminal of [false, true]) {
    const value: ConversationView = { ...merged, ...(terminal ? { turnStatus: "completed" } : {}) };
    const streams = new Map([["stream", { ...stream, streamStatus: terminal ? "completed" as const : "open" as const }]]);
    expect(applyMessageStreamProjection([value], streams, "scope")[0].responseItems).toEqual([notice]);
  }
});
