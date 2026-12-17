import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import type { ConversationModelUsage, ConversationTokenUsage } from "../../../types/frontend";
import type { ConversationRequestUsage } from "../../../state/tokenUsage";

export interface ResponseUsageProps {
  tokenUsage: ConversationTokenUsage | null;
  modelUsage: ConversationModelUsage | null;
  settled?: boolean;
  outcome?: ConversationRequestUsage["outcome"];
  first?: ConversationRequestUsage["first"];
  target?: ConversationRequestUsage["target"];
}

function formatCompactTokens(tokens: number): string {
  const rounded = Number(tokens.toPrecision(3));
  const [scale, suffix] = rounded >= 1_000_000 ? [1_000_000, "M"] : rounded >= 1_000 ? [1_000, "k"] : [1, ""];
  return formatNumber(rounded / scale, { maximumSignificantDigits: 3, useGrouping: false }) + suffix;
}

function requestState({ outcome, tokenUsage, settled }: ResponseUsageProps): string | undefined {
  switch (outcome) {
    case "running": return !settled && !tokenUsage ? t("chat.request.running") : undefined;
    case "accepted":
    case "success":
    case "completed":
    case "completed_empty": return t("chat.request.completed");
    case "cancelled":
    case "timeout":
    case "user_interrupt":
    case "interrupted": return t("chat.request.interrupted");
    case "failed":
    case "upstream_error":
    case "validation_failed":
    case "execution_lost": return t("chat.request.failed");
    case "unknown":
    case "outcome_unknown": return settled ? t("chat.request.unknown") : undefined;
    default: return undefined;
  }
}

function cacheHitRate(input: number, cached: number): string | null {
  return input > 0 ? formatNumber(cached / input, { style: "percent", maximumFractionDigits: 1 }) : null;
}

export function requestCacheDetails(input: number, cached: number | null): string {
  if (cached === null) return t("chat.actions.noCacheReport");
  const rate = cacheHitRate(input, cached);
  return rate ? t("chat.request.cacheDetails", rate, formatNumber(cached), formatNumber(input))
    : t("chat.actions.cache", formatNumber(cached));
}

export function responseUsageDetails(usage: ResponseUsageProps): string {
  const { tokenUsage, modelUsage, settled, first, target } = usage;
  const compare = settled && first && first.target?.modelCallId !== target?.modelCallId;
  const lastCache = requestCacheDetails(tokenUsage?.inputTokens ?? 0, tokenUsage?.cacheReadInputTokens ?? null);
  return [
    t(settled === false ? "chat.request.liveScope" : "chat.actions.usageScope"),
    modelUsage ? t(settled === false ? "chat.request.liveModel" : "chat.actions.model", modelUsage.finalModelId) : null,
    requestState(usage),
    ...(compare ? [
      t("chat.request.firstCache", requestCacheDetails(first.tokenUsage?.inputTokens ?? 0, first.tokenUsage?.cacheReadInputTokens ?? null)),
      t("chat.request.lastCache", lastCache),
    ] : tokenUsage || settled ? [lastCache] : []),
    ...(tokenUsage
    ? [
        t("chat.actions.total", formatNumber(tokenUsage.totalTokens)),
        t("chat.actions.input", formatNumber(tokenUsage.inputTokens)),
        t("chat.actions.output", formatNumber(tokenUsage.outputTokens)),
        t("chat.actions.calls", tokenUsage.reportedModelCalls, tokenUsage.modelCalls),
      ]
    : [t(settled === false ? "chat.request.usagePending" : "chat.actions.usageUnknown")]),
    t("chat.actions.costUnknown"),
  ].filter(Boolean).join("\n");
}

export default function ResponseUsage(usage: ResponseUsageProps): React.ReactNode {
  const { tokenUsage, modelUsage } = usage;
  const state = requestState(usage);
  if (!tokenUsage && !modelUsage && !state) return null;
  const rate = tokenUsage && tokenUsage.cacheReadInputTokens !== null
    ? cacheHitRate(tokenUsage.inputTokens, tokenUsage.cacheReadInputTokens) : null;
  return (
    <span className="chat-response-token-usage" aria-label={responseUsageDetails(usage)}>
      {state ? <span className="chat-usage-state">{state}</span> : null}
      {tokenUsage ?
        <span className="chat-usage-total">{t("chat.actions.tokensBadge", formatCompactTokens(tokenUsage.totalTokens))}</span> : null}
      {rate !== null ?
        <span className="chat-usage-cache">{t("chat.actions.cacheBadge", rate)}</span> : null}
      {modelUsage ? <span className="chat-usage-model">{t("chat.actions.modelBadge", modelUsage.finalModelId)}</span> : null}
    </span>
  );
}
