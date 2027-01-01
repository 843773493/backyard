import { describe, expect, test } from "bun:test";
import type {
  SessionTurnBootstrap,
  InternalExecutionHistory,
  TurnDetail,
  TurnPage,
  TurnSummary,
  TurnResponseItem,
} from "../../types/backend";
import {
  applyTurnBootstrap,
  applyTurnDetails,
  applyTurnHistoryPage,
  applyHistoryFragment,
  applyTurnInputHistory,
  applyContextNoticePage,
  applyTurnPage,
  beginTurnBootstrap,
  createSessionTurnTimeline,
  decideTurnProjectionEpoch,
  dropTurn,
  markTurnsLoading,
  upsertTurn,
  upsertTurns,
  writeTurnTimelineCache,
} from "./turnTimeline";
import { responseItemsToTimelineItems } from "../timeline/responseItems";
import { releaseProcessBodies } from "./turnBodyRetention";
import { conversationFromTurn } from "../conversations/turnProjection";

const SESSION_ID = "ses_turns";
const THREAD_ID = "thr_018f0000000070008000000000000001";
const SCOPE_KEY = `workspace::${SESSION_ID}`;

test("缺口页替换已读坏行，跨页去重并保留可用正文，换视图后清空", () => {
  const part = (id: number): TurnResponseItem => ({
    id: `item-${id}:part`, kind: "text", projection: "detail", text: `正文 ${id}`,
    source: { item_id: `item-${id}`, message_sequence: id, logical_item_ordinal: id },
  });
  const gap = (id: number) => ({ item_id: `item-${id}`, logical_item_ordinal: id, reason: "invalid_record" });
  const original = { ...detail("process", 1), root_input_item_id: "item-10", response_items: [part(11), part(12), part(14)],
    user_messages: [{ message_id: "user", created_at: "2026-07-01T12:00:00Z", content: "已失效的输入" }] };
  const page = { thread_id: THREAD_ID, source_view_id: original.source_view_id, source_view_revision: 1,
    projection_epoch: 1, items: [original], before_cursor: "main" };
  const initial = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), page, "around");
  const damaged = applyHistoryFragment(initial, { ...page, items: [{ ...detail("process", 1), history_gaps: [gap(12), gap(13)] }] }, "tail");
  expect(damaged.turnsById.process.activityOutline?.slices).toMatchObject([{ first: 12, last: 13 }]);
  const repeated = applyHistoryFragment(damaged, { ...page,
    items: [{ ...detail("process", 1), history_gaps: [gap(10), gap(12)], response_items: [part(11), part(14)] }] });
  expect(repeated.turnsById.process.response_items).toEqual([part(11), part(14)]);
  expect(repeated.turnsById.process.history_gaps?.map(gap => gap.item_id).sort()).toEqual(["item-10", "item-12", "item-13"]);
  expect(conversationFromTurn(repeated.turnsById.process, THREAD_ID).userMessage).toBeNull();
  const repaired = applyHistoryFragment(repeated, { ...page, items: [{ ...detail("process", 1), response_items: [part(12)] }] });
  expect(repaired.turnsById.process.history_gaps).toEqual([gap(13), gap(10)]);
  expect(repaired.beforeCursor).toBe(initial.beforeCursor);
  expect(upsertTurn(repaired, { ...original, source_view_revision: 2, history_gaps: [] }).turnsById.process.history_gaps).toEqual([]);
});

test("活动窗口换绑只暂留仍被选中的已读组，轮廓核对后释放，不继承旧游标", () => {
  const counts = { tool_count: 0, reasoning_count: 1, subcall_count: 0 };
  const activity_stats = { item_count: 1, counts, groups: { head: counts } };
  const part: TurnResponseItem = { id: "head", kind: "reasoning", projection: "detail", text: "已读",
    source: { item_id: "head", activity_group_item_id: "head", message_sequence: 11, logical_item_ordinal: 11 } };
  const old = { ...detail("process", 1), execution_id: "exec", root_input_item_id: "input", status: "running" as const,
    activity_stats, response_items: [part] };
  const page = { thread_id: THREAD_ID, source_view_id: old.source_view_id, source_view_revision: 1,
    projection_epoch: 1, items: [old], before_cursor: "old" };
  const initial = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), page, "around");
  const opened = applyHistoryFragment(initial, page, "tail");
  const next = { ...old, response_items: [], revision: 2, source_view_revision: 2 };
  const window = { ...page, source_view_revision: 2, items: [next], before_cursor: "next" };
  const pending = applyTurnHistoryPage(opened, window, "around");
  const record = pending.turnsById.process;
  expect(record.response_items).toEqual([]);
  expect(record.activityOutline).toBeUndefined();
  expect(conversationFromTurn(record, THREAD_ID)).toMatchObject({
    responseItems: [part], activityStats: { awaitingOutline: true, item_count: 1 },
  });
  expect(applyHistoryFragment(pending, page, "tail")).toBe(pending);
  const confirmed = applyHistoryFragment(pending, { ...window, items: [{ ...next, response_items: [{ ...part, text: "已核对" }] }] }, "tail");
  expect(confirmed.turnsById.process.handoffItems).toBeUndefined();
  expect(confirmed.turnsById.process.response_items?.[0].text).toBe("已核对");
  for (const change of [{ execution_id: "other" }, { root_input_item_id: "other" },
    { activity_stats: { ...activity_stats, groups: {} } }, { status: "failed" as const },
    { history_gaps: [{ item_id: "head", logical_item_ordinal: 11, reason: "invalid_record" }] }]) {
    const replaced = applyTurnHistoryPage(opened, { ...window, items: [{ ...next, ...change }] }, "around");
    expect(replaced.turnsById.process.handoffItems).toBeUndefined();
  }
});

test("Item 片段与迟到轮廓保留其它正文和主游标，旧快照不能回写", () => {
  const part = (id: number, projection: "summary" | "detail"): TurnResponseItem => ({
    id: `item-${id}:part:0`, kind: "reasoning", projection, text: projection === "detail" ? `完整正文 ${id}` : "",
    source: {item_id: `item-${id}`, message_sequence: id, logical_item_ordinal: id, },
  });
  const original = {...detail("process", 1), response_items: [part(1,"detail"),part(2,"summary")]};
  const page = {thread_id: THREAD_ID, source_view_id: original.source_view_id,
    source_view_revision: original.source_view_revision, projection_epoch: 1, items: [original],
    internal_executions: [], before_cursor: "main-before", after_cursor: "main-after", has_before: true, has_after: true};
  const timeline = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), page, "around");
  const enriched = applyHistoryFragment(timeline, {...page, before_cursor:null, after_cursor:null,
    items:[{...original,response_items:[part(2,"detail")]}]});
  const outlined = applyHistoryFragment(enriched,{...page,before_cursor:"outline-before",
    items:[{...original,response_items:[part(1,"summary"),part(2,"summary")]}]},"tail");
  expect(outlined.turnsById.process.response_items).toEqual([part(1,"detail"),part(2,"detail")]);
  expect(outlined.turnsById.process.activityOutline).toMatchObject({beforeCursor:"outline-before"});
  expect([outlined.beforeCursor,outlined.afterCursor]).toEqual(["main-before","main-after"]);
  expect(applyHistoryFragment(outlined,{...page,source_view_revision:0})).toBe(outlined);
});

