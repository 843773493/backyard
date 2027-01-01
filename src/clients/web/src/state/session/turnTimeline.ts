import { mergeCanonicalItem } from "../timeline/responseItems";
import type {
  SessionTurnBootstrap,
  TurnDetail,
  TurnDetailBatch,
  TurnHistoryPage,
  TurnJobSummary,
  TurnPage,
  TurnSummary,
  TurnResponseItem,
} from "../../types/backend";
import { mergeInternalExecutions, retainExecutionWindow, type InternalExecutionRecord } from "./internalExecutionHistory";
import { compactTurnBodies, retainVisibleActivity, mergeHistoryGaps, mergeTurnFragment, readableHistoryParts, type ActivityOutline, type ActivityPageDirection } from "./turnBodyRetention";

export type TurnRecord = (TurnSummary | TurnDetail) & { bodyEvicted?: true; activityOutline?: ActivityOutline; handoffItems?: TurnResponseItem[] };
export type TurnTimelinePhase = "idle" | "bootstrapping" | "ready" | "error";
export type TurnProjectionState = NonNullable<
  SessionTurnBootstrap["projection_state"]
>;
export type TurnProjectionEpochDecision = "apply" | "discard_older" | "refresh_bootstrap";

export interface SessionTurnTimeline {
  /** 浏览器镜像只能展示；首次权威历史页替换它后才允许订阅实时状态。 */
  restoredFromCache?: true;
  scopeKey: string;
  threadId: string | null;
  historyViewRevision: number | null;
  generation: number;
  phase: TurnTimelinePhase;
  orderedTurnIds: string[];
  turnsById: Record<string, TurnRecord>;
  /** 后端原样返回的摘要投影，用于淘汰已展开详情，禁止前端自行重建摘要。 */
  summaryTurnsById: Record<string, TurnSummary>;
  /** Turn 之外的 internal execution 展示记录；仅由独立 history DTO 提供。 */
  internalExecutions: InternalExecutionRecord[];
  detailAccessOrder: string[];
  /** 当前挂载范围及邻近回合，属于展示态，不是后端历史窗口或分页游标。 */
  bodyWindowTurnIds?: string[];
  bodyWindowExecutionItemIds?: string[];
  activeJobs: TurnJobSummary[];
  latestTurn?: TurnRecord;
  beforeCursor: string | null;
  afterCursor: string | null;
  hasBefore: boolean;
  hasAfter: boolean;
  loadingBefore: boolean;
  loadingAfter: boolean;
  eventCursor: string | null;
  projectionEpoch: number | null;
  projectionState: TurnProjectionState;
  loadingDetailIds: string[];
  invalidatedTurnIds: string[];
  mergedTurnIds: string[];
  error: string | null;
  recoveryError: string | null;
}

const TURN_TIMELINE_CACHE_LIMIT = 64;
const TURN_DETAIL_CACHE_MAX_COUNT = 8;
const TURN_DETAIL_CACHE_MAX_PROJECTION_UNITS = 1_000_000;

export function createSessionTurnTimeline(
  scopeKey: string,
  generation = 0,
): SessionTurnTimeline {
  return {
    scopeKey,
    threadId: null,
    historyViewRevision: null,
    generation,
    phase: "idle",
    orderedTurnIds: [],
    turnsById: {},
    summaryTurnsById: {},
    internalExecutions: [],
    detailAccessOrder: [],
    activeJobs: [],
    beforeCursor: null,
    afterCursor: null,
    hasBefore: false,
    hasAfter: false,
    loadingBefore: false,
    loadingAfter: false,
    eventCursor: null,
    projectionEpoch: null,
    projectionState: "ready",
    loadingDetailIds: [],
    invalidatedTurnIds: [],
    mergedTurnIds: [],
    error: null,
    recoveryError: null,
  };
}

export function isTurnDetail(turn: TurnRecord): turn is TurnDetail {
  return turn.items_view === "full"
    || "items" in turn
    || (turn.items_view !== "summary" && "final_response" in turn);
}

function sortedTurnIds(turnsById: Record<string, TurnRecord>): string[] {
  return Object.values(turnsById)
    .sort(compareTurnOrder)
    .map((turn) => turn.turn_id);
}

function compareTurnOrder(left: TurnRecord, right: TurnRecord): number {
  return left.ordinal - right.ordinal
    || left.created_at.localeCompare(right.created_at)
    || left.turn_id.localeCompare(right.turn_id);
}

function sameTurnOrderingKey(
  left: TurnRecord | undefined,
  right: TurnRecord | undefined,
): boolean {
  return left !== undefined
    && right !== undefined
    && left.ordinal === right.ordinal
    && left.created_at === right.created_at
    && left.turn_id === right.turn_id;
}

function jsonValuesEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return Array.isArray(left)
      && Array.isArray(right)
      && left.length === right.length
      && left.every((value, index) => jsonValuesEqual(value, right[index]));
  }
  if (
    left === null
    || right === null
    || typeof left !== "object"
    || typeof right !== "object"
  ) {
    return false;
  }
  const leftRecord = left as Record<string, unknown>;
  const rightRecord = right as Record<string, unknown>;
  const leftKeys = Object.keys(leftRecord);
  const rightKeys = Object.keys(rightRecord);
  return leftKeys.length === rightKeys.length
    && leftKeys.every((key) =>
      Object.prototype.hasOwnProperty.call(rightRecord, key)
      && jsonValuesEqual(leftRecord[key], rightRecord[key])
    );
}

