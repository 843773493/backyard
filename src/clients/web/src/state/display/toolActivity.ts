import type { ProgramCallEvidence } from "@backyard/protocol/json/workspace/v2/public";
import type { MessageStreamActivity } from "../messageStream/types";
import { toolUiFromValue } from "../messageStream";
import type { ConversationView } from "../../types/frontend";
import { formatNumber, getLocale, hasMessage, t } from "../../../../shared/core/i18n/index.js";
import type { ToolUi, ProgramSummary } from "@backyard/protocol/json/common/v1/tool_ui";
import type { WorkItem } from "../timeline/chatResponseGroups";

function knownCategory(category?: string): string {
  return category && hasMessage("chat.running." + category) ? category : "tool";
}

export function activityName(category?: string): string {
  return t(`chat.action.${knownCategory(category)}`);
}

export function actionLabel(ui?: ToolUi | null, name?: string, running = false): string {
  const activity = ui?.activity;
  const category = activity?.category && knownCategory(activity.category);
  const label = running ? activity?.running?.[getLocale()] ?? (category ? t(`chat.running.${category}`) : t("chat.process.toolRunning"))
    : activityName(category);
  const target = activity?.target ?? (!category && !activity?.running?.[getLocale()] || category === "tool" ? name : undefined);
  return target ? label + " · " + target : label;
}

function stateCounts(states: Record<string, number>, children: boolean): string[] {
  const issues: string[] = [];
  for (const state of ["failed", "partial", "cancelled", "not_started", "unknown"]) {
    const count = states[state];
    if (count) issues.push(t((children ? "chat.child." : "chat.issue.") + state, count));
  }
  return issues;
}

export function toolIssue(item: Extract<WorkItem, { kind: "aggregated_tool" }>) {
  if (item.outcomeUnknown) return "unknown";
  if (item.incomplete) return "cancelled";
  if (!item.failed) return undefined;
  const states = item.ui?.program?.states;
  if (states?.unknown) return "unknown";
  return states?.succeeded || states?.partial ? "partial" : "failed";
}

export function programLabel(program: ProgramSummary): string {
  const { states } = program;
  return [t("chat.action.children", Object.values(states).reduce((a,b) => a+b, 0)),
    ...stateCounts(states, true)].join(" · ");
}

/** 调用和结果已经按原身份配对。子项不占顶层工具次数，全部父行归并后才截取前三类。 */
export function groupSummary(items: readonly WorkItem[]) {
  const buckets = new Map<string, number>();
  const parents: Record<string, number> = {};
  const children: Record<string, number> = {};
  const add = (category: string, count: number) => buckets.set(category, (buckets.get(category) ?? 0) + count);
  for (const item of items) {
    if (item.kind !== "aggregated_tool") continue;
    const ui = item.ui;
    const issue = toolIssue(item);
    if (issue) parents[issue] = (parents[issue] ?? 0) + 1;
    if (ui?.program) {
      for (const [state, count] of Object.entries(ui.program.states)) children[state] = (children[state] ?? 0) + count;
      for (const entry of [...ui.program.categories].sort((a,b) => a.first-b.first)) add(knownCategory(entry.category), entry.count);
    } else if (!issue && item.succeeded) {
      add(knownCategory(ui?.activity?.category), 1);
    }
  }
  const names = [...buckets].sort((a,b) => b[1]-a[1]).slice(0,3).map(([key]) => activityName(key));
  const work = names.length ? t("chat.action.done", names.join(t("chat.nameSeparator"))) +
    (buckets.size > 3 ? t("chat.action.more") : "") : "";
  const issues = [...stateCounts(parents, false), ...stateCounts(children, true)];
  return { children: Object.values(children).reduce((a,b) => a+b, 0), text: [work, ...issues].filter(Boolean).join(" · ") };
}

export type ProgramRow = Pick<ProgramCallEvidence, "sequence" | "tool_name" | "target" | "status" | "elapsed_ms" | "unavailable" | "ui">;

export function liveProgramRows(activities?: readonly MessageStreamActivity[], attempt?: string): ProgramRow[] {
  const rows = new Map<number, ProgramRow>();
  if (attempt) for (const activity of activities ?? []) {
    const detail = activity.detail;
    if (activity.kind === "program.call" && detail?.attempt === attempt && typeof detail.sequence === "number"
      && typeof detail.tool_name === "string" && typeof detail.state === "string") {
      rows.set(detail.sequence, {sequence: detail.sequence, tool_name: detail.tool_name, status: detail.state, ui: toolUiFromValue(detail.ui)});
    }
  }
  return [...rows.values()].sort((a,b) => a.sequence - b.sequence);
}

/** 历史覆盖只补未计入的逻辑成员，编排子调用按原 attempt 独立统计。 */
export function activityGroupSummary(items: readonly WorkItem[],
  counts: NonNullable<ConversationView["activityStats"]>["counts"],
  activities: readonly MessageStreamActivity[] | undefined, showThinkingCount: boolean, partial: boolean) {
  const pending = counts ? items.filter(item => !item.responseSources?.some(part =>
    part.source.activity_group_item_id && part.source.item_id)) : items;
  const pendingThinking = pending.filter(item => item.kind === "aggregated_text").length;
  const thinking = (counts?.reasoning_count ?? 0) + pendingThinking;
  const tools = (counts?.tool_count ?? 0) + pending.length - pendingThinking;
  const summary = groupSummary(items);
  const committedChildren = counts ? counts.subcall_count + groupSummary(pending).children : summary.children;
  const childCount = committedChildren + items.reduce((count, item) => {
    if (item.kind !== "aggregated_tool" || !item.active || item.ui?.program) return count;
    const attempt = item.toolAttemptId;
    return count + liveProgramRows(activities, attempt).length;
  }, 0);
  let label = t("chat.process.thinking");
  if (thinking && (counts || showThinkingCount)) {
    label = tools ? t("chat.process.group", formatNumber(thinking), formatNumber(tools))
      : t("chat.process.thinkingCount", formatNumber(thinking));
  } else if (tools) {
    label = t("chat.process.toolCount", formatNumber(tools));
  }
  if (childCount) label += t("chat.action.childCount", childCount);
  const waiting = items.filter(item => item.kind === "aggregated_tool" && item.declared
    && item.responseSources?.[0]?.status === "pending").length;
  if (waiting && !partial) {
    const completed = items.filter(item => item.kind === "aggregated_tool" && item.succeeded).length;
    label += " · " + t("chat.action.waitCounts", formatNumber(completed), formatNumber(waiting));
  }
  if (partial) label += " · " + t("chat.action.partial");
  return { label, tools, text: summary.text };
}
