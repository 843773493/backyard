import { expect, test } from "bun:test";
import type { ConversationView } from "../types/frontend";
import { conversationRequestUsage } from "./tokenUsage";

const usage = {
  input_tokens: 240, output_tokens: 30, total_tokens: 270,
  cache_read_input_tokens: 180, model_calls: 1, reported_model_calls: 1,
};
const conversation = {
  conversationId: "turn-usage", sessionId: "session", threadId: "thread", displayMode: "live", source: "turn",
  events: [], userMessage: null, status: "running", jobId: "job", pending: false,
} satisfies ConversationView;

test("新请求开始时立即使用其身份，旧请求用量留在旧请求", () => {
  const stream = {
    connectionStatus: "connected", streamStatus: "open", lastEventSeq: 4, failure: null,
    resumable: true,
    modelCalls: {
      first: { model_call_id: "first", attempt: 1, model: "first-model", status: "completed", usage },
      last: { model_call_id: "last", attempt: 2, model: "last-model", status: "running" },
    },
  } satisfies ConversationView["messageStream"];
  expect(conversationRequestUsage({ ...conversation, messageStream: { ...stream, currentModelCallId: "first" } })?.tokenUsage?.totalTokens)
    .toBe(270);
  expect(conversationRequestUsage({ ...conversation, messageStream: { ...stream, currentModelCallId: "last" } }))
    .toMatchObject({ modelUsage: { finalModelId: "last-model" }, tokenUsage: null, outcome: "running", settled: false });
});

test("终态历史保留首末请求身份，末次失败不借用首个请求用量", () => {
  const scope = { session_id: "original-session", thread_id: "original-thread" };
  const history: ConversationView = {
    ...conversation, displayMode: "history", status: "error",
    firstModelRequest: { ...scope, model_call_id: "first", model: "first-model", outcome: "completed", usage },
    lastModelRequest: { ...scope, model_call_id: "last", model: "last-model", outcome: "failed", usage: undefined },
  };
  expect(conversationRequestUsage(history)).toMatchObject({
    settled: true, outcome: "failed", tokenUsage: null,
    first: { tokenUsage: { cacheReadInputTokens: 180 } },
    target: { sessionId: "original-session", threadId: "original-thread", modelCallId: "last" },
  });
  expect(conversationRequestUsage({ ...history, lastModelRequest: { model: "last-model", usage: { ...usage, model_calls: 2 } } })?.tokenUsage)
    .toBeNull();
});