type TurnDetailItem = NonNullable<TurnDetail["items"]>[number];

function projectionRecord(turn: TurnRecord): Record<string, unknown> {
  return turn as unknown as Record<string, unknown>;
}

function isEmptyProjectionValue(value: unknown): boolean {
  if (value === undefined || value === null) return true;
  if (typeof value === "string") return value.length === 0;
  if (Array.isArray(value)) return value.length === 0;
  if (typeof value === "object") return Object.keys(value).length === 0;
  return false;
}

function projectionRichness(value: unknown): number {
  if (isEmptyProjectionValue(value)) return 0;
  if (typeof value === "string") return value.length;
  if (Array.isArray(value)) {
    return value.reduce(
      (total, item) => total + 1 + projectionRichness(item),
      0,
    );
  }
  if (typeof value === "object" && value !== null) {
    return Object.entries(value).reduce(
      (total, [key, item]) => total + key.length + projectionRichness(item),
      0,
    );
  }
  return 1;
}

/**
 * 同一 revision 可能先后返回摘要投影和详情投影。
 * 空字段不能覆盖已经加载的内容；非空字段取信息量更高的一侧。
 */
function preferProjectionValue<T>(
  current: T | undefined,
  incoming: T | undefined,
): T | undefined {
  if (isEmptyProjectionValue(incoming)) return current;
  if (isEmptyProjectionValue(current)) return incoming;
  return projectionRichness(incoming) >= projectionRichness(current)
    ? incoming
    : current;
}

function mergeTurnItems(
  current: TurnDetailItem[] | undefined,
  incoming: TurnDetailItem[] | undefined,
): TurnDetailItem[] | undefined {
  if (!current?.length) return incoming;
  if (!incoming?.length) return current;

  // 初始投影会用 tool_summary 生成没有 raw/content 的占位事件；详情请求
  // 返回真实 tool_call/tool_result 后，不能把两套事件同时交给 React。
  // 否则同一个 id 会在 过程活动组 中出现两次，并触发重复 key。
  const isSummaryPlaceholder = (item: TurnDetailItem): boolean =>
    item.event_id.includes(":tool_summary:");
  const isMaterialized = (item: TurnDetailItem): boolean =>
    Object.keys(item.raw ?? {}).length > 0 || Boolean(item.content);
  const itemKey = (item: TurnDetailItem): string =>
    `${item.part_id ?? item.event_id}:${item.type}`;
  const materializedPartIds = new Set(
    incoming
      .filter(isMaterialized)
      .map(itemKey),
  );
  const currentItems = current.filter((item) =>
    !isSummaryPlaceholder(item) || !materializedPartIds.has(itemKey(item)),
  );
  const currentPartIds = new Set(
    currentItems
      .map(itemKey),
  );
  const incomingItems = incoming.filter((item) =>
    !isSummaryPlaceholder(item) || !currentPartIds.has(itemKey(item)),
  );

  const merged = new Map<string, TurnDetailItem>();
  for (const item of currentItems) {
    merged.set(itemKey(item), item);
  }
  for (const item of incomingItems) {
    const previous = merged.get(itemKey(item));
    if (!previous) {
      merged.set(itemKey(item), item);
      continue;
    }
    merged.set(
      itemKey(item),
      projectionRichness(item) >= projectionRichness(previous)
        ? item
        : previous,
    );
  }
  return [...merged.values()];
}

/** 同绑定保留已读正文；定点补读保持原顺序，完整新集合沿后端顺序替换。 */
function mergeResponseItems(
  current: readonly TurnResponseItem[] | undefined,
  incoming: readonly TurnResponseItem[] | undefined,
): TurnResponseItem[] | undefined {
  if (!incoming?.length) return current ? [...current] : incoming ? [] : undefined;
  const previous = new Map(current?.map(part => [part.id, part]));
  const merged = incoming.map(part => mergeCanonicalItem(previous.get(part.id), part));
  if (!current || !incoming.every(part => previous.has(part.id))) return merged;
  const updated = new Map(merged.map(part => [part.id, part]));
  return current.map(part => updated.get(part.id) ?? part);
}