test("轮廓补回首读因预算截空的工具间正文，后续历史页保留正文和原顺序", () => {
  const source = (ordinal: number) => ({
    item_id: `item-${ordinal}`, message_sequence: ordinal, logical_item_ordinal: ordinal,
  });
  const tool = (ordinal: number): TurnResponseItem => ({
    id: `item-${ordinal}`, kind: "tool_call", projection: "summary", tool_call_id: `tool-${ordinal}`,
    tool_name: "read_file", source: source(ordinal),
  });
  const clipped: TurnResponseItem = {
    id: "item-2", kind: "text", projection: "detail", text: "", truncated: true, final: false, source: source(2),
  };
  const turn = { ...detail("process", 1), response_items: [tool(1), clipped, tool(3)] };
  const page = { thread_id: THREAD_ID, source_view_id: turn.source_view_id,
    source_view_revision: turn.source_view_revision, projection_epoch: 1, items: [turn],
    before_cursor: "main-before", has_before: true };
  const initial = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), page, "around");
  const rows = (timeline: typeof initial) =>
    responseItemsToTimelineItems(timeline.turnsById.process.response_items ?? []);
  expect(rows(initial).map(item => item.kind)).toEqual(["aggregated_tool", "aggregated_tool"]);

  const text = "端到端测试已经通过。";
  const full = { ...clipped, projection: "summary" as const, text, truncated: false };
  const outline = { ...page, items: [{ ...turn, response_items: [full] }], before_cursor: null };
  const enriched = applyHistoryFragment(initial, outline, "tail");
  const delayed = applyHistoryFragment(enriched, {
    ...outline, items: [{ ...turn, response_items: [{ ...full, text: "" }] }],
  }, "tail");
  const refreshed = applyTurnHistoryPage(delayed, page, "details");
  for (const timeline of [enriched, delayed, refreshed]) {
    expect(rows(timeline).map(item => item.kind)).toEqual(["aggregated_tool", "aggregated_text", "aggregated_tool"]);
    expect(rows(timeline)[1]).toMatchObject({ text });
    expect(timeline.turnsById.process.response_items?.[1]).toEqual(full);
    expect(timeline.beforeCursor).toBe("main-before");
  }
});

test("正文窗口释放远处摘要和详情，保留身份与游标；同版本补读可恢复正文", () => {
  const originals = Array.from({ length: 12 }, (_, index) => ({ ...summary(`body-${index}`, index + 1),
    response_preview: "旧正文".repeat(20_000) }));
  let timeline = upsertTurns(createSessionTurnTimeline(SCOPE_KEY), originals);
  timeline = { ...timeline, beforeCursor: "signed-before", afterCursor: "signed-after", bodyWindowTurnIds: ["body-0"] };
  const store = (value: typeof timeline) => writeTurnTimelineCache(new Map(), SCOPE_KEY, value).get(SCOPE_KEY)!;
  const compacted = store(timeline);
  expect(compacted.orderedTurnIds).toEqual(timeline.orderedTurnIds);
  expect(compacted.beforeCursor).toBe("signed-before");
  expect(compacted.afterCursor).toBe("signed-after");
  expect(compacted.turnsById["body-0"].response_preview).toBe(originals[0].response_preview);
  expect(compacted.turnsById["body-1"].bodyEvicted).toBe(true);
  expect(compacted.turnsById["body-1"].response_preview).toBeUndefined();
  expect(compacted.summaryTurnsById["body-1"]).toBeUndefined();
  expect(compacted.turnsById["body-11"].response_preview).toBe(originals[11].response_preview);
  const restored = store(upsertTurns({ ...compacted, bodyWindowTurnIds: ["body-1"] }, [originals[1]]));
  expect(restored.turnsById["body-1"].bodyEvicted).toBeUndefined();
  expect(restored.turnsById["body-1"].response_preview).toBe(originals[1].response_preview);
  const active = { ...detail("active", 13), status: "running" };
  expect(store(upsertTurns(restored, [active])).turnsById.active).toEqual(active);
});

test("同一 execution 按 item 释放正文，定点补读只恢复可视 item 并保持历史游标", () => {
  const execution: InternalExecutionHistory = {
    execution_id: "execution-body", job_id: "job-body", session_id: SESSION_ID, thread_id: THREAD_ID,
    status: "completed", created_at: "2026-07-28T00:00:00Z", updated_at: "2026-07-28T00:00:01Z",
    response_items: Array.from({ length: 12 }, (_, index) => ({ id: `part-${index}`, kind: "text",
      projection: "detail", text: `response-secret-${index}`, source: { message_sequence: index + 1,
        item_id: `item-${index}`, item_sequence: index + 1, logical_item_ordinal: index, } })),
  };
  execution.response_items[1] = { ...execution.response_items[1], kind: "tool_result",
    tool_call_id: "failed-call", tool_name: "read", status: "completed", tool_outcome: "failure",
    result: "response-secret-1", completion_reason: "upstream_completed" };
  const page = { thread_id: THREAD_ID, source_view_id: "body-view", source_view_revision: 1,
    projection_epoch: 1, items: [], internal_executions: [execution], before_cursor: "older", has_before: true };
  const timeline = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), page);
  const store = (current: typeof timeline) => writeTurnTimelineCache(new Map(), SCOPE_KEY, current).get(SCOPE_KEY)!;
  const compacted = store({ ...timeline, bodyWindowTurnIds: [], bodyWindowExecutionItemIds: ["item-0"] });
  expect(compacted.orderedTurnIds).toEqual([]);
  expect(compacted.internalExecutions[0].response_items[0].text).toBe("response-secret-0");
  expect(compacted.internalExecutions[0].response_items[1].bodyEvicted).toBe(true);
  expect(compacted.internalExecutions[0].response_items[1].source.item_id).toBe("item-1");
  expect(compacted.internalExecutions[0].response_items[1]).toMatchObject({
    kind: "tool_result", status: "completed", tool_outcome: "failure", completion_reason: "upstream_completed",
  });
  const failedTool = responseItemsToTimelineItems(compacted.internalExecutions[0].response_items)
    .find(item => item.kind === "aggregated_tool");
  expect(failedTool).toMatchObject({ failed: true, active: false });
  expect(JSON.stringify(compacted)).not.toContain("secret-1");
  const restored = store(applyTurnHistoryPage({ ...compacted, bodyWindowExecutionItemIds: ["item-1"] },
    { ...page, before_cursor: null, has_before: false, internal_executions: [{ ...execution,
      response_items: [execution.response_items[1]] }] }, "details"));
  expect(restored.beforeCursor).toBe("older");
  expect(restored.hasBefore).toBe(true);
  expect(restored.internalExecutions[0].response_items[1].text).toBe("response-secret-1");
  expect(restored.internalExecutions[0].response_items[0].bodyEvicted).toBe(true);
  expect(restored.internalExecutions[0].response_items[1].bodyEvicted).toBeUndefined();
  const active = store({ ...timeline, bodyWindowTurnIds: [], bodyWindowExecutionItemIds: ["item-0"],
    internalExecutions: [{ ...execution, status: "unknown" }] });
  expect(active.internalExecutions[0].response_items.filter(part => !part.bodyEvicted).map(part => part.source.item_id))
    .toEqual(["item-0", "item-10", "item-11"]);
  expect(active.internalExecutions[0].response_items[1].text).toBeUndefined();
  const stale = applyTurnHistoryPage({ ...compacted, historyViewRevision: 2,
    loadingBefore: true, loadingAfter: true }, page, "details");
  expect(stale.error).toContain("正文补读未应用");
  expect(stale.loadingBefore && stale.loadingAfter).toBe(true);
  expect(stale.internalExecutions).toBe(compacted.internalExecutions);

  const outline = (items: TurnResponseItem[], before_cursor: string, after_cursor: string | null) => ({
    ...page, before_cursor, after_cursor, internal_executions: [{ ...execution, response_items: items }],
  });
  const tail = store(applyHistoryFragment(compacted, outline(execution.response_items.slice(8), "before-tail", null), "tail"));
  const before = store(applyHistoryFragment(tail, outline(execution.response_items.slice(4, 8), "before-page", "after-page"), "before"));
  expect(before.internalExecutions[0].activityOutline).toMatchObject({ beforeCursor: "before-page", afterCursor: null });
  expect(before.internalExecutions[0].response_items.find(part => part.id === "part-4")).toEqual(execution.response_items[4]);
  const folded = store(releaseProcessBodies(before, new Set(["execution:execution-body"])));
  expect(folded.internalExecutions[0].activityOutline).toBeUndefined();
  expect(folded.internalExecutions[0].response_items.every(part => part.bodyEvicted)).toBe(true);
});

