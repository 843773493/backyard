import { t } from "../../../../shared/core/i18n/index.js";
import type { ConversationView } from "../../types/frontend";
import type { TimelineItem } from "./timelineTypes";
import { responseItemsToTimelineItems } from "./responseItems";

export type ToolTimelineItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;
export type WorkItem = Extract<TimelineItem, { kind: "aggregated_text" }> | Extract<TimelineItem, { kind: "aggregated_tool" }>;
export type SupplementalInput = NonNullable<ConversationView["supplementalInputs"]>[number];
export type RenderGroup = { kind: "work"; id: string; items: WorkItem[] }
  | { kind: "response"; id: string; item: TimelineItem }
  | { kind: "supplemental"; id: string; input: SupplementalInput };
export type TurnBoundaryStatus = { kind: string; icon: string; title: string; detail?: string; role?: "alert" };

export function turnBoundaryStatus(conversation: ConversationView): TurnBoundaryStatus | null {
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

/** 流式正文尚未拥有 canonical 序号，按后端冻结的接收边界对齐原模型调用。 */
export function buildRenderGroups(items: TimelineItem[], conversation?: ConversationView): RenderGroup[] {
  const insertions = new Map<number, SupplementalInput[]>();
  const calls = conversation?.messageStream?.modelCalls;
  const inputs = [...(conversation?.supplementalInputs ?? [])].sort((a, b) =>
    (a.logical_item_ordinal ?? Infinity) - (b.logical_item_ordinal ?? Infinity)
      || a.created_at.localeCompare(b.created_at));
  for (const input of inputs) {
    const { after_model_call_id: after, model_call_id: appliedCall, execution_id: executionId } = input.steer ?? {};
    const afterAttempt = after ? calls?.[after]?.attempt : 0;
    let position = 0;
    for (const [index, item] of items.entries()) {
      const part = item.responseSources?.[0]?.source;
      const notice = item.kind === "context_event" ? item.position : undefined;
      const model = notice?.context_model_call_id ?? part?.model_call_id;
      const ordinal = notice?.context_anchor_ordinal ?? part?.logical_item_ordinal;
      const attempt = model ? calls?.[model]?.attempt : undefined;
      if (model && model !== after && model === appliedCall) continue;
      const beforeInput = model && after === model
        || (ordinal != null && input.logical_item_ordinal != null && ordinal < input.logical_item_ordinal)
        || (ordinal == null && executionId === conversation?.executionId
          && typeof afterAttempt === "number" && typeof attempt === "number" && attempt <= afterAttempt);
      if (beforeInput) position = index + 1;
    }
    const here = insertions.get(position) ?? [];
    here.push(input);
    insertions.set(position, here);
  }
  const groups: RenderGroup[] = [];
  const startedWorkGroups = new Set<string>();
  for (let index = 0; index <= items.length; index += 1) {
    for (const input of insertions.get(index) ?? []) {
      groups.push({ kind: "supplemental", id: input.supplement_item_id, input });
    }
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