function mergeSameRevisionTurn(
  current: TurnRecord,
  incoming: TurnRecord,
): TurnRecord {
  if (current.bodyEvicted) return incoming;
  const currentRecord = projectionRecord(current);
  const incomingRecord = projectionRecord(incoming);
  const merged = { ...currentRecord, ...incomingRecord };

  const projectionFields = [
    "source_message_ids",
    "merged_job_ids",
    "user_messages",
    "response_preview",
    "assistant_text",
    "thinking_blocks",
    "tool_summary",
    "response_items",
    "final_response",
  ];
  for (const field of projectionFields) {
    if (field === "response_items") {
      const mergedResponseItems = mergeResponseItems(
        current.response_items,
        incoming.response_items,
      );
      if (mergedResponseItems !== undefined) {
        // 元数据页只覆盖本页来源；同一 binding 的常规详情不能撤销已补读的页外标记。
        const ids = new Set(mergedResponseItems.map(part => part.id));
        merged[field] = [...mergedResponseItems, ...(current.response_items ?? [])
          .filter(part => part.kind === "context_notice" && !ids.has(part.id))];
      }
      continue;
    }
    const value = preferProjectionValue(
      currentRecord[field],
      incomingRecord[field],
    );
    if (value !== undefined) {
      merged[field] = value;
    }
  }

  const items = mergeTurnItems(
    currentRecord.items as TurnDetailItem[] | undefined,
    incomingRecord.items as TurnDetailItem[] | undefined,
  );
  if (items !== undefined) {
    merged.items = items;
  }

  if (
    currentRecord.items_view === "full"
    || incomingRecord.items_view === "full"
    || items !== undefined
  ) {
    merged.items_view = "full";
  } else {
    merged.items_view = "summary";
  }

  const mergedRecord = merged as unknown as TurnRecord;
  if (current.history_gaps?.length || incoming.history_gaps?.length) {
    mergedRecord.history_gaps = mergeHistoryGaps(current.history_gaps, incoming);
    if (mergedRecord.response_items) mergedRecord.response_items = readableHistoryParts(mergedRecord.response_items, mergedRecord.history_gaps);
  }
  return jsonValuesEqual(current, mergedRecord) ? current : mergedRecord;
}

function upsertTurnRecord(
  turnsById: Record<string, TurnRecord>,
  incoming: TurnRecord,
): boolean {
  const current = turnsById[incoming.turn_id];
  if (current) {
    // 操作 revision 只约束同一补充回执；历史页的视图水位不能撤销更晚的应用事实。
    const receipts = new Map((current.user_messages ?? []).filter(item => item.steer)
      .map(item => [item.message_id, item.steer!]));
    incoming = { ...incoming, user_messages: incoming.user_messages?.map(item => {
      const known = receipts.get(item.message_id);
      return known && (!item.steer || known.revision > item.steer.revision) ? { ...item, steer: known } : item;
    }) } as TurnRecord;
  }
  if (current && current.source_view_revision > incoming.source_view_revision) {
    return false;
  }
  if (
    current
    && current.source_view_id === incoming.source_view_id
    && current.source_view_revision === incoming.source_view_revision
  ) {
    if (current.revision > incoming.revision) {
      return false;
    }
    if (current.revision === incoming.revision) {
      const merged = mergeSameRevisionTurn(current, incoming);
      if (merged === current) {
        return false;
      }
      turnsById[incoming.turn_id] = merged;
      return true;
    }
  }
  if (current === incoming) {
    return false;
  }
  turnsById[incoming.turn_id] = incoming;
  return true;
}

export function upsertTurn(
  timeline: SessionTurnTimeline,
  incoming: TurnRecord,
): SessionTurnTimeline {
  return upsertTurns(timeline, [incoming]);
}

/**
 * 一次性合并历史页，避免每个 Turn 都重新排序整个 timeline。
 * 历史页通常包含固定锚点窗口，排序和可见 ID 计算只能在批次末尾执行一次。
 */