function summary(
  turnId: string,
  ordinal: number,
  revision = 1,
  sourceViewRevision = 1,
): TurnSummary {
  return {
    turn_id: turnId,
    job_id: turnId,
    session_id: SESSION_ID,
    ordinal,
    root_logical_item_ordinal: ordinal * 10,
    source_view_id: "view_history_fixture",
    source_view_revision: sourceViewRevision,
    revision,
    status: "completed",
    created_at: `2026-07-28T00:00:0${ordinal}Z`,
    updated_at: `2026-07-28T00:00:0${ordinal}Z`,
    completed_at: `2026-07-28T00:00:0${ordinal}Z`,
    items_view: "summary",
    source_message_ids: [`msg_${turnId}`],
    source_message_count: 1,
    merged_job_ids: [],
    merged_job_count: 0,
    sources_truncated: false,
    user_messages: [],
    user_message_count: 0,
    user_messages_truncated: false,
    response_preview: `preview ${turnId}`,
    preview_truncated: false,
    item_count: 1,
  };
}

function detail(
  turnId: string,
  ordinal: number,
  revision = 1,
  sourceViewRevision = 1,
): TurnDetail {
  return {
    turn_id: turnId,
    job_id: turnId,
    session_id: SESSION_ID,
    ordinal,
    root_logical_item_ordinal: ordinal * 10,
    source_view_id: "view_history_fixture",
    source_view_revision: sourceViewRevision,
    revision,
    status: "completed",
    created_at: `2026-07-28T00:00:0${ordinal}Z`,
    updated_at: `2026-07-28T00:00:0${ordinal}Z`,
    completed_at: `2026-07-28T00:00:0${ordinal}Z`,
    items_view: "full",
    source_message_ids: [`msg_${turnId}`],
    merged_job_ids: [],
    user_messages: [],
    response_preview: `preview ${turnId}`,
    preview_truncated: false,
    final_response: `full ${turnId}`,
    items: [],
  };
}

function projectedToolDetail(
  turnId: string,
  ordinal: number,
  expanded: boolean,
): TurnDetail {
  return {
    ...detail(turnId, ordinal),
    items: [{
      event_id: `${turnId}:tool_call`,
      part_id: "call_1",
      session_id: SESSION_ID,
      thread_id: THREAD_ID,
      job_id: turnId,
      type: "tool_call_start",
      phase: "tool",
      title: "调用工具 read_fixture",
      content: expanded ? "{" : "",
      status: "completed",
      tool_name: "read_fixture",
      skill_names: [],
      step_id: null,
      timestamp: "2026-07-28T00:00:01Z",
      raw: expanded ? { payload: { args: { path: "fixture.json" } } } : {},
    }],
  };
}

function bootstrap(latestTurn: TurnSummary, epoch = 1): SessionTurnBootstrap {
  return {
    thread_id: "thr_018f0000000070008000000000000001",
    session: {
      session_id: SESSION_ID,
      workspace_id: "workspace",
      resource_identity: `fixture-${SESSION_ID}`,
      uri: `backyard://workspace/workspace/resources/session/${SESSION_ID}`,
      scope: "workspace",
      title: "Turn 测试",
      archived_at: undefined,
      created_at: "2026-07-28T00:00:00Z",
      updated_at: "2026-07-28T00:00:00Z",
    },
    thread_selection: undefined,
    latest_turn: latestTurn,
    active_jobs: [],
    older_cursor: "older-1",
    event_cursor: "event-1",
    projection_epoch: epoch,
  };
}

