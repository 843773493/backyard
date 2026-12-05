import type {
  ConversationModelUsage,
  ConversationTokenUsage,
  ConversationView,
} from "../types/frontend";
import { rawTracePayload } from "./traceEvents";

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

export function conversationTokenUsage(
  conversation: ConversationView,
): ConversationTokenUsage | null {
  if (conversation.displayMode === "history") {
    return parseTokenUsage(conversation.lastModelRequest?.usage);
  }
  for (let index = conversation.events.length - 1; index >= 0; index -= 1) {
    const event = conversation.events[index];
    if (event.type !== "agent_end") {
      continue;
    }
    const usage = parseTokenUsage(rawTracePayload(event).token_usage);
    if (usage) {
      return usage;
    }
  }

  return null;
}

export function conversationModelUsage(
  conversation: ConversationView,
): ConversationModelUsage | null {
  if (conversation.displayMode === "history") {
    const finalModelId = conversation.lastModelRequest?.model;
    return finalModelId ? { finalModelId } : null;
  }
  let finalModelId: string | null = null;
  for (const event of conversation.events) {
    if (event.type !== "llm_request") {
      continue;
    }
    const modelId = rawTracePayload(event).model;
    if (typeof modelId !== "string" || modelId.trim().length === 0) {
      throw new TypeError("llm_request.model 必须是非空字符串");
    }
    finalModelId = modelId.trim();
  }
  if (!finalModelId) {
    return null;
  }
  return {
    finalModelId,
  };
}