export function upsertTurns(
  timeline: SessionTurnTimeline,
  incomingTurns: readonly TurnRecord[],
): SessionTurnTimeline {
  if (incomingTurns.length === 0) {
    return timeline;
  }
  const freshTurns = timeline.historyViewRevision === null
    ? incomingTurns
    : incomingTurns.filter((turn) =>
        turn.source_view_revision >= timeline.historyViewRevision!
      );
  const historyViewRevision = timeline.threadId === null || freshTurns.length === 0
    ? timeline.historyViewRevision
    : Math.max(
        timeline.historyViewRevision ?? 0,
        ...freshTurns.map((turn) => turn.source_view_revision),
      );
  const historyRevisionChanged = historyViewRevision !== timeline.historyViewRevision;
  if (freshTurns.length === 0) {
    return historyRevisionChanged
      ? { ...timeline, historyViewRevision }
      : timeline;
  }
  if (
    timeline.mergedTurnIds.length === 0
    && timeline.invalidatedTurnIds.length === 0
    && freshTurns.every((incoming) =>
      !isTurnDetail(incoming)
      && (incoming.merged_job_ids?.length ?? 0) === 0
      && timeline.turnsById[incoming.turn_id] === incoming
      && timeline.summaryTurnsById[incoming.turn_id] === incoming
    )
  ) {
    return historyRevisionChanged
      ? { ...timeline, historyViewRevision }
      : timeline;
  }
  let turnsById = { ...timeline.turnsById };
  let summaryTurnsById = { ...timeline.summaryTurnsById };
  let detailAccessOrder = [...timeline.detailAccessOrder];
  const mergedTurnIds = new Set(timeline.mergedTurnIds);
  let changed = false;
  let orderChanged = false;

  for (const incoming of freshTurns) {
    if (
      mergedTurnIds.has(incoming.turn_id)
      || timeline.invalidatedTurnIds.includes(incoming.turn_id)
    ) {
      continue;
    }
    if (!isTurnDetail(incoming)) {
      const previousSummary = summaryTurnsById[incoming.turn_id];
      const summaryRecords: Record<string, TurnRecord> = {
        ...(previousSummary ? { [incoming.turn_id]: previousSummary } : {}),
      };
      if (upsertTurnRecord(summaryRecords, incoming)) {
        summaryTurnsById[incoming.turn_id] = summaryRecords[incoming.turn_id] as TurnSummary;
        changed = true;
      }
    } else {
      const previousOrder = detailAccessOrder;
      detailAccessOrder = detailAccessOrder.filter((turnId) => turnId !== incoming.turn_id);
      detailAccessOrder.push(incoming.turn_id);
      if (
        previousOrder.length !== detailAccessOrder.length
        || previousOrder.some((turnId, index) => turnId !== detailAccessOrder[index])
      ) {
        changed = true;
      }
    }
    const previousTurn = turnsById[incoming.turn_id];
    if (upsertTurnRecord(turnsById, incoming)) {
      if (!sameTurnOrderingKey(previousTurn, turnsById[incoming.turn_id])) {
        orderChanged = true;
      }
      changed = true;
    }
    const acceptedRecord = turnsById[incoming.turn_id];
    const newlyMergedIds = (acceptedRecord.merged_job_ids ?? []).filter(
      (turnId) => turnId
        && turnId !== incoming.turn_id
        && !mergedTurnIds.has(turnId),
    );
    for (const turnId of newlyMergedIds) {
      mergedTurnIds.add(turnId);
      changed = true;
    }
    for (const turnId of newlyMergedIds) {
      if (Object.prototype.hasOwnProperty.call(turnsById, turnId)) {
        delete turnsById[turnId];
        orderChanged = true;
      }
      delete summaryTurnsById[turnId];
      detailAccessOrder = detailAccessOrder.filter((id) => id !== turnId);
    }
  }

  if (!changed) {
    return historyRevisionChanged
      ? { ...timeline, historyViewRevision }
      : timeline;
  }
  return compactTurnDetails({
    ...timeline,
    historyViewRevision,
    turnsById,
    summaryTurnsById,
    detailAccessOrder,
    orderedTurnIds: orderChanged
      ? sortedTurnIds(turnsById)
      : timeline.orderedTurnIds,
    mergedTurnIds: [...mergedTurnIds],
    loadingDetailIds: timeline.loadingDetailIds.filter(
      (turnId) => !mergedTurnIds.has(turnId),
    ),
    invalidatedTurnIds: timeline.invalidatedTurnIds.filter(
      (turnId) => !mergedTurnIds.has(turnId),
    ),
  });
}

function compactTurnDetails(
  timeline: SessionTurnTimeline,
  maxDetailCount = TURN_DETAIL_CACHE_MAX_COUNT,
  maxProjectionUnits = TURN_DETAIL_CACHE_MAX_PROJECTION_UNITS,
): SessionTurnTimeline {
  const detailEntries: { turnId: string; projectionUnits: number }[] = [];
  let totalProjectionUnits = 0;
  for (const turnId of timeline.detailAccessOrder) {
    const detail = timeline.turnsById[turnId];
    if (!isTurnDetail(detail)) continue;
    const projectionUnits = projectionRichness(detail);
    detailEntries.push({ turnId, projectionUnits });
    totalProjectionUnits += projectionUnits;
  }
  let retainedDetailCount = detailEntries.length;
  let turnsById = timeline.turnsById;
  const retainedDetailIds: string[] = [];
  let changed = detailEntries.length !== timeline.detailAccessOrder.length;

  for (const { turnId, projectionUnits } of detailEntries) {
    if (
      retainedDetailCount <= maxDetailCount
      && totalProjectionUnits <= maxProjectionUnits
      || timeline.bodyWindowTurnIds?.includes(turnId)
    ) {
      retainedDetailIds.push(turnId);
      continue;
    }
    const detail = turnsById[turnId];
    const summary = timeline.summaryTurnsById[turnId];
    if (
      !detail
      || !summary
      || !isTurnDetail(detail)
      || summary.revision !== detail.revision
      || summary.source_view_id !== detail.source_view_id
      || summary.source_view_revision !== detail.source_view_revision
    ) {
      retainedDetailIds.push(turnId);
      continue;
    }
    if (turnsById === timeline.turnsById) turnsById = { ...turnsById };
    turnsById[turnId] = detail.history_gaps?.length || summary.history_gaps?.length
      ? { ...summary, history_gaps: detail.history_gaps, response_items: readableHistoryParts(summary.response_items ?? [], detail.history_gaps) }
      : summary;
    totalProjectionUnits -= projectionUnits;
    retainedDetailCount -= 1;
    changed = true;
  }

  if (!changed) return timeline;
  return {
    ...timeline,
    turnsById,
    detailAccessOrder: retainedDetailIds,
  };
}

function replaceProjection(
  timeline: SessionTurnTimeline,
  projectionEpoch: number,
): SessionTurnTimeline {
  if (
    timeline.projectionEpoch === null
    || timeline.projectionEpoch === projectionEpoch
  ) {
    return timeline;
  }
  // bootstrap 只带新代际元数据；恢复镜像仍只读，等权威历史页整体替换正文。
  if (timeline.restoredFromCache) return { ...timeline, projectionEpoch, historyViewRevision: null };
  return {
    ...createSessionTurnTimeline(timeline.scopeKey, timeline.generation),
    phase: timeline.phase,
    projectionEpoch,
  };
}

