import { t } from "../../../../shared/core/i18n/index.js";
import type { ConversationView } from "../../types/frontend";
import { responsePresentation } from "./timelineTypes";
import type { RenderGroup } from "./chatResponseGroups";

import type { LiveActivityItem } from "../messageStream/types";
export type { LiveActivityItem } from "../messageStream/types";

export function activityStatus(item?: LiveActivityItem) {
  switch (item?.status) {
    case "waiting": return t("chat.activity.waiting");
    case "stopping": return t("chat.activity.stopping");
    case "paused": return t("chat.activity.paused");
    case "unknown": return t("chat.activity.connectionUnconfirmed");
  }
}

export function activityItemsForConversation(conversation: ConversationView): LiveActivityItem[] {
  const items: LiveActivityItem[] = conversation.activityItems ?? (conversation.responseItems ?? []).filter(part => part.status === "running"
    && (part.kind === "tool_call" || responsePresentation[part.kind].role === "thinking"))
    .map(part => ({
      id: part.tool_execution?.tool_attempt_id ?? part.id,
      kind: part.kind === "tool_call" ? "tool" as const : "thinking" as const,
      toolName: part.tool_name ?? undefined, ui: part.ui, startedAt: part.tool_execution?.started_at ?? part.started_at,
      elapsed: part.activity_timing, sampleCurrent: false, modelCall: part.source.model_call_id ?? undefined,
      callId: part.tool_call_id ?? undefined, groupId: part.source.activity_group_item_id ?? undefined,
    }));
  const state = conversation.messageStream?.activeState;
  return state ? items.map(item => state.tool_attempt_id === item.id || state.tool_execution_id === item.id
    || state.block_id === item.id ? {...item, status: state.status} : item) : items;
}

/** 原成员坐标优先；只有一个可辨认的 ModelCall 工作组时才能交接页外 draft。 */
export function activityItemForGroup(group: Extract<RenderGroup, {kind: "work"}>,
  groups: RenderGroup[], candidates: LiveActivityItem[]): LiveActivityItem | undefined {
  const belongs = (candidate: LiveActivityItem) => {
    const matching = groups.filter(entry => entry.kind === "work" && entry.items.some(item =>
      item.id === candidate.id || item.responseSources?.some(part => part.id === candidate.id
        || candidate.callId && part.tool_call_id === candidate.callId
          && part.source.model_call_id === candidate.modelCall)));
    if (matching.length) return matching.length === 1 && matching[0] === group;
    if (candidate.modelCall) {
      const byModel = groups.filter(entry => entry.kind === "work" && entry.items.some(item =>
        item.responseSources?.some(part => part.source.model_call_id === candidate.modelCall)));
      if (byModel.length) return byModel.length === 1 && byModel[0] === group;
    }
    return Boolean(candidate.groupId && group.id === `group:${candidate.groupId}`);
  };
  return earliestActivityItem(candidates.filter(belongs));
}

/** 过程与活动组共用同一选择规则，折叠层级不改变当前 Item。 */
export function earliestActivityItem(candidates: LiveActivityItem[]): LiveActivityItem | undefined {
  const tools = candidates.filter(item => item.kind === "tool");
  const active = tools.length ? tools : candidates.filter(item => item.kind === "thinking");
  // 缺真实可比较开始时间时不以发布序号或数组顺序猜选。
  if (!active.length || active.some(item => !item.startedAt || !Number.isFinite(Date.parse(item.startedAt)))) return undefined;
  return active.reduce((first, item) => Date.parse(item.startedAt!) < Date.parse(first.startedAt!) ? item : first);
}