describe("Turn timeline revision 合并", () => {
  test("常规同绑定summary接入执行终态并保留正文，换view不带入旧结果", () => {
    const call: TurnResponseItem = { id: "call-a", kind: "tool_call", projection: "detail", status: "completed",
      source: { message_sequence: 0, item_id: "a", model_call_id: "m" }, tool_call_id: "a", arguments: '{"path":"A"}' };
    const tool_execution = { session_id: SESSION_ID, thread_id: THREAD_ID, turn_stream_id: "stream", tool_invocation_id: "inv",
      tool_attempt_id: "attempt", tool_execution_id: "attempt", started_seq: 1, started_at: "2026-11-23T00:00:00Z",
      execution_completed_at: "2026-11-23T00:00:01Z", status: "completed", outcome: "provider_error" };
    const incoming = { ...summary("job_2", 2), response_items: [{ ...call, projection: "summary" as const,
      arguments: null, tool_execution }] };
    let timeline = upsertTurn(createSessionTurnTimeline(SCOPE_KEY), { ...detail("job_2", 2), response_items: [call] });
    timeline = upsertTurn(timeline, incoming);
    expect(timeline.turnsById.job_2.response_items?.[0]).toMatchObject({
      projection: "detail", arguments: call.arguments, tool_execution,
    });
    timeline = upsertTurn(timeline, { ...incoming, response_items: [{ ...incoming.response_items[0]!, tool_execution: null }] });
    expect(timeline.turnsById.job_2.response_items?.[0]?.tool_execution).toEqual(tool_execution);
    timeline = upsertTurn(timeline, { ...incoming, source_view_id: "view_next", source_view_revision: 2,
      response_items: [{ ...incoming.response_items[0]!, tool_execution: null }] });
    expect(timeline.turnsById.job_2.response_items?.[0]).toMatchObject({ projection: "summary", arguments: null, tool_execution: null });
  });

  test("同 revision 的不同读取快照整体替换，旧部件不借新 binding 展示", () => {
    const old = { ...detail("job_2", 2), final_response: "旧快照完整正文" };
    let timeline = upsertTurn(createSessionTurnTimeline(SCOPE_KEY), old);
    const next = { ...summary("job_2", 2), source_view_id: "view_next", source_view_revision: 2 };
    timeline = upsertTurn(timeline, next);
    expect(timeline.turnsById.job_2).toEqual(next);
    expect("final_response" in timeline.turnsById.job_2!).toBe(false);
  });

  test("同一快照保留 Turn revision 对低版本详情的保护", () => {
    const current = { ...detail("job_2", 2), revision: 3, final_response: "新详情" };
    const stale = { ...detail("job_2", 2), revision: 2, final_response: "旧详情" };
    const timeline = upsertTurn(
      upsertTurn(createSessionTurnTimeline(SCOPE_KEY), current),
      stale,
    );

    expect(timeline.turnsById.job_2).toEqual(current);
  });
  test("低 revision 和同 revision summary 不覆盖较新的 full detail", () => {
    let timeline = createSessionTurnTimeline(SCOPE_KEY);
    timeline = upsertTurn(timeline, detail("job_2", 2, 3));
    timeline = upsertTurn(timeline, summary("job_2", 2, 2));
    timeline = upsertTurn(timeline, summary("job_2", 2, 3));

    expect(timeline.turnsById.job_2).toMatchObject({
      ...detail("job_2", 2, 3),
      item_count: 1,
      source_message_count: 1,
      merged_job_count: 0,
    });
  });

  test("同 revision 同投影内容一致复用对象，投影差异合并而不崩溃", () => {
    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      summary("job_2", 2, 3),
    );
    const previousTimeline = timeline;
    const previousRecord = timeline.turnsById.job_2;

    timeline = upsertTurn(timeline, summary("job_2", 2, 3));
    expect(timeline).toBe(previousTimeline);
    expect(timeline.turnsById.job_2).toBe(previousRecord);
    timeline = upsertTurn(timeline, {
      ...summary("job_2", 2, 3),
      response_preview: "同 revision 的冲突正文",
    });
    expect(timeline.turnsById.job_2.response_preview).toBe("同 revision 的冲突正文");
  });

  test("同 revision 的摘要和完整详情会合并，详情空字段不会抹掉摘要", () => {
    const summaryRecord: TurnSummary = {
      ...summary("job_2", 2, 3),
      tool_summary: [{
        tool_name: "read_fixture",
        status: "completed",
        tool_call_id: "call_1",
      }],
    };
    const fullRecord: TurnDetail = {
      ...projectedToolDetail("job_2", 2, true),
      revision: 3,
      tool_summary: [],
    };

    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      summaryRecord,
    );
    timeline = upsertTurn(timeline, fullRecord);

    const merged = timeline.turnsById.job_2;
    expect(merged.items_view).toBe("full");
    expect("items" in merged && merged.items).toHaveLength(1);
    expect("final_response" in merged && merged.final_response).toBe("full job_2");
    expect(merged.tool_summary).toEqual(summaryRecord.tool_summary);
  });

  test("同 revision 的工具摘要详情可以升级为完整详情", () => {
    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      projectedToolDetail("job_2", 2, false),
    );

    timeline = upsertTurn(timeline, projectedToolDetail("job_2", 2, true));
    expect(timeline.turnsById.job_2).toEqual(projectedToolDetail("job_2", 2, true));

    const expandedTimeline = timeline;
    timeline = upsertTurn(timeline, projectedToolDetail("job_2", 2, false));
    expect(timeline).toBe(expandedTimeline);
  });

  test("工具详情替换摘要占位事件，不产生重复工具块", () => {
    const summaryItems = [
      {
        event_id: "job_2:tool_summary:0",
        part_id: "call_1",
        session_id: SESSION_ID,
        thread_id: THREAD_ID,
        job_id: "job_2",
        type: "tool_call_start" as const,
        phase: "tool" as const,
        title: "调用工具 read_fixture",
        content: "",
        status: "completed" as const,
        tool_name: "read_fixture",
        skill_names: [],
        step_id: null,
        timestamp: "2026-07-28T00:00:01Z",
        raw: {},
      },
      {
        event_id: "job_2:tool_summary:1",
        part_id: "call_1",
        session_id: SESSION_ID,
        thread_id: THREAD_ID,
        job_id: "job_2",
        type: "tool_call_end" as const,
        phase: "tool" as const,
        title: "工具结果 read_fixture",
        content: "",
        status: "completed" as const,
        tool_name: "read_fixture",
        skill_names: [],
        step_id: null,
        timestamp: "2026-07-28T00:00:01Z",
        raw: {},
      },
    ];
    const detailItems = [
      {
        ...summaryItems[0],
        event_id: "job_2:tool_call:1:0",
        content: "",
        raw: { payload: { args: { path: "fixture.json" } } },
      },
      {
        ...summaryItems[1],
        event_id: "job_2:tool_result:2",
        content: "mock-tool-ok",
        raw: { payload: { result: "mock-tool-ok" } },
      },
    ];
    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      {
        ...detail("job_2", 2),
        items: summaryItems,
      },
    );
    timeline = upsertTurn(timeline, {
      ...detail("job_2", 2),
      items: detailItems,
    });

    const merged = timeline.turnsById.job_2;
    expect("items" in merged && merged.items).toEqual(detailItems);
  });

  test("较低 revision 的 merge 元数据不会隐藏较新 Turn", () => {
    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      summary("job_execution", 2, 4),
    );
    timeline = upsertTurn(timeline, summary("job_visible", 1, 1));
    const beforeStale = timeline;

    timeline = upsertTurn(timeline, {
      ...summary("job_execution", 2, 3),
      merged_job_ids: ["job_visible"],
      merged_job_count: 1,
    });

    expect(timeline).toBe(beforeStale);
    expect(timeline.orderedTurnIds).toEqual(["job_visible", "job_execution"]);
    expect(timeline.mergedTurnIds).toEqual([]);
  });

  test("bootstrap 乱序响应受 generation 保护", () => {
    let timeline = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 2);
    timeline = applyTurnBootstrap(timeline, 1, bootstrap(summary("stale", 1)));
    expect(timeline.orderedTurnIds).toEqual([]);

    timeline = applyTurnBootstrap(timeline, 2, bootstrap(summary("current", 2)));
    expect(timeline.orderedTurnIds).toEqual(["current"]);
  });

  test("冷开活动 Thread 时输入历史可以先于 bootstrap 到达，仍拒绝其它 Thread", () => {
    const loading = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 1, THREAD_ID);
    const page = { thread_id: THREAD_ID, projection_epoch: 1, items: [detail("early", 1)] };
    expect(() => applyTurnInputHistory(loading, { ...page, thread_id: "other" })).toThrow("Thread");
    const early = applyTurnInputHistory(loading, page);
    expect(early).toMatchObject({ phase: "bootstrapping", threadId: THREAD_ID, projectionEpoch: 1 });
    expect(early.turnsById.early).toBeDefined();
    expect(() => beginTurnBootstrap(early, 2, "other")).toThrow("Thread");
    expect(applyTurnBootstrap(early, 1, bootstrap(summary("new", 2), 2)).orderedTurnIds).toEqual(["new"]);
  });

  test("bootstrap 绑定 thread 后重复摘要仍推进历史视图版本", () => {
    const latestTurn = summary("job_latest", 1, 1, 2);
    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      latestTurn,
    );
    timeline = beginTurnBootstrap(timeline, 1);

    timeline = applyTurnBootstrap(
      timeline,
      1,
      bootstrap(latestTurn),
    );

    expect(timeline.threadId).toBe(THREAD_ID);
    expect(timeline.historyViewRevision).toBe(2);
    expect(timeline.turnsById.job_latest).toBe(latestTurn);
  });

  test("partial bootstrap 保留最新 Turn 并在 ready 后开放历史游标", () => {
    let timeline = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 1);
    timeline = applyTurnBootstrap(timeline, 1, {
      ...bootstrap(summary("latest", 3)),
      projection_state: "partial",
      older_cursor: null,
    });

    expect(timeline.projectionState).toBe("partial");
    expect(timeline.orderedTurnIds).toEqual(["latest"]);
    expect(timeline.hasBefore).toBe(false);
    expect(timeline.beforeCursor).toBeNull();

    timeline = applyTurnBootstrap(timeline, 1, {
      ...bootstrap(summary("latest", 3)),
      projection_state: "ready",
    });

    expect(timeline.projectionState).toBe("ready");
    expect(timeline.hasBefore).toBe(true);
    expect(timeline.beforeCursor).toBe("older-1");
  });

  test("Turn detail epoch 纯决策区分同代、旧响应和未来响应", () => {
    expect(decideTurnProjectionEpoch(null, 3)).toBe("apply");
    expect(decideTurnProjectionEpoch(3, 3)).toBe("apply");
    expect(decideTurnProjectionEpoch(3, 2)).toBe("discard_older");
    expect(decideTurnProjectionEpoch(3, 4)).toBe("refresh_bootstrap");
  });

  test("around 分页后 before 方向事实完全由后端 has_before/before_cursor 决定", () => {
    let timeline = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 1);
    timeline = applyTurnBootstrap(timeline, 1, bootstrap(summary("latest", 5)));
    // 前置：bootstrap 建立了一个可继续向 before 翻页的游标。
    expect(timeline.beforeCursor).toBe("older-1");
    expect(timeline.hasBefore).toBe(true);

    timeline = upsertTurns(timeline, Array.from({ length: 12 }, (_, index) => detail(`old_${index}`, index + 10)));
    expect(timeline.detailAccessOrder.length).toBeGreaterThan(0);
    // around 命中窗口已经包含最旧 Turn：后端给出 before_cursor=null、has_before=false，
    // 这是权威结论，必须清空 before 方向的游标与 has-before。
    const around = applyTurnHistoryPage(timeline, {
      items: [detail("job_3", 3)],
      summaries: [],
      next_cursor: null,
      has_more: false,
      before_cursor: null,
      after_cursor: "newer-1",
      has_before: false,
      has_after: true,
      thread_id: "thr_018f0000000070008000000000000001",
      source_view_id: "view_history_fixture",
      source_view_revision: 1,
      projection_epoch: 1,
    }, "around");

    expect(around.orderedTurnIds).toEqual(["job_3"]);
    expect(around.turnsById.latest).toBeUndefined();
    expect(around.summaryTurnsById.latest).toBeUndefined();
    expect(around.detailAccessOrder).toEqual(["job_3"]);
    const appended = applyTurnHistoryPage(around, {
      items: [detail("job_4", 4)], summaries: [],
      after_cursor: "newer-2", has_after: true,
      thread_id: THREAD_ID, source_view_id: "view_history_fixture", source_view_revision: 1, projection_epoch: 1,
    }, "after");
    expect(appended.orderedTurnIds).toEqual(["job_3", "job_4"]);
    expect(appended.afterCursor).toBe("newer-2");
    expect(around.beforeCursor).toBeNull();
    expect(around.hasBefore).toBe(false);
    expect(around.afterCursor).toBe("newer-1");
    expect(around.hasAfter).toBe(true);

    // 反向验证：around 命中窗口未触顶时，后端给出的 before 事实必须原样生效。
    const partial = applyTurnHistoryPage(timeline, {
      items: [detail("job_3", 3)],
      summaries: [],
      next_cursor: null,
      has_more: false,
      before_cursor: "older-around",
      after_cursor: "newer-around",
      has_before: true,
      has_after: true,
      thread_id: "thr_018f0000000070008000000000000001",
      source_view_id: "view_history_fixture",
      source_view_revision: 1,
      projection_epoch: 1,
    }, "around");

    expect(partial.beforeCursor).toBe("older-around");
    expect(partial.hasBefore).toBe(true);
  });

  test("只有 internal history 的时间线会保留 around 窗口游标", () => {
    const initial = createSessionTurnTimeline(SCOPE_KEY);
    const populated = applyTurnHistoryPage(initial, {
      items: [],
      internal_executions: [{
        execution_id: "execution-1",
        job_id: "job-1",
        session_id: SESSION_ID,
        thread_id: "thr_main",
        status: "completed",
        created_at: "2026-07-28T00:00:01Z",
        updated_at: "2026-07-28T00:00:01Z",
        response_items: [],
      }],
      before_cursor: "older-internal",
      after_cursor: "newer-internal",
      has_before: true,
      has_after: true,
      thread_id: "thr_018f0000000070008000000000000001",
      source_view_id: "view_history_fixture",
      source_view_revision: 1,
      projection_epoch: 1,
    }, "around");

    const latest = summary("latest", 1);
    const resumed = applyTurnBootstrap(populated, 0, bootstrap(latest), true);

    expect(resumed.orderedTurnIds).toEqual([]);
    expect(resumed.internalExecutions).toHaveLength(1);
    expect(resumed.beforeCursor).toBe("older-internal");
    expect(resumed.afterCursor).toBe("newer-internal");
    expect(resumed.hasBefore).toBe(true);
    expect(resumed.hasAfter).toBe(true);
    expect(resumed.latestTurn).toEqual(latest);
  });

  test("跨 COW view 的旧 history page 不回退 Turn、internal execution 或游标", () => {
    const execution = (
      status: InternalExecutionHistory["status"],
    ): InternalExecutionHistory => ({
      execution_id: "execution-cow",
      job_id: "job-cow",
      session_id: SESSION_ID,
      thread_id: "thr_main",
      status,
      created_at: "2026-07-28T00:00:01Z",
      updated_at: "2026-07-28T00:00:02Z",
      response_items: [],
    });
    const page = (
      sourceViewId: string,
      sourceViewRevision: number,
      response: string,
      cursorPrefix: string,
      executionStatus: InternalExecutionHistory["status"],
      extraTurn = false,
    ) => ({
      thread_id: "thr_018f0000000070008000000000000001",
      source_view_id: sourceViewId,
      source_view_revision: sourceViewRevision,
      items: [
        {
          ...detail("job_cow", 1, 1, sourceViewRevision),
          source_view_id: sourceViewId,
          final_response: response,
        },
        ...(extraTurn
          ? [{
              ...detail("job_old_page", 2, 1, sourceViewRevision),
              source_view_id: sourceViewId,
            }]
          : []),
      ],
      internal_executions: [execution(executionStatus)],
      before_cursor: `${cursorPrefix}-before`,
      after_cursor: `${cursorPrefix}-after`,
      has_before: true,
      has_after: true,
      projection_epoch: 1,
    });

    let timeline = applyTurnHistoryPage(
      createSessionTurnTimeline(SCOPE_KEY),
      page("view_a", 5, "A snapshot", "a", "completed"),
      "around",
    );
    timeline = applyTurnHistoryPage(
      timeline,
      page("view_a", 6, "A latest", "a-latest", "completed"),
      "around",
    );
    timeline = { ...timeline, loadingBefore: true, loadingAfter: true };
    const afterLateSameViewPage = applyTurnHistoryPage(
      timeline,
      page("view_a", 5, "late A snapshot", "late-a", "unknown", true),
      "before",
    );

    expect(afterLateSameViewPage.historyViewRevision).toBe(6);
    expect(afterLateSameViewPage.turnsById.job_cow).toMatchObject({
      source_view_revision: 6,
      final_response: "A latest",
    });
    expect(afterLateSameViewPage.internalExecutions[0]?.status).toBe("completed");
    expect(afterLateSameViewPage.beforeCursor).toBe("a-latest-before");
    expect(afterLateSameViewPage.loadingBefore).toBe(false);
    expect(afterLateSameViewPage.loadingAfter).toBe(true);

    timeline = applyTurnHistoryPage(
      afterLateSameViewPage,
      page("view_b", 7, "B snapshot", "b", "failed"),
      "around",
    );
    timeline = { ...timeline, loadingBefore: true, loadingAfter: true };
    const afterLatePage = applyTurnHistoryPage(
      timeline,
      page("view_a", 6, "late A snapshot", "late-a", "unknown", true),
      "before",
    );

    expect(afterLatePage.historyViewRevision).toBe(7);
    expect(afterLatePage.orderedTurnIds).toEqual(["job_cow"]);
    expect(afterLatePage.turnsById.job_cow).toMatchObject({
      source_view_id: "view_b",
      source_view_revision: 7,
      final_response: "B snapshot",
    });
    expect(afterLatePage.internalExecutions[0]?.status).toBe("failed");
    expect(afterLatePage.beforeCursor).toBe("b-before");
    expect(afterLatePage.afterCursor).toBe("b-after");
    expect(afterLatePage.loadingBefore).toBe(false);
    expect(afterLatePage.loadingAfter).toBe(true);

    const oldDetail = {
      ...detail("job_cow", 1, 1, 6),
      source_view_id: "view_a",
      final_response: "late A detail",
    };
    const afterLateDetail = applyTurnDetails(
      markTurnsLoading(afterLatePage, ["job_cow"]),
      { items: [oldDetail], projection_epoch: 1 },
    );
    expect(afterLateDetail.turnsById.job_cow).toMatchObject({
      source_view_id: "view_b",
      source_view_revision: 7,
      final_response: "B snapshot",
    });
    expect(afterLateDetail.loadingDetailIds).not.toContain("job_cow");

    const invalidated = markTurnsLoading(dropTurn(afterLatePage, "job_cow"), ["job_cow"]);
    const afterInvalidatedLateDetail = applyTurnDetails(
      invalidated,
      { items: [oldDetail], projection_epoch: 1 },
    );
    expect(afterInvalidatedLateDetail.turnsById.job_cow).toBeUndefined();
    expect(afterInvalidatedLateDetail.invalidatedTurnIds).toContain("job_cow");
    expect(afterInvalidatedLateDetail.loadingDetailIds).not.toContain("job_cow");
  });

  test("无 binding 的未物化空 history page 不伪造 owner revision", () => {
    const timeline = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), {
      thread_id: "thr_018f0000000070008000000000000001",
      items: [],
      before_cursor: "empty-page-cursor",
      has_before: true,
      projection_epoch: 1,
    });

    expect(timeline.historyViewRevision).toBeNull();
    expect(timeline.orderedTurnIds).toEqual([]);
    expect(timeline.beforeCursor).toBe("empty-page-cursor");
    expect(timeline.hasBefore).toBe(true);
    expect(() => applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), {
      thread_id: "thr_018f0000000070008000000000000001",
      items: [detail("job_without_binding", 1)],
      projection_epoch: 1,
    })).toThrow("已物化 Turn history 缺少 source view/revision");
  });

  test("历史分页和详情水合保留已加载 Turn", () => {
    let timeline = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 1);
    timeline = applyTurnBootstrap(timeline, 1, bootstrap(summary("job_3", 3)));
    const page: TurnPage = {
      items: [summary("job_2", 2), summary("job_1", 1)],
      next_cursor: null,
      has_more: false,
      projection_epoch: 1,
    };
    timeline = applyTurnPage(timeline, page);
    timeline = applyTurnDetails(timeline, {
      items: [detail("job_2", 2, 2)],
      projection_epoch: 1,
    });

    expect(timeline.orderedTurnIds).toEqual(["job_1", "job_2", "job_3"]);
    expect(timeline.turnsById.job_2.revision).toBe(2);
    expect(timeline.turnsById.job_3.turn_id).toBe("job_3");
  });

  test("乱序旧详情不覆盖更新后的 summary", () => {
    let timeline = createSessionTurnTimeline(SCOPE_KEY);
    timeline = upsertTurn(timeline, detail("job_2", 2, 2));
    timeline = upsertTurn(timeline, summary("job_2", 2, 3));
    timeline = upsertTurn(timeline, detail("job_2", 2, 2));

    expect(timeline.turnsById.job_2).toEqual(summary("job_2", 2, 3));
  });

  test("detail 的后端顺序和 identity 原样替换 summary，不按正文去重", () => {
    const summaryTurn = {
      ...summary("job_activity", 1),
      response_items: [
        {
          id: "tool-call:5:0",
          kind: "tool_call" as const,
          projection: "summary" as const,
          status: "completed" as const,
          source: {
            message_sequence: 5,
            assistant_message_sequence: 5,
            call_index: 0,
          },
          tool_call_id: "call-1",
          tool_name: "read_file",
        },
      ],
    };
    const detailTurn = {
      ...detail("job_activity", 1),
      response_items: [
        {
          id: "message:5:reasoning:0:0",
          kind: "reasoning" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 5, content_block_index: 0, item_index: 0 },
          text: "执行工具",
        },
        {
          id: "tool-call:5:0",
          kind: "tool_call" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: {
            message_sequence: 5,
            assistant_message_sequence: 5,
            call_index: 0,
          },
          tool_call_id: "call-1",
          tool_name: "read_file",
          arguments: '{"path":"README.md"}',
        },
        {
          id: "message:7:reasoning:0:0",
          kind: "reasoning" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 7, content_block_index: 0, item_index: 0 },
          text: "确认结果",
        },
        {
          id: "message:8:reasoning:0:0",
          kind: "reasoning" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 8, content_block_index: 0, item_index: 0 },
          text: "确认结果",
        },
      ],
    };

    let timeline = upsertTurn(createSessionTurnTimeline(SCOPE_KEY), summaryTurn);
    timeline = upsertTurn(timeline, detailTurn);
    const merged = timeline.turnsById.job_activity.response_items ?? [];

    expect(merged.map((part) => part.kind)).toEqual([
      "reasoning",
      "tool_call",
      "reasoning",
      "reasoning",
    ]);
    expect(merged.filter((part) => part.text === "确认结果")).toHaveLength(2);
  });

  test("定点工具详情补丁不丢失同一 Turn 的其他部件", () => {
    const fullTurn = {
      ...detail("job_tool_patch", 1),
      response_items: [
        {
          id: "reasoning:1",
          kind: "reasoning" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 1, content_block_index: 0 },
          text: "分析命令",
        },
        {
          id: "tool-call:1",
          kind: "tool_call" as const,
          projection: "summary" as const,
          status: "completed" as const,
          source: { message_sequence: 2, assistant_message_sequence: 2, call_index: 0 },
          tool_call_id: "call-1",
          tool_name: "exec_command",
          arguments: null,
        },
        {
          id: "final:1",
          kind: "final_text" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 3 },
          text: "完成",
          final: true,
        },
      ],
    };
    // 定点工具请求只返回被请求的工具部件（携带完整参数）。
    const pointPatchTurn = {
      ...detail("job_tool_patch", 1),
      response_items: [
        {
          id: "tool-call:1",
          kind: "tool_call" as const,
          projection: "detail" as const,
          status: "completed" as const,
          source: { message_sequence: 2, assistant_message_sequence: 2, call_index: 0 },
          tool_call_id: "call-1",
          tool_name: "exec_command",
          arguments: '{"cmd":"pwd"}',
        },
      ],
    };

    let timeline = upsertTurn(createSessionTurnTimeline(SCOPE_KEY), fullTurn);
    timeline = upsertTurn(timeline, pointPatchTurn);
    const merged = timeline.turnsById.job_tool_patch.response_items ?? [];

    expect(merged.map((part) => part.id)).toEqual([
      "reasoning:1",
      "tool-call:1",
      "final:1",
    ]);
    const toolPart = merged.find((part) => part.id === "tool-call:1");
    expect(toolPart?.arguments).toBe('{"cmd":"pwd"}');
    expect(toolPart?.projection).toBe("detail");
  });

  test("历史前插保持现有 Turn 身份与顺序", () => {
    let timeline = createSessionTurnTimeline(SCOPE_KEY);
    timeline = upsertTurn(timeline, summary("job_4", 4));
    timeline = upsertTurn(timeline, summary("job_5", 5));
    const existingJob4 = timeline.turnsById.job_4;

    timeline = applyTurnPage(timeline, {
      items: [summary("job_3", 3), summary("job_2", 2)],
      next_cursor: "older-2",
      has_more: true,
      projection_epoch: 1,
    });

    expect(timeline.orderedTurnIds).toEqual(["job_2", "job_3", "job_4", "job_5"]);
    expect(timeline.turnsById.job_4).toBe(existingJob4);
  });

  test("64 Turn 历史页一次性合并并保持顺序", () => {
    const timeline = upsertTurns(
      createSessionTurnTimeline(SCOPE_KEY),
      Array.from({ length: 64 }, (_, index) => summary(
        `job_${index + 1}`,
        index + 1,
      )),
    );

    expect(timeline.orderedTurnIds).toHaveLength(64);
    expect(timeline.orderedTurnIds[0]).toBe("job_1");
    expect(timeline.orderedTurnIds[timeline.orderedTurnIds.length - 1]).toBe("job_64");
  });

  test("Turn 内容修订复用现有顺序，排序键变化时重新排序", () => {
    const job1 = summary("job_1", 1);
    const job2 = summary("job_2", 2);
    let timeline = upsertTurns(
      createSessionTurnTimeline(SCOPE_KEY),
      [job1, job2],
    );
    const orderedTurnIds = timeline.orderedTurnIds;

    timeline = upsertTurn(timeline, {
      ...job2,
      revision: 2,
      response_preview: "已更新的回复摘要",
    });

    expect(timeline.orderedTurnIds).toBe(orderedTurnIds);
    expect(timeline.orderedTurnIds).toEqual(["job_1", "job_2"]);

    timeline = upsertTurn(timeline, {
      ...job2,
      ordinal: 0,
      revision: 3,
    });

    expect(timeline.orderedTurnIds).not.toBe(orderedTurnIds);
    expect(timeline.orderedTurnIds).toEqual(["job_2", "job_1"]);
  });

  test("执行 Turn 水合后隐藏已合并 Job，旧分页也不能重新加入", () => {
    let timeline = createSessionTurnTimeline(SCOPE_KEY);
    timeline = upsertTurn(timeline, summary("job_1", 1));
    timeline = upsertTurn(timeline, summary("job_2", 2));
    timeline = upsertTurn(timeline, summary("job_3", 3));
    timeline = markTurnsLoading(timeline, ["job_2"]);
    timeline = upsertTurn(timeline, {
      ...detail("job_1", 1, 2),
      merged_job_ids: ["job_2", "job_3"],
    });

    expect(timeline.orderedTurnIds).toEqual(["job_1"]);
    expect(timeline.mergedTurnIds).toEqual(["job_2", "job_3"]);
    expect(timeline.loadingDetailIds).toEqual([]);

    timeline = upsertTurn(timeline, summary("job_2", 2, 3));
    expect(timeline.orderedTurnIds).toEqual(["job_1"]);
  });

  test("丢弃当前 view 已失效的 Turn，并阻止旧异步响应重新加入", () => {
    let timeline = upsertTurns(
      createSessionTurnTimeline(SCOPE_KEY),
      [summary("job_old", 1), summary("job_new", 2)],
    );
    timeline = dropTurn(timeline, "job_old");
    timeline = upsertTurn(timeline, summary("job_old", 1, 2));

    expect(timeline.orderedTurnIds).toEqual(["job_new"]);
    expect(timeline.turnsById.job_old).toBeUndefined();
    expect(timeline.invalidatedTurnIds).toEqual(["job_old"]);
  });

  test("成功的详情响应可以复活被旧失效标记拦截的 Turn", () => {
    let timeline = upsertTurn(
      createSessionTurnTimeline(SCOPE_KEY),
      summary("job_tool", 1),
    );
    timeline = dropTurn(timeline, "job_tool");
    timeline = applyTurnDetails(timeline, {
      items: [projectedToolDetail("job_tool", 1, true)],
      projection_epoch: 1,
    });

    expect(timeline.invalidatedTurnIds).toEqual([]);
    expect(timeline.orderedTurnIds).toEqual(["job_tool"]);
    expect(timeline.turnsById.job_tool.items_view).toBe("full");
    expect("items" in timeline.turnsById.job_tool
      && timeline.turnsById.job_tool.items).toHaveLength(1);
  });

  test("破坏性 epoch 变化在 bootstrap 时清空旧投影", () => {
    let timeline = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 1);
    timeline = applyTurnBootstrap(timeline, 1, bootstrap(summary("old", 1), 1));
    timeline = beginTurnBootstrap(timeline, 2);
    timeline = applyTurnBootstrap(timeline, 2, bootstrap(summary("new", 1), 2));

    expect(timeline.orderedTurnIds).toEqual(["new"]);
    expect(timeline.projectionEpoch).toBe(2);
  });

  test("partial bootstrap 保持 bootstrapping，禁止被误判为可开启主 SSE", () => {
    let timeline = beginTurnBootstrap(createSessionTurnTimeline(SCOPE_KEY), 1);
    timeline = applyTurnBootstrap(timeline, 1, {
      ...bootstrap(summary("latest", 1), 1),
      projection_state: "partial",
      event_cursor: null,
      older_cursor: null,
    });

    expect(timeline.phase).toBe("bootstrapping");
    expect(timeline.projectionState).toBe("partial");
    expect(timeline.eventCursor).toBe(null);
  });

  test("详情缓存超限时恢复后端原始 summary，不由前端重新摘要", () => {
    const summaries = Array.from({ length: 10 }, (_, index) =>
      summary(`job_detail_${index}`, index + 1)
    );
    let timeline = upsertTurns(
      createSessionTurnTimeline(SCOPE_KEY),
      summaries,
    );
    timeline = applyTurnDetails(timeline, {
      items: summaries.map((item) => ({
        ...detail(item.turn_id, item.ordinal),
        final_response: "x".repeat(10_000),
      })),
      projection_epoch: 1,
    });

    expect(timeline.turnsById.job_detail_0).toBe(summaries[0]);
    expect(timeline.turnsById.job_detail_1).toBe(summaries[1]);
    expect(timeline.turnsById.job_detail_9.items_view).toBe("full");
    expect(timeline.detailAccessOrder).toEqual(
      Array.from({ length: 8 }, (_, index) => `job_detail_${index + 2}`),
    );
  });

  test("history 页携带的权威 summaries 支持分页详情窗口淘汰", () => {
    const summaries = Array.from({ length: 10 }, (_, index) =>
      summary(`job_page_${index}`, index + 1)
    );
    const timeline = applyTurnHistoryPage(
      createSessionTurnTimeline(SCOPE_KEY),
      {
        items: summaries.map((item) => detail(item.turn_id, item.ordinal)),
        summaries,
        thread_id: "thr_018f0000000070008000000000000001",
        source_view_id: "view_history_fixture",
        source_view_revision: 1,
        projection_epoch: 1,
      },
      "before",
    );

    expect(timeline.orderedTurnIds).toHaveLength(10);
    expect(timeline.turnsById.job_page_0).toBe(summaries[0]);
    expect(timeline.turnsById.job_page_9.items_view).toBe("full");
  });

  test("分页合并独立 internal execution 时合并 response items 并恢复规范顺序", () => {
    const responsePart = (
      itemId: string,
      itemSequence: number,
      logicalItemOrdinal: number,
      text: string,
      projection: "summary" | "detail",
    ): InternalExecutionHistory["response_items"][number] => ({
      id: `${itemId}:part:0`,
      kind: "text",
      projection,
      status: "completed",
      source: {
        message_sequence: 1,
        item_id: itemId,
        item_sequence: itemSequence,
        logical_item_ordinal: logicalItemOrdinal,
        created_at: "2026-07-28T00:00:01Z",
      },
      text,
    });
    const execution = (
      executionId: string,
      createdAt: string,
      status: InternalExecutionHistory["status"],
      responseItems: InternalExecutionHistory["response_items"] = [],
    ): InternalExecutionHistory => ({
      execution_id: executionId,
      job_id: `job-${executionId}`,
      session_id: SESSION_ID,
      thread_id: "thr_main",
      status,
      created_at: createdAt,
      updated_at: createdAt,
      response_items: responseItems,
    });
    const timeline = applyTurnHistoryPage(
      applyTurnHistoryPage(
        createSessionTurnTimeline(SCOPE_KEY),
        {
          items: [],
          internal_executions: [
            execution(
              "execution-2",
              "2026-07-28T00:00:02Z",
              "unknown",
              [responsePart("output-2", 20, 90, "摘要文本", "summary")],
            ),
            execution("execution-3", "2026-07-28T00:00:03Z", "completed"),
          ],
          thread_id: "thr_main",
          source_view_id: "view_history_fixture",
          source_view_revision: 1,
          projection_epoch: 1,
        },
        "before",
      ),
      {
          items: [],
          internal_executions: [
            execution("execution-1", "2026-07-28T00:00:01Z", "completed"),
            execution(
              "execution-2",
              "2026-07-28T00:00:02Z",
              "completed",
              [
                responsePart("output-2", 20, 90, "补全后的文本", "detail"),
                responsePart("tool-2", 21, 70, "工具结果", "detail"),
              ],
            ),
        ],
        thread_id: "thr_main",
        source_view_id: "view_history_fixture",
        source_view_revision: 1,
        projection_epoch: 1,
      },
      "before",
    );

    const execution2 = timeline.internalExecutions.find(
      ({ execution_id }) => execution_id === "execution-2",
    );
    expect(execution2?.status).toBe("completed");
    expect(execution2?.response_items.map(({ id }) => id))
      .toEqual(["tool-2:part:0", "output-2:part:0"]);
    expect(execution2?.response_items[1]?.text).toBe("补全后的文本");
  });


  test("重页 response part 的 membership 坐标变化明确报 projection integrity", () => {
    const responsePart: InternalExecutionHistory["response_items"][number] = {
      id: "part-1",
      kind: "text",
      projection: "summary",
      status: "completed",
      source: {
        message_sequence: 1,
        item_id: "item-response-1",
        item_sequence: 10,
        logical_item_ordinal: 20,
        created_at: "2026-07-28T00:00:01Z",
      },
      text: "输出",
    };
    const execution: InternalExecutionHistory = {
      execution_id: "execution-1",
      job_id: "job-1",
      session_id: SESSION_ID,
      thread_id: "thr_main",
      status: "completed",
      created_at: "2026-07-28T00:00:01Z",
      updated_at: "2026-07-28T00:00:01Z",
      response_items: [responsePart],
    };
    const timeline = applyTurnHistoryPage(
      createSessionTurnTimeline(SCOPE_KEY),
      {
        thread_id: "thr_main",
        source_view_id: "view_history_fixture",
        source_view_revision: 1,
        items: [],
        internal_executions: [execution],
        projection_epoch: 1,
      },
      "before",
    );

    expect(() => applyTurnHistoryPage(
      timeline,
      {
        items: [],
        internal_executions: [{
          ...execution,
          response_items: [{
            ...responsePart,
            source: { ...responsePart.source, item_sequence: 11 },
          }],
        }],
        thread_id: "thr_main",
        source_view_id: "view_history_fixture",
        source_view_revision: 1,
        projection_epoch: 1,
      },
      "before",
    )).toThrow("history projection integrity");
  });

  test("切换 session scope 时卸载旧会话详情正文但保留摘要窗口", () => {
    const firstSummary = summary("job_first", 1);
    let firstTimeline = upsertTurn(
      createSessionTurnTimeline("scope-first"),
      firstSummary,
    );
    firstTimeline = applyTurnDetails(firstTimeline, {
      items: [detail("job_first", 1)],
      projection_epoch: 1,
    });
    let cache = writeTurnTimelineCache(
      new Map(),
      "scope-first",
      firstTimeline,
    );
    cache = writeTurnTimelineCache(
      cache,
      "scope-second",
      createSessionTurnTimeline("scope-second"),
    );

    expect(cache.get("scope-first")?.turnsById.job_first).toBe(firstSummary);
    expect(cache.get("scope-first")?.detailAccessOrder).toEqual([]);
  });

  test("LRU 只保留最近 64 个 session scope", () => {
    let cache = new Map<string, ReturnType<typeof createSessionTurnTimeline>>();
    for (let index = 0; index < 70; index += 1) {
      const key = `scope-${index}`;
      cache = writeTurnTimelineCache(
        cache,
        key,
        createSessionTurnTimeline(key),
      );
    }
    expect([...cache.keys()]).toEqual(
      Array.from({ length: 64 }, (_, index) => `scope-${index + 6}`),
    );
  });
});