export function beginTurnBootstrap(
  timeline: SessionTurnTimeline,
  generation: number,
  threadId?: string,
): SessionTurnTimeline {
  // 执行快照可能先于 bootstrap 返回，活动 Turn 的输入页仍须校验请求所属 Thread。
  if (threadId !== undefined && timeline.threadId !== null && timeline.threadId !== threadId) {
    throw new Error("Turn bootstrap 请求的 Thread 与当前时间线不一致");
  }
  return {
    ...timeline,
    threadId: threadId ?? timeline.threadId,
    generation,
    phase: "bootstrapping",
    loadingBefore: false,
    loadingAfter: false,
    loadingDetailIds: [],
    error: null,
    recoveryError: null,
  };
}

export function applyTurnBootstrap(
  timeline: SessionTurnTimeline,
  generation: number,
  bootstrap: SessionTurnBootstrap,
  keepReadingWindow = false,
): SessionTurnTimeline {
  if (timeline.generation !== generation) {
    return timeline;
  }
  if (!bootstrap.thread_id) throw new Error("Turn bootstrap 缺少精确 thread owner");
  if (timeline.threadId !== null && timeline.threadId !== bootstrap.thread_id) {
    throw new Error("Turn bootstrap 的 thread owner 与已有时间线不一致");
  }
  let next = replaceProjection(timeline, bootstrap.projection_epoch);
  const preserveCachedWindow = next === timeline && (
    timeline.orderedTurnIds.length > 0 || timeline.internalExecutions.length > 0
  );
  const preserveBeforeWindow = keepReadingWindow || (preserveCachedWindow
    && (next.beforeCursor !== null || bootstrap.older_cursor === null));
  const projectionState = bootstrap.projection_state ?? "ready";
  next = {
    ...next,
    threadId: bootstrap.thread_id,
    phase: projectionState === "ready" && !next.restoredFromCache ? "ready" : "bootstrapping",
    activeJobs: bootstrap.active_jobs ?? [],
    latestTurn: bootstrap.latest_turn ?? undefined,
    // bootstrap 只描述最新 Turn。重新进入已经加载过的会话时，不能把
    // 用户之前加载出的窗口和 before/after 游标抹掉，否则切回会话会
    // 突然退回尾部，看起来像历史位置丢失。
    beforeCursor: preserveBeforeWindow
      ? next.beforeCursor
      : bootstrap.older_cursor ?? null,
    afterCursor: preserveCachedWindow ? next.afterCursor : null,
    hasBefore: preserveBeforeWindow
      ? next.hasBefore
      : Boolean(bootstrap.older_cursor),
    hasAfter: preserveCachedWindow ? next.hasAfter : false,
    loadingBefore: false,
    loadingAfter: false,
    eventCursor: bootstrap.event_cursor ?? null,
    projectionEpoch: bootstrap.projection_epoch,
    projectionState,
    error: null,
    recoveryError: null,
  };
  return bootstrap.latest_turn && !next.restoredFromCache && !keepReadingWindow
    ? upsertTurn(next, bootstrap.latest_turn) : next;
}

function requireMatchingEpoch(
  timeline: SessionTurnTimeline,
  projectionEpoch: number,
): void {
  if (
    timeline.projectionEpoch !== null
    && timeline.projectionEpoch !== projectionEpoch
  ) {
    throw new Error(
      `Turn 投影 epoch 不一致: 当前 ${timeline.projectionEpoch}，响应 ${projectionEpoch}`,
    );
  }
}

export function applyTurnPage(
  timeline: SessionTurnTimeline,
  page: TurnPage,
): SessionTurnTimeline {
  requireMatchingEpoch(timeline, page.projection_epoch);
  const next = upsertTurns(timeline, page.items);
  return {
    ...next,
    phase: "ready",
    projectionEpoch: page.projection_epoch,
    projectionState: "ready",
    error: null,
  };
}

export function decideTurnProjectionEpoch(
  currentEpoch: number | null,
  responseEpoch: number,
): TurnProjectionEpochDecision {
  if (currentEpoch === null || responseEpoch === currentEpoch) {
    return "apply";
  }
  return responseEpoch < currentEpoch ? "discard_older" : "refresh_bootstrap";
}

export function applyTurnDetails(
  timeline: SessionTurnTimeline,
  batch: TurnDetailBatch,
): SessionTurnTimeline {
  requireMatchingEpoch(timeline, batch.projection_epoch);
  const receivedIds = new Set<string>();
  for (const turn of batch.items) {
    receivedIds.add(turn.turn_id);
  }
  const freshItems = timeline.historyViewRevision === null
    ? batch.items
    : batch.items.filter((turn) =>
        turn.source_view_revision >= timeline.historyViewRevision!
      );
  const freshIds = new Set(freshItems.map((turn) => turn.turn_id));
  // 成功的详情响应证明这些 Turn 仍属于当前投影；允许它们从一次旧的
  // 404/失效标记中复活。先按快照 revision 排除迟到响应，避免旧详情撤销失效标记。
  const revalidatedTimeline = timeline.invalidatedTurnIds.some((turnId) =>
    freshIds.has(turnId)
  )
    ? {
        ...timeline,
        invalidatedTurnIds: timeline.invalidatedTurnIds.filter(
          (turnId) => !freshIds.has(turnId),
        ),
      }
    : timeline;
  const next = upsertTurns(revalidatedTimeline, freshItems);
  return {
    ...next,
    projectionEpoch: batch.projection_epoch,
    loadingDetailIds: next.loadingDetailIds.filter(
      (turnId) => !receivedIds.has(turnId),
    ),
    error: null,
  };
}

