import type { SessionTurnTimeline, TurnRecord } from "./turnTimeline";
import type { InternalExecutionRecord } from "./internalExecutionHistory";
import { TERMINAL_TURN_STATUSES } from "../conversations/conversationMerge";
import type { TurnActivityStats, TurnHistoryGap, TurnHistoryPage, TurnResponseItem } from "../../types/backend";
import { mergeCanonicalItems } from "../timeline/responseItems";

const bodyEncoder = new TextEncoder();
const bodyBytesByPart = new WeakMap<object, number>();
export type ProcessPart = { item: string; bytes: number; itemId?: string; ordinal?: number };
export type ProcessUsage = ReadonlyMap<string, ReadonlyMap<string, ProcessPart>>;
export type ProcessEviction = ReadonlyMap<string, ReadonlySet<string>>;

function bodyIdentity(view: string, revision: number, itemId: string): string {
  return JSON.stringify([view, revision, itemId]);
}

/** 只计量已确认可读的正文。流式块及尚无 canonical ID 的载体仍由活动投影持有。 */
export function measureProcessBodies(turns: Iterable<TurnRecord | null | undefined>,
  executions: readonly InternalExecutionRecord[]): ProcessUsage {
  const usage = new Map<string, Map<string, ProcessPart>>();
  const measure = (process: string, part: Omit<ProcessPart, "bytes">, id: string, source: object, body: readonly unknown[]) => {
    if (body.every(value => value == null || value === "")) return;
    let measured = usage.get(process);
    if (!measured) usage.set(process, measured = new Map());
    let bytes = bodyBytesByPart.get(source);
    if (bytes === undefined) {
      bytes = bodyEncoder.encode(JSON.stringify(body)).byteLength;
      bodyBytesByPart.set(source, bytes);
    }
    if ((measured.get(id)?.bytes ?? -1) < bytes) measured.set(id, { ...part, bytes });
  };
  const record = (process: string, view: string, revision: number, parts: readonly (TurnResponseItem & { bodyEvicted?: true })[]) => {
    for (const part of parts) {
      const itemId = part.source.item_id;
      if (!itemId || part.bodyEvicted || part.kind === "context_notice") continue;
      const item = bodyIdentity(view, revision, itemId);
      measure(part.final || part.kind === "final_text" ? "fixed" : process,
        { item, itemId, ordinal: part.source.logical_item_ordinal ?? undefined }, part.id, part,
        [part.text, part.content, part.arguments, part.result]);
    }
  };
  for (const turn of turns) {
    if (!turn?.source_view_id || turn.source_view_revision == null) continue;
    const key = `turn:${turn.turn_id}`;
    record(key, turn.source_view_id, turn.source_view_revision, turn.response_items ?? []);
    if (turn.handoffItems) record(key, turn.source_view_id, turn.source_view_revision, turn.handoffItems);
    for (const user of turn.user_messages ?? []) {
      const item = JSON.stringify([turn.source_view_id, turn.source_view_revision, user.supplement_item_id ?? user.message_id]);
      measure("fixed", { item }, user.message_id, user, "content" in user ? [user.content, user.attachments] : [user.preview]);
    }
    if ("items" in turn) for (const event of turn.items ?? []) {
      const item = JSON.stringify([turn.source_view_id, turn.source_view_revision, event.event_id]);
      measure(key, { item }, event.event_id, event, [event]);
    }
  }
  for (const execution of executions) {
    if (!execution.sourceViewId || execution.sourceViewRevision == null) continue;
    record(`execution:${execution.execution_id}`, execution.sourceViewId, execution.sourceViewRevision, execution.response_items);
  }
  return usage;
}

export type ActivityPageDirection = "tail" | "around" | "before" | "after";
type OutlineSlice = { first: number; last: number; before: string | null; after: string | null };
export type ActivityOutline = {
  beforeCursor: string | null;
  afterCursor?: string | null;
  slices?: OutlineSlice[];
};

/** 片段只核销实际重读成功的成员，不能用空页清除范围外的缺口。 */
export function mergeHistoryGaps(current: TurnHistoryGap[] | undefined,
  incoming: Pick<TurnRecord, "response_items" | "history_gaps" | "user_messages" | "root_input_item_id">) {
  if (!current?.length) return incoming.history_gaps;
  const gaps = new Map(current.map(gap => [gap.item_id, gap]));
  for (const part of incoming.response_items ?? []) {
    if (part.kind !== "context_notice" && part.source.item_id && part.projection === "detail") gaps.delete(part.source.item_id);
  }
  for (const user of incoming.user_messages ?? []) {
    const id = user.supplement_item_id ?? incoming.root_input_item_id;
    if (id) gaps.delete(id);
  }
  for (const gap of incoming.history_gaps ?? []) gaps.set(gap.item_id, gap);
  return [...gaps.values()];
}

