import type { TurnHistoryPage } from "../../types/protocol";
import type { InternalExecutionHistory, TurnResponseItem } from "../../types/backend";
import { compareInternalResponseItems, mergeCanonicalItem } from "../timeline/responseItems";
import { keepActivityWindow, type ActivityPageDirection, mergeHistoryGaps, readableHistoryParts, retainedGroupStats, type ActivityOutline } from "./turnBodyRetention";

export type InternalExecutionRecord = Omit<InternalExecutionHistory, "response_items"> & {
  sourceViewId?: string; sourceViewRevision?: number;
  activityOutline?: ActivityOutline;
  response_items: TurnResponseItem[];
};
export function retainExecutionWindow(execution: InternalExecutionRecord, page: TurnHistoryPage, direction: ActivityPageDirection,
  incoming: InternalExecutionHistory): InternalExecutionRecord {
  const window = keepActivityWindow(execution.activityOutline, page, direction, incoming, execution.response_items);
  return { ...execution, ...window, groups: retainedGroupStats(window.response_items, execution.groups, incoming.groups) };
}

export interface ExecutionItemReference { executionId: string; itemId: string }

/** 所有历史窗口沿相同 canonical identity 合并，不复制另一份执行正文。 */
export function mergeInternalExecutions(previous: readonly InternalExecutionRecord[], incoming: readonly InternalExecutionHistory[], binding?: {source_view_id?: string | null; source_view_revision?: number | null}): InternalExecutionRecord[] {
  const internalExecutions = new Map(
    previous.map((execution) => [execution.execution_id, execution]),
  );
  for (const execution of incoming) {
    const previous = internalExecutions.get(execution.execution_id);
    const sameBinding = previous?.sourceViewId === binding?.source_view_id
      && previous?.sourceViewRevision === binding?.source_view_revision;
    const responseItems = new Map(
      (sameBinding ? previous?.response_items ?? [] : []).map((part) => [part.id, part]),
    );
    for (const part of execution.response_items) {
      const previousPart = responseItems.get(part.id);
      if (
        previousPart !== undefined
        && (
          previousPart.source.item_id !== part.source.item_id
          || previousPart.source.item_sequence !== part.source.item_sequence
          || previousPart.source.logical_item_ordinal
            !== part.source.logical_item_ordinal
        )
      ) {
        throw new Error(
          `history projection integrity: 同一 response part 的 canonical 坐标冲突: ${part.id}`,
        );
      }
      responseItems.set(part.id, mergeCanonicalItem(previousPart, part));
    }
    const orderedResponseItems = [...responseItems.values()];
    orderedResponseItems.sort(compareInternalResponseItems);
    const history_gaps = mergeHistoryGaps(sameBinding ? previous?.history_gaps : undefined, execution);
    const parts = readableHistoryParts(orderedResponseItems, history_gaps);
    internalExecutions.set(execution.execution_id, {
      ...execution,
      groups: retainedGroupStats(parts, sameBinding ? previous?.groups : undefined, execution.groups),
      sourceViewId: binding?.source_view_id ?? previous?.sourceViewId,
      sourceViewRevision: binding?.source_view_revision ?? previous?.sourceViewRevision,
      ...(previous?.activityOutline && previous.sourceViewId === binding?.source_view_id && previous.sourceViewRevision === binding?.source_view_revision ? {activityOutline: previous.activityOutline} : {}),
      history_gaps,
      response_items: parts,
    });
  }
  return [...internalExecutions.values()];
}
