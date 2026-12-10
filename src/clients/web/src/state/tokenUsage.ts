import type {
  ConversationModelUsage,
  ConversationTokenUsage,
  ConversationView,
} from "../types/frontend";
import { stringValue } from "./messageStream/state";

function nonNegativeInteger(
  value: unknown,
  fieldName: string,
): number {
  if (!Number.isInteger(value) || (value as number) < 0) {
    throw new TypeError(`token_usage.${fieldName} 必须是非负整数`);
  }
  return value as number;
}

function parseTokenUsage(value: unknown): ConversationTokenUsage | null {
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== "object" || Array.isArray(value)) {
    throw new TypeError("token_usage 必须是对象");
  }

  const usage = value as Record<string, unknown>;
  const reportedModelCalls = nonNegativeInteger(
    usage.reported_model_calls,
    "reported_model_calls",
  );
  if (reportedModelCalls === 0) {
    return null;
  }
  const modelCalls = nonNegativeInteger(usage.model_calls, "model_calls");
  if (modelCalls !== 1 || reportedModelCalls !== 1) {
    // 旧版本写入的是多次模型请求的累计值，无法可靠还原最后一次请求，故不展示。
    return null;
  }
  const rawCacheRead = usage.cache_read_input_tokens;
  return {
    inputTokens: nonNegativeInteger(usage.input_tokens, "input_tokens"),
    outputTokens: nonNegativeInteger(usage.output_tokens, "output_tokens"),
    totalTokens: nonNegativeInteger(usage.total_tokens, "total_tokens"),
    cacheReadInputTokens: rawCacheRead === null || rawCacheRead === undefined
      ? null
      : nonNegativeInteger(rawCacheRead, "cache_read_input_tokens"),
    modelCalls,
    reportedModelCalls,
  };
}

export type ModelRequestTarget = { sessionId: string; threadId: string; modelCallId: string };

type RequestUsage = {
  tokenUsage: ConversationTokenUsage | null;
  modelUsage: ConversationModelUsage | null;
  outcome?: string;
  target?: ModelRequestTarget;
};

export type ConversationRequestUsage = RequestUsage & { first?: RequestUsage; settled: boolean };

function requestUsage(
  usage: unknown, model: unknown, outcome: unknown,
  sessionId?: string | null, threadId?: string | null, modelCallId?: unknown,
): RequestUsage {
  const id = stringValue(modelCallId);
  const modelName = stringValue(model);
  return {
    tokenUsage: parseTokenUsage(usage),
    modelUsage: modelName ? { finalModelId: modelName } : null,
    outcome: stringValue(outcome) ?? undefined,
    target: id && sessionId && threadId ? { sessionId, threadId, modelCallId: id } : undefined,
  };
}

export function conversationRequestUsage(conversation: ConversationView): ConversationRequestUsage | undefined {
  const settled = !conversation.pending && (conversation.status === "done" || conversation.status === "error");
  const { firstModelRequest, lastModelRequest, messageStream } = conversation;
  const fromHistory = (record: NonNullable<typeof lastModelRequest>) => requestUsage(
    record.usage, record.model, record.outcome, record.session_id, record.thread_id, record.model_call_id,
  );
  const fromStream = (record: Record<string, unknown>) => requestUsage(
    record.usage, record.model, record.outcome ?? record.status,
    conversation.sessionId, conversation.threadId, record.model_call_id,
  );
  if (settled && lastModelRequest && conversation.displayMode === "history") {
    return { ...fromHistory(lastModelRequest), first: firstModelRequest ? fromHistory(firstModelRequest) : undefined, settled };
  }
  const current = messageStream?.currentModelCallId && messageStream.modelCalls?.[messageStream.currentModelCallId];
  if (current) {
    const first = settled ? Object.values(messageStream.modelCalls ?? {}).find(call => call.attempt === 1) : undefined;
    const earliest = firstModelRequest && firstModelRequest.model_call_id !== first?.model_call_id
      ? fromHistory(firstModelRequest) : first ? fromStream(first) : undefined;
    return { ...fromStream(current), first: earliest, settled };
  }
  if (lastModelRequest) {
    return { ...fromHistory(lastModelRequest), first: firstModelRequest ? fromHistory(firstModelRequest) : undefined, settled };
  }
  return undefined;
}