test("上下文续页合并元数据且不改变正文、统计或 Turn 游标", () => {
  const marker: TurnResponseItem = { kind: "context_notice", id: "context-1", projection: "summary",
    source: { message_sequence: 0 }, context_content_ref: { kind: "item", item_id: "notice-1" },
    context_anchor: "before_user_message", context_cursor: "context-next" };
  const first = { ...detail("turn-context", 1), response_items: [marker] };
  const short = { ...summary("turn-context", 1), response_items: [marker] };
  const timeline = applyTurnHistoryPage({ ...createSessionTurnTimeline(SCOPE_KEY), threadId: THREAD_ID }, {
    thread_id: THREAD_ID, source_view_id: "view_history_fixture", source_view_revision: 1,
    items: [first], summaries: [short], projection_epoch: 1, before_cursor: "turn-before", has_before: true,
  }, "before");
  const extra = { ...marker, id: "context-2", context_cursor: null };
  const page = { thread_id: THREAD_ID, source_view_id: "view_history_fixture", source_view_revision: 1,
    items: [], projection_epoch: 1, context_notices: [{ owner_id: first.turn_id, owner_kind: "turn", items: [extra] }] };
  const next = applyContextNoticePage(timeline, page, "context-next");
  expect(next.turnsById[first.turn_id].response_items?.map(part => part.id)).toEqual(["context-1", "context-2"]);
  expect(next.summaryTurnsById[first.turn_id].response_items?.map(part => part.id)).toEqual(["context-1", "context-2"]);
  expect(next.turnsById[first.turn_id].response_items?.[0].context_cursor).toBeNull();
  expect(next.beforeCursor).toBe(timeline.beforeCursor);
  expect(next.hasBefore).toBe(true);
  expect(next.orderedTurnIds).toEqual(timeline.orderedTurnIds);
  expect(next.turnsById[first.turn_id].revision).toBe(first.revision);
  expect(next.turnsById[first.turn_id].activity_stats).toBe(first.activity_stats);
  expect(applyContextNoticePage(next, page, "context-next").turnsById[first.turn_id].response_items).toHaveLength(2);
  const refreshed = applyTurnHistoryPage(next, {thread_id:THREAD_ID,source_view_id:"view_history_fixture",source_view_revision:1,
    items:[{...first,response_items:[marker,{id:"new-body",kind:"text",projection:"detail",text:"新读取的正文",
      source:{message_sequence:1,item_id:"body-item",item_sequence:1,created_at:"2026-11-23T00:00:00Z"}}]}],
    summaries:[short],projection_epoch:1},"details");
  expect(refreshed.turnsById[first.turn_id].response_items?.map(part => part.id)).toContain(extra.id);
  expect(refreshed.summaryTurnsById[first.turn_id].response_items?.map(part => part.id)).toContain(extra.id);
  const changed = {...first,source_view_revision:2,response_items:[marker]};
  const replaced = applyTurnHistoryPage(refreshed,{...page,source_view_revision:2,items:[changed]},"details");
  expect(replaced.turnsById[first.turn_id].response_items?.map(part => part.id)).not.toContain(extra.id);
  expect(() => applyContextNoticePage(next, { ...page, thread_id: "other-thread" }, "context-next")).toThrow();
});