export function readableHistoryParts(parts: TurnResponseItem[], gaps: TurnHistoryGap[] | undefined) {
  if (!gaps?.length) return parts;
  const missing = new Set(gaps.map(gap => gap.item_id));
  return parts.filter(part => part.kind === "context_notice" || !part.source.item_id || !missing.has(part.source.item_id));
}

/** 只借用新窗口仍明确选中的组，不把旧成员或游标交给新视图的读取逻辑。 */
export function retainVisibleActivity(old: TurnRecord, incoming: TurnRecord) {
  const stats = incoming.activity_stats;
  if ((!old.activityOutline && !old.handoffItems) || incoming.activityOutline || !stats?.groups
    || !old.execution_id || old.execution_id !== incoming.execution_id
    || !old.root_input_item_id || old.root_input_item_id !== incoming.root_input_item_id
    || old.history_gaps?.length || incoming.history_gaps?.length
    || TERMINAL_TURN_STATUSES.has(incoming.status) || TERMINAL_TURN_STATUSES.has(old.status)
    || (stats.item_count ?? 0) < (old.activity_stats?.item_count ?? 0)) return;
  const received = new Set(incoming.response_items?.filter(part => part.projection === "detail").map(part => part.id));
  const retained = (old.handoffItems ?? old.response_items)?.filter(part => {
    const group = part.source.activity_group_item_id;
    return group && stats.groups?.[group] && !received.has(part.id) && !part.bodyEvicted;
  });
  return retained?.length ? retained : undefined;
}

export function mergeTurnFragment(current: TurnRecord, detail: TurnRecord, page: TurnHistoryPage, direction?: ActivityPageDirection) {
  const history_gaps = mergeHistoryGaps(current.history_gaps, detail);
  const response_items = readableHistoryParts(mergeCanonicalItems(current.response_items ?? [], detail.response_items ?? []), history_gaps);
  const window = direction
    ? { ...keepActivityWindow(current.activityOutline, page, direction, detail, response_items), handoffItems: undefined }
    : { response_items, handoffItems: history_gaps?.length ? undefined : current.handoffItems };
  const stats = detail.activity_stats;
  if (!stats?.counts || current.source_view_id !== detail.source_view_id
    || current.source_view_revision !== detail.source_view_revision) return { history_gaps, ...window };
  const groups = retainedGroupStats(window.response_items, current.activity_stats?.groups, stats.groups);
  return { history_gaps, ...window, activity_stats: { ...current.activity_stats, ...stats, groups } };
}

/** 只有当前窗口的可读组首可以解释一份分组统计。 */
export function retainedGroupStats(parts: readonly TurnResponseItem[],
  previous: TurnActivityStats["groups"],
  incoming: TurnActivityStats["groups"]) {
  const groups: NonNullable<typeof incoming> = {};
  for (const part of parts) {
    if (part.kind === "context_notice") continue;
    const key = part.source.activity_group_item_id;
    if (!key) continue;
    const counts = incoming?.[key] ?? previous?.[key];
    if (counts) groups[key] = counts;
  }
  return groups;
}

/** 过程窗口以相邻两页为限，使用保留页自身的双向游标。 */
export function keepActivityWindow<Part extends TurnResponseItem>(
  current: ActivityOutline | undefined, page: TurnHistoryPage, direction: ActivityPageDirection,
  incoming: Pick<TurnRecord, "response_items" | "history_gaps">, combined: Part[],
): { activityOutline: ActivityOutline; response_items: Part[] } {
  const positions = (incoming.response_items ?? []).flatMap(part => part.kind !== "context_notice" && part.source.logical_item_ordinal != null
    ? [part.source.logical_item_ordinal] : []);
  for (const gap of incoming.history_gaps ?? []) if (gap.logical_item_ordinal != null) positions.push(gap.logical_item_ordinal);
  const before = page.before_cursor ?? null, after = page.after_cursor ?? null;
  if (!positions.length) {
    const activityOutline = current
      ? { ...current, ...(direction === "after" ? { afterCursor: after } : { beforeCursor: before }) }
      : { beforeCursor: before, ...(after ? { afterCursor: after } : {}) };
    return { activityOutline, response_items: combined };
  }
  const slice = { first: Math.min(...positions), last: Math.max(...positions), before, after };
  const previous = current?.slices ?? [];
  const slices = direction === "before" ? [slice, ...previous].slice(0, 2)
    : direction === "after" ? [...previous, slice].slice(-2) : [slice];
  const first = slices[0], last = slices[slices.length - 1];
  const discardOutside = direction === "around" || direction === "tail" && before !== null || previous.length >= 2;
  const response_items = !discardOutside ? combined : combined.filter(part => {
    const ordinal = part.source.logical_item_ordinal;
    return part.kind === "context_notice" || part.final || part.kind === "final_text" || ordinal == null
      || first.first <= ordinal && ordinal <= last.last;
  });
  return { activityOutline: { beforeCursor: first.before, afterCursor: last.after, slices }, response_items };
}

