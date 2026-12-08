import { expect, test } from "bun:test";
import type { TraceEvent } from "../types/backend";
import type { ConversationView } from "../types/frontend";
import {
  conversationModelUsage,
  conversationTokenUsage,
} from "./tokenUsage";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) {
    throw new Error(message);
  }
}

const tokenUsage = {
  input_tokens: 240,
  output_tokens: 30,
  total_tokens: 270,
  cache_read_input_tokens: 180,
  model_calls: 1,
  reported_model_calls: 1,
};

const agentEnd: TraceEvent = {
  event_id: "evt_agent_end_usage",
  part_id: null,
  session_id: "ses_usage",
  thread_id: "thr_00000000700070008000000000000001",
  job_id: "job_usage",
  type: "agent_end",
  timestamp: "2026-07-13T00:00:00.000Z",
  payload: { token_usage: tokenUsage },
  raw: { payload: { token_usage: tokenUsage } },
};

const traceConversation = {
  conversationId: "msg_usage",
  displayMode: "live",
  sessionId: "ses_usage",
  userMessage: null,
  assistantMessages: [],
  events: [agentEnd],
  status: "done",
  jobId: "job_usage",
  pending: false,
  source: "turn",
} satisfies ConversationView;

const traceResult = conversationTokenUsage(traceConversation);
assert(traceResult?.totalTokens === 270, "应从实时 agent_end 读取总 token");
assert(
  traceResult.cacheReadInputTokens === 180,
  "应从实时 agent_end 读取缓存命中 token",
);

test("历史回合使用同一次请求的模型和用量，不受残留实时事件影响", () => {
  const history = {
    ...traceConversation, displayMode: "history",
    lastModelRequest: { model: "persisted-model", usage: { ...tokenUsage, total_tokens: 300 } },
  } satisfies ConversationView;
  expect(conversationTokenUsage(history)?.totalTokens).toBe(300);
  expect(conversationModelUsage(history)?.finalModelId).toBe("persisted-model");
  expect(conversationTokenUsage({ ...history, lastModelRequest: null })).toBeNull();
});

assert(
  conversationTokenUsage({
    ...traceConversation,
    events: [
      {
        ...agentEnd,
        payload: {
          token_usage: {
            ...tokenUsage,
            model_calls: 2,
            reported_model_calls: 2,
          },
        },
        raw: {
          payload: {
            token_usage: {
              ...tokenUsage,
              model_calls: 2,
              reported_model_calls: 2,
            },
          },
        },
      },
    ],
    assistantMessages: [],
  }) === null,
  "旧版累计的多模型请求统计不应冒充最后一次请求统计",
);

assert(
  conversationTokenUsage({
    ...traceConversation,
    events: [],
  }) === null,
  "旧回复没有 token_usage 时不应伪造零值",
);

const modelEvents: TraceEvent[] = ["big-pickle", "openrouter/free"].map(
  (model, index) => ({
    event_id: `evt_model_${index}`,
    part_id: null,
    session_id: "ses_usage",
    thread_id: "thr_00000000700070008000000000000001",
    job_id: "job_usage",
    type: "llm_request",
    timestamp: `2026-07-13T00:00:0${index}.000Z`,
    payload: { model },
    raw: { payload: { model } },
  }),
);
const modelUsage = conversationModelUsage({
  ...traceConversation,
  events: modelEvents,
});
assert(modelUsage?.finalModelId === "openrouter/free", "应显示最终响应模型");
test("较早的无效模型 ID 仍须报错，即使后续记录了有效模型", () => {
  expect(() =>
    conversationModelUsage({
      ...traceConversation,
      events: [
        {
          ...modelEvents[0],
          payload: { model: " " },
          raw: { payload: { model: " " } },
        },
        modelEvents[1],
      ],
    }),
  ).toThrow(TypeError);
});
assert(
  conversationModelUsage({ ...traceConversation, events: [] }) === null,
  "没有模型调用记录时不应伪造模型 ID",
);