function releaseHistoryPageLoading(
  timeline: SessionTurnTimeline,
  direction: "before" | "after" | "around" | "details",
): SessionTurnTimeline {
  if (direction === "details") return timeline;
  const loadingBefore = direction === "after" ? timeline.loadingBefore : false;
  const loadingAfter = direction === "before" ? timeline.loadingAfter : false;
  if (
    loadingBefore === timeline.loadingBefore
    && loadingAfter === timeline.loadingAfter
  ) {
    return timeline;
  }
  return { ...timeline, loadingBefore, loadingAfter };
}

export function applyTurnHistoryPage(
  previous: SessionTurnTimeline,
  page: TurnHistoryPage,
  direction: "before" | "after" | "around" | "details" = "before",
): SessionTurnTimeline {
  requireMatchingEpoch(previous, page.projection_epoch);
  if (previous.restoredFromCache && previous.historyViewRevision !== null
    && page.source_view_revision !== undefined && page.source_view_revision < previous.historyViewRevision) {
    return { ...previous, loadingBefore: false, loadingAfter: false, error: "历史同步响应版本落后，已保留缓存，请重试" };
  }
  // 持久化镜像可能包含已经删除、重放或切换上下文的 Turn；首个权威窗口整体替换。
  const timeline = previous.restoredFromCache
    ? { ...createSessionTurnTimeline(previous.scopeKey, previous.generation), threadId: previous.threadId,
        projectionEpoch: previous.projectionEpoch, activeJobs: previous.activeJobs, eventCursor: previous.eventCursor,
        latestTurn: previous.latestTurn }
    : previous;
  if (!page.thread_id) throw new Error("Turn history 缺少精确 thread owner");
  if (timeline.threadId !== null && timeline.threadId !== page.thread_id) {
    throw new Error("Turn history 的 thread owner 与已有时间线不一致");
  }
  const hasSourceViewId = typeof page.source_view_id === "string";
  const hasSourceViewRevision = typeof page.source_view_revision === "number";
  if (hasSourceViewId !== hasSourceViewRevision) {
    throw new Error("Turn history 必须同时携带 source view/revision");
  }
  const hasPageBinding = hasSourceViewId && hasSourceViewRevision;
  if (hasPageBinding && !page.source_view_id) {
    throw new Error("Turn history source view 不能为空");
  }
  const hasMaterializedHistory = page.items.length > 0
    || (page.summaries?.length ?? 0) > 0
    || (page.internal_executions?.length ?? 0) > 0;
  if (!hasPageBinding && hasMaterializedHistory) {
    throw new Error("已物化 Turn history 缺少 source view/revision");
  }
  if (
    timeline.historyViewRevision !== null
    && (
      !hasPageBinding
      || page.source_view_revision! < timeline.historyViewRevision
    )
  ) {
    if (direction === "details") return { ...timeline, error: "历史视图已更新，正文补读未应用，请重新加载历史" };
    return releaseHistoryPageLoading(timeline, direction);
  }
  const pageTimeline: SessionTurnTimeline = {
    ...timeline,
    // around 的双向游标只描述返回窗口；不能把远处旧页拼成带空洞的连续列表。
    ...(direction === "around" ? {
      turnsById: {}, orderedTurnIds: [], summaryTurnsById: {}, detailAccessOrder: [], loadingDetailIds: [], internalExecutions: [], bodyWindowTurnIds: undefined, bodyWindowExecutionItemIds: undefined,
    } : {}),
    threadId: page.thread_id,
    historyViewRevision: hasPageBinding
      ? page.source_view_revision!
      : timeline.historyViewRevision,
  };
  const withSummaries = upsertTurns(pageTimeline, page.summaries ?? []);
  const next = upsertTurns(withSummaries, page.items);
  if (direction !== "details" && next.turnsById !== timeline.turnsById) {
    for (const { turn_id } of [...page.summaries ?? [], ...page.items]) {
      const incoming = next.turnsById[turn_id];
      const old = timeline.turnsById[turn_id];
      if (!old || !incoming || old === incoming) continue;
      const handoffItems = retainVisibleActivity(old, incoming);
      if (handoffItems) next.turnsById[turn_id] = { ...incoming, handoffItems };
    }
  }
  const nextInternalExecutions = mergeInternalExecutions(next.internalExecutions, page.internal_executions ?? [], page);
  if (direction === "details") return { ...next, internalExecutions: nextInternalExecutions, error: null };
  const tail = next.turnsById[next.orderedTurnIds.at(-1) ?? ""];
  const latestTurn = !page.has_after && !(page.after_cursor) && (direction === "around" || direction === "after" || !timeline.hasAfter)
    ? tail ?? timeline.latestTurn : timeline.latestTurn;
  if (direction === "around") {
    return {
      ...next,
      latestTurn,
      internalExecutions: nextInternalExecutions,
      phase: "ready",
      beforeCursor: page.before_cursor ?? null,
      afterCursor: page.after_cursor ?? null,
      hasBefore: page.has_before ?? Boolean(page.before_cursor),
      hasAfter: page.has_after ?? Boolean(page.after_cursor),
      loadingBefore: false,
      loadingAfter: false,
      projectionEpoch: page.projection_epoch,
      projectionState: "ready",
      error: null,
    };
  }
  const isBefore = direction === "before";
  const cursor = isBefore
    ? page.before_cursor ?? page.next_cursor ?? null
    : page.after_cursor ?? page.next_cursor ?? null;
  const hasMore = isBefore
    ? page.has_before ?? page.has_more ?? Boolean(cursor)
    : page.has_after ?? page.has_more ?? Boolean(cursor);
  return {
    ...next,
    latestTurn,
    internalExecutions: nextInternalExecutions,
    phase: "ready",
    beforeCursor: isBefore ? cursor : timeline.beforeCursor,
    afterCursor: isBefore ? timeline.afterCursor : cursor,
    hasBefore: isBefore ? hasMore : timeline.hasBefore,
    hasAfter: isBefore ? timeline.hasAfter : hasMore,
    projectionEpoch: page.projection_epoch,
    projectionState: "ready",
    loadingBefore: isBefore ? false : timeline.loadingBefore,
    loadingAfter: isBefore ? timeline.loadingAfter : false,
    error: null,
  };
}