/** 这是前端正文占位记录，不是后端摘要；身份、版本和排序坐标仍来自实际读取。 */
function withoutBody(turn: TurnRecord): TurnRecord {
  return {
    turn_id: turn.turn_id, job_id: turn.job_id, session_id: turn.session_id,
    ordinal: turn.ordinal, revision: turn.revision, status: turn.status,
    created_at: turn.created_at, updated_at: turn.updated_at, completed_at: turn.completed_at,
    source_view_id: turn.source_view_id, source_view_revision: turn.source_view_revision,
    root_logical_item_ordinal: turn.root_logical_item_ordinal,
    root_input_item_id: turn.root_input_item_id,
    history_gaps: turn.history_gaps,
    merged_job_ids: turn.merged_job_ids,
    bodyEvicted: true,
  };
}

/** 可视窗口与最近两轮之外只保留定位信息；活动回合不能淘汰。 */
export function compactTurnBodies(timeline: SessionTurnTimeline): SessionTurnTimeline {
  if (!timeline.bodyWindowTurnIds) return timeline;
  const retained = new Set([...timeline.bodyWindowTurnIds, ...timeline.orderedTurnIds.slice(-2)]);
  let turnsById = timeline.turnsById;
  let summaryTurnsById = timeline.summaryTurnsById;
  const evicted = new Set<string>();
  for (const turnId of timeline.orderedTurnIds) {
    const turn = turnsById[turnId];
    if (retained.has(turnId) || !TERMINAL_TURN_STATUSES.has(turn.status)) continue;
    if (turn.bodyEvicted && !summaryTurnsById[turnId]) continue;
    if (turnsById === timeline.turnsById) turnsById = { ...turnsById };
    if (summaryTurnsById === timeline.summaryTurnsById) summaryTurnsById = { ...summaryTurnsById };
    turnsById[turnId] = withoutBody(turn);
    delete summaryTurnsById[turnId];
    evicted.add(turnId);
  }
  const internalExecutions = compactInternalExecutionBodies(timeline.internalExecutions,
    timeline.bodyWindowExecutionItemIds ?? [], new Set(timeline.activeJobs.map(job => job.job_id)));
  const changedExecutions = internalExecutions.some((execution, index) => execution !== timeline.internalExecutions[index]);
  return evicted.size || changedExecutions ? { ...timeline, turnsById, summaryTurnsById,
    internalExecutions: changedExecutions ? internalExecutions : timeline.internalExecutions,
    detailAccessOrder: timeline.detailAccessOrder.filter(id => !evicted.has(id)) } : timeline;
}

/** 过程已由历史 owner 提交时，只回收可从该来源重读的成员。 */
export function releaseTurnProcess<Turn extends TurnRecord>(turn: Turn, processKeys?: ReadonlySet<string>, items?: ProcessEviction): Turn {
  if (!turn.source_view_id || turn.bodyEvicted) return turn;
  const key = `turn:${turn.turn_id}`;
  const parts = turn.response_items ?? [];
  const releaseAll = !items && (!processKeys || processKeys.has(key)) || processKeys?.has(key);
  const selected = items?.get(key);
  if (!releaseAll && !selected) return turn;
  const kept = releaseAll
    ? parts.filter(part => !part.source.item_id || part.kind === "context_notice" || part.final || part.kind === "final_text")
    : evictProcessParts(parts, turn.source_view_id, turn.source_view_revision, selected!);
  const handoffItems = releaseAll || !turn.handoffItems ? undefined
    : evictProcessParts(turn.handoffItems, turn.source_view_id, turn.source_view_revision, selected!);
  if (!releaseAll && kept === parts && handoffItems === turn.handoffItems) return turn;
  if (releaseAll && !turn.handoffItems && !turn.activityOutline && kept.length === parts.length && !turn.thinking_blocks?.length
    && !("assistant_text" in turn && turn.assistant_text?.length)
    && !("items" in turn && turn.items?.length)) return turn;
  return { ...turn, handoffItems, response_items: kept, ...(releaseAll ? { activityOutline: undefined } : {}), thinking_blocks: [],
    ...("assistant_text" in turn ? { assistant_text: [] } : {}), ...("items" in turn ? { items: [] } : {}) };
}

export function releaseExecutionProcesses(executions: readonly InternalExecutionRecord[],
  processKeys?: ReadonlySet<string>, items?: ProcessEviction): InternalExecutionRecord[] {
  return executions.map(execution => {
    const key = `execution:${execution.execution_id}`;
    if (!items && !processKeys || processKeys?.has(key)) return compactInternalExecutionBodies([execution], [], new Set(), false)[0];
    const selected = items?.get(key);
    if (!selected) return execution;
    const response_items = evictProcessParts(execution.response_items, execution.sourceViewId, execution.sourceViewRevision, selected);
    return response_items === execution.response_items ? execution : { ...execution, response_items };
  });
}

