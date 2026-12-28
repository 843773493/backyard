import { t } from "../../../../shared/core/i18n/index.js";
import type { ConversationView } from "../../types/frontend";
import type { TurnHistoryGap } from "../../types/backend";
import type { TimelineItem } from "./timelineTypes";
import { responseItemsToTimelineItems } from "./responseItems";

export type ToolTimelineItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;
export type WorkItem = Extract<TimelineItem, { kind: "aggregated_text" }> | Extract<TimelineItem, { kind: "aggregated_tool" }>;
export type SupplementalInput = NonNullable<ConversationView["supplementalInputs"]>[number];
export type RenderGroup = { kind: "work"; id: string; items: WorkItem[] }
  | { kind: "response"; id: string; item: TimelineItem }
  | { kind: "history_gap"; id: string; user: boolean }
  | { kind: "supplemental"; id: string; input: SupplementalInput };
export type TurnBoundaryStatus = { kind: string; icon: string; title: string; detail?: string; role?: "alert" };

/** 跟随原工具摘要的调用顺序，避免并发结果在结束或刷新后交换位置。 */
export function readImageItemIds(items: readonly WorkItem[]): string[] {
  const images = new Set<string>();
  for (const item of items) {
    if (item.kind !== "aggregated_tool") continue;
    for (const part of item.responseSources ?? []) {
      const { item_id } = part.source;
      if (part.kind === "tool_result" && part.carrier_type === "image" && part.status === "completed"
          && item_id) images.add(item_id);
    }
  }
  return [...images];
}

export function turnBoundaryStatus(conversation: ConversationView): TurnBoundaryStatus | null {
  if (conversation.turnStatus === "truncated") return { kind: "truncated", icon: "codicon-git-branch", title: t("chat.status.forkTruncated") };
  const historical = conversation.displayMode === "history";
  const stream = conversation.messageStream;
  const interrupted = historical
    ? conversation.responseItems?.some(part => part.partial === true && part.completion_reason === "user_interrupt")
    : stream?.streamStatus === "interrupted";
  if (interrupted) return { kind: "user-interrupted", icon: "codicon-debug-stop", title: t("chat.status.interrupted") };
  if (conversation.turnStatus === "cancelled") return { kind: "cancelled", icon: "codicon-debug-stop", title: t("chat.status.cancelled") };
  // 工具 attempt 的失败留在工具行；整轮状态只取权威终态。
  const failure = historical ? conversation.turnFailure : stream?.failure;
  if (conversation.turnStatus === "timed_out" || failure?.code === "job_timeout") {
    return { kind: "turn-timed-out", icon: "codicon-watch", title: t("chat.status.timedOut"),
      detail: failure?.message ?? t("chat.status.noDetails"), role: "alert" };
  }
  if (conversation.turnStatus !== "failed" && (historical || stream?.streamStatus !== "failed")) return null;
  const title = failure?.code === "execution_lost" ? "chat.status.lost"
    : failure?.code === "tool_dispatch_timeout" ? "chat.status.dispatchTimeout"
      : failure?.code === "execution_cancelled" ? "chat.status.internalCancel" : "chat.status.turnFailed";
  return { kind: "turn-failed", icon: "codicon-error", title: t(title),
    detail: failure?.message ?? t(historical ? "chat.status.noDetails" : "chat.status.noFailureDetail"), role: "alert" };
}

export function responseItemsForConversation(conversation: ConversationView): TimelineItem[] {
  const terminalCancellation = conversation.turnStatus === "cancelled" || conversation.messageStream?.streamStatus === "interrupted";
  return responseItemsToTimelineItems(conversation.responseItems ?? [], {
    terminalFailure: !terminalCancellation && (conversation.turnStatus === "failed" || conversation.turnStatus === "timed_out" || (!conversation.turnStatus && conversation.status === "error")),
    terminalCancellation,
    modelCalls: conversation.messageStream?.modelCalls,
  });
}

/** 只在同一历史范围内合并连续缺口，无法定位的记录共用一条范围提示。 */
export function historyGapRuns(gaps: readonly TurnHistoryGap[]) {
  const sorted = [...gaps].sort((a, b) => (a.logical_item_ordinal ?? -1) - (b.logical_item_ordinal ?? -1));
  return sorted.filter(({logical_item_ordinal: ordinal}, index) => {
    if (!index) return true;
    const previous = sorted[index - 1].logical_item_ordinal;
    return ordinal != null && (previous == null || ordinal > previous + 1);
  });
}