/** 子分页只合并来源元数据，保留真实 Turn 游标、正文及活动统计。 */
export function applyContextNoticePage(
  timeline: SessionTurnTimeline, page: TurnHistoryPage, consumedCursor: string,
): SessionTurnTimeline {
  requireMatchingEpoch(timeline, page.projection_epoch);
  if (page.thread_id !== timeline.threadId || page.source_view_revision !== timeline.historyViewRevision) {
    throw new Error("上下文元数据续页不属于当前历史视图");
  }
  const batches = page.context_notices ?? [];
  const merge = (parts: TurnResponseItem[], additions: TurnResponseItem[] = []) => {
    if (!additions.length && !parts.some(part => part.context_cursor === consumedCursor)) return parts;
    const result = new Map(parts.map(part => [part.id, part.context_cursor === consumedCursor
      ? { ...part, context_cursor: null } : part]));
    for (const part of additions) result.set(part.id, part);
    return [...result.values()];
  };
  const turnsById = { ...timeline.turnsById };
  const summaryTurnsById = { ...timeline.summaryTurnsById };
  for (const [id, turn] of Object.entries(turnsById)) {
    const additions = batches.find(batch => batch.owner_kind === "turn" && batch.owner_id === id)?.items;
    const parts = merge(turn.response_items ?? [], additions);
    if (parts !== turn.response_items) turnsById[id] = { ...turn, response_items: parts };
    const summary = summaryTurnsById[id];
    if (summary) {
      const parts = merge(summary.response_items ?? [], additions);
      if (parts !== summary.response_items) summaryTurnsById[id] = { ...summary, response_items: parts };
    }
  }
  return { ...timeline, turnsById, summaryTurnsById,
    internalExecutions: timeline.internalExecutions.map(execution => ({ ...execution,
      response_items: merge(execution.response_items ?? [], batches.find(batch =>
        batch.owner_kind === "execution" && batch.owner_id === execution.execution_id)?.items),
    })) };
}

export function markTurnsLoading(
  timeline: SessionTurnTimeline,
  turnIds: string[],
): SessionTurnTimeline {
  const loading = new Set(timeline.loadingDetailIds);
  for (const turnId of turnIds) {
    loading.add(turnId);
  }
  return { ...timeline, loadingDetailIds: [...loading] };
}

/**
 * 从当前视图移除已经失效的 Turn，同时留下不可见标记，防止旧的异步响应再次把它加入时间线。
 * 新的 projection epoch 会由 replaceProjection 创建全新的标记集合。
 */
export function dropTurn(
  timeline: SessionTurnTimeline,
  turnId: string,
): SessionTurnTimeline {
  if (!turnId) return timeline;
  const hadTurn = Object.prototype.hasOwnProperty.call(timeline.turnsById, turnId);
  const alreadyInvalidated = timeline.invalidatedTurnIds.includes(turnId);
  if (!hadTurn && alreadyInvalidated) return timeline;

  const turnsById = { ...timeline.turnsById };
  const summaryTurnsById = { ...timeline.summaryTurnsById };
  delete turnsById[turnId];
  delete summaryTurnsById[turnId];
  return {
    ...timeline,
    turnsById,
    summaryTurnsById,
    orderedTurnIds: timeline.orderedTurnIds.filter((id) => id !== turnId),
    detailAccessOrder: timeline.detailAccessOrder.filter((id) => id !== turnId),
    loadingDetailIds: timeline.loadingDetailIds.filter((id) => id !== turnId),
    latestTurn: timeline.latestTurn?.turn_id === turnId ? undefined : timeline.latestTurn,
    invalidatedTurnIds: alreadyInvalidated
      ? timeline.invalidatedTurnIds
      : [...timeline.invalidatedTurnIds, turnId],
    error: null,
  };
}