export function releaseProcessBodies(timeline: SessionTurnTimeline, processKeys?: ReadonlySet<string>, items?: ProcessEviction): SessionTurnTimeline {
  let turnsById = timeline.turnsById;
  let summaryTurnsById = timeline.summaryTurnsById;
  for (const id of timeline.orderedTurnIds) {
    const current = turnsById[id];
    const next = releaseTurnProcess(current, processKeys, items);
    if (next !== current) {
      if (turnsById === timeline.turnsById) turnsById = { ...turnsById };
      turnsById[id] = next;
    }
    const summary = summaryTurnsById[id];
    if (summary) {
      const nextSummary = releaseTurnProcess(summary, processKeys, items);
      if (nextSummary !== summary) {
        if (summaryTurnsById === timeline.summaryTurnsById) summaryTurnsById = { ...summaryTurnsById };
        summaryTurnsById[id] = nextSummary;
      }
    }
  }
  const internalExecutions = releaseExecutionProcesses(timeline.internalExecutions, processKeys, items);
  const latestTurn = timeline.latestTurn && releaseTurnProcess(timeline.latestTurn, processKeys, items);
  if (turnsById === timeline.turnsById && summaryTurnsById === timeline.summaryTurnsById && latestTurn === timeline.latestTurn
    && internalExecutions.every((execution, index) => execution === timeline.internalExecutions[index])) return timeline;
  return { ...timeline, turnsById, summaryTurnsById, latestTurn, internalExecutions };
}

function evictProcessParts(parts: TurnResponseItem[], view: string | undefined, revision: number | undefined,
  selected: ReadonlySet<string>): TurnResponseItem[] {
  if (!view || revision == null) return parts;
  let changed = false;
  const next = parts.map(part => {
    const id = part.source.item_id;
    if (!id || part.bodyEvicted || part.final || part.kind === "final_text" || part.kind === "context_notice"
      || !selected.has(bodyIdentity(view, revision, id))) return part;
    changed = true;
    return withoutItemPayload(part);
  });
  return changed ? next : parts;
}

function withoutItemPayload(part: TurnResponseItem): TurnResponseItem {
  const { text: _text, content: _content, arguments: _arguments, result: _result, ...metadata } = part;
  return { ...metadata, projection: "summary", bodyEvicted: true };
}

/** item 是无 Turn 执行的正文释放单位；同 execution 的其它 item 不因可见一项而驻留。 */
export function compactInternalExecutionBodies(executions: readonly InternalExecutionRecord[],
  retainedItemIds: readonly string[], activeJobs: ReadonlySet<string> = new Set(),
  retainLiveTail = true): InternalExecutionRecord[] {
  const retainedItems = new Set(retainedItemIds);
  return executions.map(execution => {
    // 合页先于虚拟列表上报新范围。已分页的过程由自己的窗口、共享预算和折叠期限回收。
    if (retainLiveTail && execution.activityOutline) return execution;
    let retained = retainedItems;
    if (retainLiveTail && (execution.status === "unknown" || activeJobs.has(execution.job_id))) {
      // 这里全部是已提交且不可变的 canonical item；活动执行也只保留最近两项，
      // 不让一个仍在执行的 job 把数千个已完成 item 的正文全部钉在内存里。
      const recent: Array<{ id: string; ordinal: number }> = [];
      const visit = (id: string | null | undefined, ordinal: number | null | undefined) => {
        if (!id || ordinal === undefined || ordinal === null || recent.some(item => item.id === id)) return;
        recent.push({ id, ordinal });
        recent.sort((left, right) => right.ordinal - left.ordinal);
        recent.length = Math.min(recent.length, 2);
      };
      for (const part of execution.response_items) if (part.kind !== "context_notice") {
        visit(part.source.item_id, part.source.logical_item_ordinal);
      }
      retained = new Set([...retainedItems, ...recent.map(item => item.id)]);
    }
    let changed = false;
    const response_items = execution.response_items.map(part => {
      // context notice 本来就只有来源 metadata；正文始终由 inspect 按需读取。
      if (part.kind === "context_notice" || part.bodyEvicted || retained.has(part.source.item_id ?? "")
        || !retainLiveTail && (!part.source.item_id || part.final || part.kind === "final_text")) return part;
      changed = true;
      // 只释放正文，结果、终态和来源仍是工具行与阅读定位所需的真实事实。
      return withoutItemPayload(part);
    });
    return changed || execution.activityOutline
      ? { ...execution, activityOutline: undefined, response_items }
      : execution;
  });
}