/** 历史按成员坐标，未提交的流式正文按首次采用该输入的模型调用对齐。 */
export function buildRenderGroups(items: TimelineItem[], conversation?: ConversationView, gaps = conversation?.historyGaps): RenderGroup[] {
  const insertions = new Map<number, RenderGroup[]>();
  const calls = conversation?.messageStream?.modelCalls;
  const inputs = [...(conversation?.supplementalInputs ?? [])].sort((a, b) =>
    (a.logical_item_ordinal ?? Infinity) - (b.logical_item_ordinal ?? Infinity));
  for (const input of inputs) {
    const appliedCall = input.supplement_model_call_id;
    const acceptedAfter = input.steer?.after_model_call_id;
    const appliedAttempt = appliedCall ? calls?.[appliedCall]?.attempt : undefined;
    if (input.logical_item_ordinal == null) continue;
    let position: number | undefined = 0;
    for (const [index, item] of items.entries()) {
      const part = item.responseSources?.[0]?.source;
      const notice = item.kind === "context_event" ? item.position : undefined;
      const model = notice?.context_model_call_id ?? part?.model_call_id;
      const ordinal = notice?.context_anchor_ordinal ?? part?.logical_item_ordinal;
      const attempt = model ? calls?.[model]?.attempt : undefined;
      if (model && model === appliedCall) { position = index; break; }
      if (model && model === acceptedAfter) {
        // 协作输入可能早于已准入工具结果落盘，仍排在该调用完整收尾之后。
        position = index + 1;
      } else if (ordinal != null) {
        if (ordinal >= input.logical_item_ordinal) { position = index; break; }
        position = index + 1;
      } else if (typeof attempt === "number" && typeof appliedAttempt === "number") {
        if (attempt >= appliedAttempt) { position = index; break; }
        position = index + 1;
      } else {
        position = undefined;
      }
    }
    // 暂无可证实的流式位置时等原调用坐标／canonical 投影，不把消息插到轮首。
    if (position === undefined) continue;
    const here = insertions.get(position) ?? [];
    here.push({ kind: "supplemental", id: input.supplement_item_id, input });
    insertions.set(position, here);
  }
  if (gaps?.length) {
    let position = 0;
    for (const gap of historyGapRuns(gaps)) {
      const ordinal = gap.logical_item_ordinal;
      while (ordinal != null && position < items.length) {
        const item = items[position];
        const next = item.kind === "context_event" ? item.position.context_anchor_ordinal
          : item.responseSources?.[0]?.source.logical_item_ordinal;
        if (next == null || next > ordinal) break;
        position++;
      }
      const here = insertions.get(position) ?? [];
      const later = here.findIndex(group => group.kind === "supplemental"
        && (group.input.logical_item_ordinal ?? Infinity) > (ordinal ?? -1));
      here.splice(later < 0 ? here.length : later, 0, {
        kind: "history_gap", id: `gap:${gap.item_id}`, user: gap.item_id === conversation?.rootInputItemId,
      });
      insertions.set(position, here);
    }
  }
  const groups: RenderGroup[] = [];
  const startedWorkGroups = new Set<string>();
  for (let index = 0; index <= items.length; index += 1) {
    groups.push(...insertions.get(index) ?? []);
    const item = items[index];
    if (!item) break;
    const isWork = item.kind === "aggregated_tool" || (item.kind === "aggregated_text" && item.partKind === "reasoning");
    if (!isWork) { groups.push({ kind: "response", id: item.id, item }); continue; }
    const previous = groups[groups.length - 1];
    const source = item.responseSources?.[0]?.source;
    const group = source?.activity_group_item_id;
    if (previous?.kind === "work" && (!group || previous.items[0].responseSources?.[0]?.source.activity_group_item_id === group)) {
      previous.items.push(item);
    } else {
      // 同一历史工作组可以被补充消息分隔；后段以自己的首个 Item 定位。
      const id = group && !startedWorkGroups.has(group) ? `group:${group}` : `work-${item.id}`;
      if (group) startedWorkGroups.add(group);
      groups.push({ kind: "work", id, items: [item] });
    }
  }
  return groups;
}