test("活动 Turn 增量合并补充输入和上下文标记，保留正文及阅读窗口", () => {
  const steer = { operation_id: "op-s1", session_id: SESSION_ID, thread_id: THREAD_ID,
    execution_id: "execution", job_id: "job", turn_id: "input", message_id: "supplement",
    item_id: "item-supplement", status: "applied", revision: 8, created_at: "2026-11-26T00:00:00Z" };
  const response: TurnResponseItem = { id: "earlier-response", kind: "text", projection: "detail",
    source: { message_sequence: 1 }, text: "上一段输出" };
  const notice: TurnResponseItem = { id: "new-notice", kind: "context_notice", projection: "summary",
    source: { message_sequence: 0 }, context_anchor: "before_model_call", context_model_call_id: "next-call",
    context_anchor_ordinal: 5 };
  const original = { ...detail("input", 1), response_items: [response],
    user_messages: [{ message_id: "root", content: "原要求", attachments: [], created_at: steer.created_at }] };
  const page = { thread_id: THREAD_ID, source_view_id: original.source_view_id,
    source_view_revision: 1, projection_epoch: 1, items: [original], internal_executions: [],
    before_cursor: "older", after_cursor: "newer", has_before: true, has_after: true };
  const timeline = applyTurnHistoryPage(createSessionTurnTimeline(SCOPE_KEY), page, "around");
  const incoming = { ...original, revision: 2, source_view_revision: 2, final_response: "", response_items: [notice],
    user_messages: [...original.user_messages, { message_id: steer.message_id, content: "补充要求", attachments: [], created_at: steer.created_at, steer }] };
  const merged = applyTurnInputHistory(timeline, { ...page, items: [incoming], source_view_revision: 2 });
  expect(merged.turnsById.input.user_messages).toEqual(incoming.user_messages);
  expect(merged.turnsById.input).toMatchObject({ final_response: original.final_response });
  expect(merged.turnsById.input.response_items).toEqual([response, notice]);
  const updated = applyTurnInputHistory(merged, { ...page, items: [{ ...incoming, response_items: [
    { ...notice, context_before_item_id: "next-output" },
  ] }] });
  expect(updated.turnsById.input.response_items).toEqual([response, { ...notice, context_before_item_id: "next-output" }]);
  expect([merged.beforeCursor, merged.afterCursor, merged.historyViewRevision, merged.turnsById.input.revision])
    .toEqual(["older", "newer", 1, 1]);
  const stale = { ...incoming, user_messages: incoming.user_messages.map(input => "steer" in input
    ? { ...input, steer: { ...steer, status: "pending", revision: 7 } } : input) };
  expect(applyTurnInputHistory(merged, { ...page, items: [stale] }).turnsById.input.user_messages?.at(-1)?.steer).toEqual(steer);
  const evicted = { ...timeline, turnsById: { input: { ...original, user_messages: [], bodyEvicted: true as const } } };
  expect(applyTurnInputHistory(evicted, { ...page, items: [incoming] }).turnsById.input).toBe(evicted.turnsById.input);
});