export function failTurnTimeline(
  timeline: SessionTurnTimeline,
  generation: number,
  error: string,
): SessionTurnTimeline {
  if (timeline.generation !== generation) {
    return timeline;
  }
  return {
    ...timeline,
    // 详情或分页失败不撤销已完成的初始化，事件订阅仍须继续推进执行状态。
    phase: timeline.phase === "ready" ? "ready" : "error",
    loadingBefore: false,
    loadingAfter: false,
    loadingDetailIds: [],
    error,
  };
}

export function writeTurnTimelineCache(
  timelines: Map<string, SessionTurnTimeline>,
  scopeKey: string,
  timeline: SessionTurnTimeline,
): Map<string, SessionTurnTimeline> {
  const next = new Map(timelines);
  for (const [key, cachedTimeline] of next.entries()) {
    if (key !== scopeKey) {
      next.set(key, compactTurnDetails(cachedTimeline, 0, 0));
    }
  }
  next.delete(scopeKey);
  next.set(scopeKey, compactTurnDetails(compactTurnBodies(timeline)));
  while (next.size > TURN_TIMELINE_CACHE_LIMIT) {
    const oldestKey = next.keys().next().value;
    if (typeof oldestKey !== "string") {
      break;
    }
    next.delete(oldestKey);
  }
  return next;
}

/** 同一 canonical owner 的轮廓页/Item 片段只丰富成员，不覆盖整轮字段或主分页游标。 */
export function applyHistoryFragment(timeline: SessionTurnTimeline, page: TurnHistoryPage,
  direction?: ActivityPageDirection, committedAt?: number): SessionTurnTimeline {
  if (page.projection_epoch !== timeline.projectionEpoch
    || (committedAt === undefined ? page.source_view_revision !== timeline.historyViewRevision
      : (page.source_view_revision ?? -1) < Math.max(committedAt, timeline.historyViewRevision ?? 0))) return timeline;
  let turnsById = timeline.turnsById;
  for (const detail of page.items) {
    const current = timeline.turnsById[detail.turn_id];
    if (!current || (committedAt === undefined
      ? current.source_view_id !== page.source_view_id || current.source_view_revision !== page.source_view_revision
      : !current.execution_id || current.execution_id !== detail.execution_id)) continue;
    if (turnsById === timeline.turnsById) turnsById = { ...turnsById };
    turnsById[detail.turn_id] = { ...current, ...mergeTurnFragment(current, detail, page, direction) };
  }
  const executions = (page.internal_executions ?? []).filter(execution => timeline.internalExecutions.some(current =>
    current.execution_id === execution.execution_id && current.sourceViewId === page.source_view_id && current.sourceViewRevision === page.source_view_revision));
  return { ...timeline, turnsById, internalExecutions: mergeInternalExecutions(timeline.internalExecutions, executions, page).map(execution => {
    const incoming = direction && executions.find(item => item.execution_id === execution.execution_id);
    return direction && incoming ? retainExecutionWindow(execution, page, direction, incoming) : execution;
  }) };
}

/** 首次读取登记活动 Turn；之后只更新用户成员和已派发的上下文标记。 */
export function applyTurnInputHistory(timeline: SessionTurnTimeline, page: TurnHistoryPage): SessionTurnTimeline {
  requireMatchingEpoch(timeline, page.projection_epoch);
  if (timeline.threadId !== page.thread_id) throw new Error("输入历史的 Thread 与当前时间线不一致");
  const next = upsertTurns(timeline, page.items.filter(turn => !timeline.turnsById[turn.turn_id]
    && (timeline.historyViewRevision === null || turn.source_view_revision >= timeline.historyViewRevision)));
  const turnsById = { ...next.turnsById };
  for (const incoming of page.items) {
    const current = turnsById[incoming.turn_id];
    if (!current || current.bodyEvicted
      || current.source_view_revision > incoming.source_view_revision || current.revision > incoming.revision) continue;
    const known = new Map((current.user_messages ?? []).map(input => [input.message_id, input]));
    const users = incoming.user_messages?.map(input => {
      const previous = known.get(input.message_id);
      return previous?.steer && input.steer && previous.steer.revision > input.steer.revision
        ? { ...input, steer: previous.steer } : input;
    });
    const notices = incoming.response_items?.filter(part => part.kind === "context_notice");
    const responses = notices?.length
      ? [...new Map([...(current.response_items ?? []), ...notices].map(part => [part.id, part])).values()]
      : current.response_items;
    turnsById[incoming.turn_id] = { ...current, user_messages: users, response_items: responses,
      history_gaps: mergeHistoryGaps(current.history_gaps, incoming) } as TurnRecord;
  }
  return { ...next, turnsById, projectionEpoch: page.projection_epoch, loadingDetailIds: next.loadingDetailIds
    .filter(id => !page.items.some(turn => turn.turn_id === id)) };
}
