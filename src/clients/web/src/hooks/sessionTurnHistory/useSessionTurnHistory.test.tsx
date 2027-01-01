import type { SetAppState } from "../contentViewLoaderTypes";
import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { partialBootstrapPollDelay } from "./bootstrap";
import type { TurnHistoryLoadRequestPayload } from "../../api/session/sessionTurnHistory";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { sessionScopeKey } from "../../state/session/sessionScope";
import {
  createSessionTurnTimeline,
  upsertTurns,
} from "../../state/session/turnTimeline";
import {
  HISTORY_SOURCE_BINDING,
  SESSION_ID,
  THREAD_ID,
  SCOPE_KEY,
  WORKSPACE_KEY,
  WORKSPACE_OWNER,
  appState, emptyPendingResponse,
  bootstrap,
  emptyHistoryPageResponse,
  installWindow,
  originalFetch,
  restoreTurnHistoryTestGlobals,
  turnDetail,
  wait,
} from "./testFixtures";
import { useSessionTurnHistory } from "./useSessionTurnHistory";
import { getConversationsForSession } from "../../state/conversations";

afterEach(() => {
  restoreTurnHistoryTestGlobals();
});

test("并发展开普通 Turn 的同一旧快照只发一次补读，保留主历史游标", async () => {
  installWindow(0);
  let current = appState();
  let history!: ReturnType<typeof useSessionTurnHistory>;
  let revision = 1;
  const reads: TurnHistoryLoadRequestPayload[] = [];
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), "http://127.0.0.1").pathname;
    if (path.endsWith("/local-credential")) return Response.json({data: {token: "turn-binding"}});
    if (path.endsWith("/pending-requests")) return emptyPendingResponse();
    if (path.endsWith("/bootstrap")) return Response.json({
      code: 0, message: "ok", request_id: "turn-binding-bootstrap", data: bootstrap("ready", 1),
    });
    if (!path.endsWith("/history")) throw new Error(`未声明的请求: ${path}`);
    const request = JSON.parse(String(args[1]?.body));
    reads.push(request);
    if (request.source_view_revision && request.source_view_revision !== revision) {
      return Response.json({detail: {code: "stale_turn_cursor", session_id: SESSION_ID,
        cursor_epoch: 1, current_epoch: 1, reason: "history_view_revision", cursor_history_view_revision: request.source_view_revision,
        current_history_view_revision: revision, message: "视图已改变"}}, {status: 409});
    }
    const binding = {source_view_id: `view-${revision}`, source_view_revision: revision};
    return Response.json({code: 0, message: "ok", request_id: "turn-binding-history",
      data: {thread_id: THREAD_ID, ...binding, projection_epoch: 1,
        items: [{...turnDetail(revision), ...binding, revision}], before_cursor: "main-older", has_before: true}});
  }, {preconnect: originalFetch.preconnect});
  const timeline = () => current.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null;
  function Harness() {
    const [state, updateState] = React.useState(appState);
    current = state;
    history = useSessionTurnHistory({apiPort: 0, sessionId: SESSION_ID, threadId: THREAD_ID,
      workspaceId: WORKSPACE_KEY, sessionCacheKey: SCOPE_KEY, reloadNonce: 0,
      getCurrentTimeline: timeline, setState: updateState});
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness />); await wait(60); });
    expect(timeline()?.beforeCursor).toBe("main-older");
    reads.length = 0;
    revision = 2;
    const loadOutline = () => history.loadTurnDetails(["job_latest"], null, false, ["activity_outline"],
      undefined, {sourceViewId: "view-1", sourceViewRevision: 1, beforeCursor: "outline-older"});
    await act(async () => { await Promise.all([loadOutline(), loadOutline()]); });
    expect(reads).toEqual([
      {direction: "before", turn_ids: ["job_latest"], cursor: "outline-older",
        source_view_id: "view-1", source_view_revision: 1, include: ["activity_outline"]},
      {direction: "around", turn_ids: ["job_latest"]},
      {direction: "tail", turn_ids: ["job_latest"], source_view_id: "view-2", source_view_revision: 2, include: ["activity_outline"]},
    ]);
    expect(timeline()?.turnsById.job_latest.source_view_revision).toBe(2);
    expect(timeline()?.beforeCursor).toBe("main-older");
    expect(timeline()?.error).toBeNull();
  } finally { act(() => renderer?.unmount()); }
});

test("冻结轮廓只对同代版本冲突有界重取，撤权、删除中和真实错误立即报告", async () => {
  installWindow(0);
  let current = appState();
  let history!: ReturnType<typeof useSessionTurnHistory>;
  let revision = 1;
  let status = 409;
  let conflict = false;
  let denied = 0;
  const attempts: number[] = [];
  const timeline = () => current.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null;
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), "http://127.0.0.1").pathname;
    if (path.endsWith("/local-credential")) return Response.json({data: {token: "turn-binding"}});
    if (path.endsWith("/pending-requests")) return emptyPendingResponse();
    if (path.endsWith("/bootstrap")) return Response.json({ request_id: "test-binding-bootstrap", code: 0, message: "ok", data: bootstrap("ready", 1) });
    if (!path.endsWith("/history")) throw new Error(path);
    const query = JSON.parse(String(args[1]?.body));
    if (query.source_view_revision) {
      attempts.push(query.source_view_revision);
      if (conflict) {
        const detail = { code: "stale_turn_cursor", session_id: SESSION_ID, cursor_epoch: 1, current_epoch: 1,
          reason: "history_view_revision", cursor_history_view_revision: query.source_view_revision,
          current_history_view_revision: ++revision, message: "版本冲突" };
        return Response.json({ detail }, { status: 409, headers: { "X-Request-ID": "conflict-" + revision } });
      }
      if (status !== 200) return Response.json({ detail: { code: "session_deletion_pending" } }, { status });
    }
    const binding = { source_view_id: "view-" + revision, source_view_revision: revision };
    return Response.json({ request_id: "test-history", code: 0, message: "ok", data: { thread_id: THREAD_ID, ...binding, projection_epoch: 1,
      items: [{ ...turnDetail(revision), ...binding, revision }] } });
  }, { preconnect: originalFetch.preconnect });
  function Harness() {
    const [state, setState] = React.useState(appState);
    current = state;
    history = useSessionTurnHistory({ apiPort: 0, sessionId: SESSION_ID, threadId: THREAD_ID, workspaceId: WORKSPACE_KEY,
      sessionCacheKey: SCOPE_KEY, getCurrentTimeline: timeline, reloadNonce: 0, setState, onAccessDenied: () => { denied++; } });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness />); await wait(60); });
    const read = () => history.loadTurnDetails(["job_latest"], null, false, ["activity_outline"], undefined,
      { sourceViewId: "view-1", sourceViewRevision: 1 });
    for (status of [409, 403, 500]) {
      await expect(read()).rejects.toThrow();
    }
    expect(attempts.splice(0)).toEqual([1, 1, 1]);
    expect(denied).toBe(1);
    conflict = true;
    await expect(read()).rejects.toThrow(/conflict-6/);
    expect(attempts).toEqual([1, 2, 3, 4, 5]);
    expect(timeline()?.historyViewRevision).toBe(1);
    conflict = false;
    status = 200;
    await act(async () => { await read(); });
    expect(attempts.length).toBe(6);
  } finally { act(() => renderer?.unmount()); }
});


test("execution 正文按最多四项补读，旧绑定从同一 execution 恢复", async () => {
  installWindow(0);
  let current = appState();
  let history!: ReturnType<typeof useSessionTurnHistory>;
  const batches: string[][] = [];
  const refreshes: string[] = [];
  let pageRevision = 1;
  let bodyUnavailable = false;
  const execution = { execution_id: "execution-window", job_id: "execution-job", session_id: SESSION_ID,
    thread_id: THREAD_ID, status: "completed", created_at: "2026-07-28T00:00:00Z", updated_at: "2026-07-28T00:00:01Z",
    response_items: Array.from({ length: 6 }, (_, index) => ({ id: `response-${index}`, kind: "text" as const,
      projection: "detail" as const, text: `report-${index}`, source: { message_sequence: index + 1,
        item_id: `execution-item-${index}`, item_sequence: index + 1, logical_item_ordinal: index } })) };
  const toolPart = { id: "tool-result", kind: "tool_result", projection: "detail", result: "large tool output",
    source: { message_sequence: 7, item_id: "tool-result", item_sequence: 7, logical_item_ordinal: 6 } } as const;
  const retainedIds = (page: typeof execution, ids: string[] | undefined) => ids
    ? page.response_items.filter(part => ids.includes(part.source.item_id)) : page.response_items;
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), "http://127.0.0.1").pathname;
    if (path.endsWith("/local-credential")) return Response.json({ data: { token: "execution-body-window" } });
    if (path.endsWith("/pending-requests")) return emptyPendingResponse();
    if (path.endsWith("/bootstrap")) return Response.json({ code: 0, message: "ok", request_id: "body-bootstrap", data: bootstrap("ready", 1) });
    if (!path.endsWith("/history")) throw new Error(`未声明的请求: ${path}`);
    const request = JSON.parse(String(args[1]?.body));
    const ids: string[] | undefined = request.item_ids;
    if (ids) {
      expect(request.execution_id).toBe(execution.execution_id);
      expect(request.cursor).toBeUndefined();
      expect(request.include).toEqual(["internal", "assistant"]);
      expect(ids).not.toContain(toolPart.source.item_id);
      batches.push(ids);
      if (bodyUnavailable) return Response.json({ detail: "execution 正文暂时不可读" }, { status: 500 });
      if (request.source_view_revision !== pageRevision) {
        return Response.json({ detail: { code: "stale_turn_cursor", session_id: SESSION_ID,
          cursor_epoch: 1, current_epoch: 1, reason: "history_view_revision", cursor_history_view_revision: request.source_view_revision,
          current_history_view_revision: pageRevision, message: "视图已改变" } }, {status: 409});
      }
    } else if (request.execution_id) {
      refreshes.push(request.execution_id);
    }
    return Response.json({ code: 0, message: "ok", request_id: "body-history", data: { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING,
      source_view_revision: pageRevision, projection_epoch: 1, items: [], internal_executions: [{ ...execution,
        response_items: ids ? retainedIds(execution, ids) : [...execution.response_items, toolPart] }],
      before_cursor: ids ? null : "frozen-older", has_before: !ids } });
  }, { preconnect: originalFetch.preconnect });
  const getTimeline = () => current.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null;
  function Harness() {
    const [state, updateState] = React.useState(appState);
    current = state;
    history = useSessionTurnHistory({ apiPort: 0, sessionId: SESSION_ID, threadId: THREAD_ID,
      workspaceId: WORKSPACE_KEY, sessionCacheKey: SCOPE_KEY, reloadNonce: 0,
      getCurrentTimeline: getTimeline, setState: updateState });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness />); await wait(60); });
    await act(async () => { await history.retainTurnBodies([], []); });
    expect(current.turnTimelinesByThreadScope.get(SCOPE_KEY)!.internalExecutions[0].response_items.every(part => part.bodyEvicted)).toBe(true);
    await act(async () => { await history.retainTurnBodies([], [...execution.response_items, toolPart].map(part => ({
      executionId: execution.execution_id, itemId: part.source.item_id }))); });
    expect(batches.map(ids => ids.length)).toEqual([4, 2]);
    const timeline = current.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
    expect(timeline.beforeCursor).toBe("frozen-older");
    expect(timeline.internalExecutions[0].response_items.filter(part => part.kind === "text").map(part => part.text)).toEqual(execution.response_items.map(part => part.text));
    expect(timeline.internalExecutions[0].response_items.find(part => part.id === toolPart.id)?.result).toBeUndefined();
    await act(async () => { await history.retainTurnBodies([], []); });
    pageRevision = 2;
    const window = execution.response_items.map(part => ({ executionId: execution.execution_id, itemId: part.source.item_id }));
    await act(async () => { await history.retainTurnBodies([], window); });
    const refreshed = getTimeline()!;
    expect(refreshes.length).toBeGreaterThan(0);
    expect(new Set(refreshes)).toEqual(new Set([execution.execution_id]));
    expect(refreshed.generation).toBe(timeline.generation);
    expect(refreshed.historyViewRevision).toBe(2);
    expect(refreshed.beforeCursor).toBe("frozen-older");
    expect(refreshed.error).toBeNull();
    expect(refreshed.internalExecutions[0].response_items.filter(part => part.kind === "text").map(part => part.text)).toEqual(execution.response_items.map(part => part.text));
    await act(async () => { await history.retainTurnBodies([], []); });
    bodyUnavailable = true;
    await act(async () => { await history.retainTurnBodies([], window); });
    expect(getTimeline()?.error).toContain("execution 正文暂时不可读");
    expect(getTimeline()?.phase).toBe("ready");
    expect(getTimeline()?.beforeCursor).toBe("frozen-older");
  } finally { act(() => renderer?.unmount()); }
});

test("滚动到新窗口后旧窗口不能接着发第二批正文回补", async () => {
  installWindow(0);
  let current = appState();
  let history!: ReturnType<typeof useSessionTurnHistory>;
  const timeline = () => current.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null;
  const reads: string[][] = [];
  const first = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), "http://127.0.0.1").pathname;
    if (path.endsWith("/local-credential")) return Response.json({ data: { token: "window" } });
    if (path.endsWith("/pending-requests")) return emptyPendingResponse();
    if (path.endsWith("/bootstrap")) return Response.json({ code: 0, request_id: "bootstrap-window", data: bootstrap("ready", 1) });
    if (!path.endsWith("/history")) throw new Error(`未声明的请求: ${path}`);
    const ids = JSON.parse(String(args[1]?.body)).turn_ids;
    if (ids) {
      reads.push(ids);
      first.resolve();
      await release.promise;
    }
    return emptyHistoryPageResponse("window");
  }, { preconnect: originalFetch.preconnect });
  function Harness() {
    history = useSessionTurnHistory({ apiPort: 0, sessionId: SESSION_ID, threadId: THREAD_ID,
      workspaceId: WORKSPACE_KEY, sessionCacheKey: SCOPE_KEY, reloadNonce: 0, getCurrentTimeline: timeline,
      setState: update => { current = typeof update === "function" ? update(current) : update; } });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness />); await wait(60); });
    const ids = ["a", "b", "c", "d", "e", "f"];
    const state = timeline()!;
    for (const [ordinal, id] of ids.entries()) {
      state.turnsById[id] = { ...turnDetail(1), ordinal, turn_id: id, bodyEvicted: true };
    }
    state.orderedTurnIds = ids;
    const previous = history.retainTurnBodies(ids);
    await first.promise;
    await history.retainTurnBodies([]);
    release.resolve();
    await previous;
    expect(reads).toEqual([ids.slice(0, 4)]);
  } finally {
    release.resolve();
    act(() => renderer.unmount());
  }
});

describe("useSessionTurnHistory partial bootstrap", () => {
  test("详情超时保留已初始化时间线的订阅资格，后续详情成功可清除错误", async () => {
    installWindow(0);
    let current = appState();
    let failDetails = false;
    let history!: ReturnType<typeof useSessionTurnHistory>;
    globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
      const path = new URL(String(args[0]), "http://127.0.0.1").pathname;
      if (path.endsWith("/local-credential")) return Response.json({ data: { token: "history-detail-failure" } });
      if (path.endsWith("/pending-requests")) return emptyPendingResponse();
      if (path.endsWith("/bootstrap")) return Response.json({ code: 0, message: "ok", request_id: "detail-bootstrap", data: bootstrap("ready", 1) });
      if (!path.endsWith("/history")) throw new Error(`未声明的请求: ${path}`);
      if (failDetails) throw new Error(`请求超时: ${path}`);
      return Response.json({ code: 0, message: "ok", request_id: "detail-history", data: { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING,
        projection_epoch: 1, items: [turnDetail(1)] } });
    }, { preconnect: originalFetch.preconnect });
    function Harness(): React.ReactNode {
      history = useSessionTurnHistory({ apiPort: 0, sessionId: SESSION_ID, threadId: THREAD_ID,
        workspaceId: WORKSPACE_KEY, sessionCacheKey: SCOPE_KEY, reloadNonce: 0,
        getCurrentTimeline: () => current.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        setState: update => { current = typeof update === "function" ? update(current) : update; } });
      return null;
    }
    let renderer!: ReactTestRenderer;
    try {
      await act(async () => { renderer = create(<Harness />); await wait(60); });
      expect(current.turnTimelinesByThreadScope.get(SCOPE_KEY)?.phase).toBe("ready");
      failDetails = true;
      await act(async () => {
        await expect(history.loadTurnDetails(["job_latest"])).rejects.toThrow("请求超时");
      });
      const failed = current.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
      expect(failed.phase).toBe("ready");
      expect(failed.eventCursor).toBe("event-1");
      expect(failed.error).toContain("请求超时");
      failDetails = false;
      await act(async () => { await history.loadTurnDetails(["job_latest"]); });
      expect(current.turnTimelinesByThreadScope.get(SCOPE_KEY)?.error).toBeNull();
    } finally { act(() => renderer.unmount()); }
  });
  test("同一 Session 的显式 Thread 在同源端口分别初始化、分页与水合", async () => {
    installWindow(0);
    const threads = [THREAD_ID, "thr_018f0000000070008000000000000002"];
    const states = threads.map(() => appState());
    const readers: Array<ReturnType<typeof useSessionTurnHistory>> = [];
    const requests: Array<{ path: string; thread: string | null; direction?: string }> = [];
    globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
      const url = new URL(String(args[0]), "http://127.0.0.1");
      if (url.pathname === "/api/gateway/auth/local-credential") return Response.json({ data: { token: "explicit-thread-token" } });
      const thread = url.searchParams.get("thread_id") ?? threads.find((id) => url.pathname.includes(`/threads/${id}/`)) ?? null;
      const body = args[1]?.body ? JSON.parse(String(args[1].body)) : null;
      requests.push({ path: url.pathname, thread, ...(body ? { direction: body.direction } : {}) });
      if (url.pathname.endsWith("/pending-requests")) {
        if (!thread) throw new Error("pending 请求缺少精确 Thread");
        return emptyPendingResponse(thread);
      }
      if (url.pathname.endsWith("/bootstrap")) return Response.json({ code: 0, message: "ok", request_id: "bootstrap-thread", data: { ...bootstrap("ready", 1), thread_id: thread, latest_turn: null } });
      if (url.pathname.endsWith("/history")) return Response.json({ code: 0, message: "ok", request_id: "history-thread", data: { thread_id: thread, ...HISTORY_SOURCE_BINDING, projection_epoch: 1, items: [turnDetail(1)], internal_executions: [], before_cursor: "older", has_before: true } });
      throw new Error(`未声明的精确 Thread 请求: ${url}`);
    }, { preconnect: originalFetch.preconnect });
    function Harness({ index }: { index: number }): React.ReactNode {
      const key = `${SCOPE_KEY}::${threads[index]}`;
      readers[index] = useSessionTurnHistory({ apiPort: 0, sessionId: SESSION_ID, threadId: threads[index], workspaceId: WORKSPACE_KEY,
        sessionCacheKey: key, getCurrentTimeline: () => states[index].turnTimelinesByThreadScope.get(key) ?? null,
        reloadNonce: 0, setState: (update) => { states[index] = typeof update === "function" ? update(states[index]) : update; } });
      return null;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<><Harness index={0} /><Harness index={1} /></>); await wait(60); });
    for (let index = 0; index < threads.length; index++) {
      const key = `${SCOPE_KEY}::${threads[index]}`;
      expect(states[index].turnTimelinesByThreadScope.get(key)?.threadId).toBe(threads[index]);
      await act(async () => { await readers[index].loadOlderTurns(); await readers[index].loadTurnDetails(["job_latest"], "explicit-thread-detail", true); });
      expect(requests.filter((request) => request.thread === threads[index]).map((request) => request.direction ?? (request.path.endsWith("/pending-requests") ? "pending" : "bootstrap"))).toEqual(["bootstrap", "pending", "tail", "before", "around"]);
    }
    expect(requests.every((request) => request.thread !== null)).toBe(true);
    act(() => renderer.unmount());
  });
  test.each([THREAD_ID, "thr_foreign_page"])("真实 bootstrap/page owner 经 %s 响应进入投影或明确拒绝", async (pageOwner) => {
    const apiPort = 9120;
    installWindow(apiPort);
    let current = appState();
    const paths: string[] = [];
    globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
      const path = new URL(String(args[0]), `http://127.0.0.1:${apiPort}`).pathname;
      if (path === "/api/gateway/auth/local-credential") return Response.json({ data: { token: "history-owner-token" } });
      paths.push(path);
      if (path.endsWith("/pending-requests")) return emptyPendingResponse();
      if (path.endsWith("/bootstrap")) return Response.json({ code: 0, message: "ok", request_id: "req_owner_bootstrap",
        data: { ...bootstrap("ready", 1), latest_turn: null } });
      if (path.endsWith("/history")) return Response.json({ code: 0, message: "ok", request_id: "req_owner_page",
        data: { thread_id: pageOwner, ...HISTORY_SOURCE_BINDING,
          projection_epoch: 1, items: [turnDetail(1)], internal_executions: [] } });
      throw new Error(`未声明的 owner 验证请求: ${path}`);
    }, { preconnect: originalFetch.preconnect });
    function Harness(): React.ReactNode {
      useSessionTurnHistory({ apiPort, sessionId: SESSION_ID, workspaceId: WORKSPACE_KEY,
        sessionCacheKey: SCOPE_KEY, getCurrentTimeline: () => current.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        reloadNonce: 0, setState: (update) => { current = typeof update === "function" ? update(current) : update; } });
      return null;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<Harness />); await wait(60); });
    const timeline = current.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
    expect(paths).toContain(`/api/v1/sessions/${SESSION_ID}/bootstrap`);
    expect(paths).toContain(`/api/v1/sessions/${SESSION_ID}/history`);
    expect(timeline.threadId).toBe(THREAD_ID);
    if (pageOwner === THREAD_ID) {
      expect(getConversationsForSession(SESSION_ID, current, SCOPE_KEY)[0]?.assistantMessages?.[0]?.thread_id).toBe(THREAD_ID);
      expect(timeline.error).toBeNull();
    } else {
      expect(timeline.orderedTurnIds).toEqual([]);
      expect(timeline.error).toContain("thread owner");
    }
    act(() => renderer.unmount());
  });

  test("进入新的会话 scope 会先丢弃旧缓存，避免水合已失效 Turn", async () => {
    const apiPort = 9114;
    installWindow(apiPort);
    let currentState = appState();
    currentState.turnTimelinesByThreadScope.set(
      SCOPE_KEY,
      upsertTurns(
        createSessionTurnTimeline(SCOPE_KEY),
        [turnDetail(1)],
      ),
    );
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_credential_scope_reset",
            data: { token: "turn-history-scope-reset-token" },
          });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_bootstrap_scope_reset",
            data: { ...bootstrap("ready", 1), latest_turn: null },
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_internal_only_history",
            data: {
              thread_id: THREAD_ID,
              ...HISTORY_SOURCE_BINDING,
              items: [],
              internal_executions: [{
                execution_id: "execution-internal-only",
                job_id: "job-internal-only",
                session_id: SESSION_ID,
                thread_id: THREAD_ID,
                status: "completed",
                created_at: "2026-07-28T00:00:00Z",
                updated_at: "2026-07-28T00:00:00Z",
                response_items: [],
              }],
              projection_epoch: 1,
            },
          });
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness({ reloadNonce = 0 }: { reloadNonce?: number }): React.ReactNode {
      useSessionTurnHistory({
        apiPort,
        sessionId: SESSION_ID,
        workspaceId: WORKSPACE_KEY,
        sessionCacheKey: SCOPE_KEY,
        getCurrentTimeline: () => currentState.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        reloadNonce,
        setState: (update) => {
          currentState = typeof update === "function" ? update(currentState) : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness />);
      await wait(30);
    });

    const timeline = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY);
    expect(timeline?.orderedTurnIds).toEqual([]);
    expect(timeline?.turnsById.job_latest).toBeUndefined();
    expect(timeline?.internalExecutions.map(({ execution_id }) => execution_id)).toEqual([
      "execution-internal-only",
    ]);

    // 显式刷新也必须从空 context window 开始，不能把已经失效的旧 Turn
    // 带回下一次详情水合。
    currentState.turnTimelinesByThreadScope.set(
      SCOPE_KEY,
      upsertTurns(createSessionTurnTimeline(SCOPE_KEY), [turnDetail(1)]),
    );
    await act(async () => {
      renderer!.update(<Harness reloadNonce={1} />);
      await wait(30);
    });
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.orderedTurnIds)
      .toEqual([]);
    act(() => renderer!.unmount());
  });

  test("切换到已就绪的历史缓存不再请求 bootstrap", async () => {
    const apiPort = 9116;
    const cachedWorkspaceKey = gatewayWorkspaceKey({ ...WORKSPACE_OWNER, workspace_id: "00000000-0000-4000-8000-000000000002" });
    const cachedScopeKey = sessionScopeKey(cachedWorkspaceKey, SESSION_ID);
    installWindow(apiPort);
    let currentScopeKey = SCOPE_KEY;
    let currentState = appState();
    let bootstrapCalls = 0;
    currentState.turnTimelinesByThreadScope.set(
      cachedScopeKey,
      {
        ...upsertTurns(
          createSessionTurnTimeline(cachedScopeKey),
          [turnDetail(1)],
        ),
        phase: "ready",
        eventCursor: "event-cached",
        projectionEpoch: 1,
        projectionState: "ready",
      },
    );
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_credential_cached_history",
            data: { token: "turn-history-cached-token" },
          });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          bootstrapCalls += 1;
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_bootstrap_cached_history",
            data: { ...bootstrap("ready", 1), latest_turn: null },
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          return emptyHistoryPageResponse("req_history_cached_history");
        }
        throw new Error(`缓存命中测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness({ scopeKey, workspaceId }: {
      scopeKey: string;
      workspaceId: string;
    }): React.ReactNode {
      useSessionTurnHistory({
        apiPort,
        sessionId: SESSION_ID,
        workspaceId,
        sessionCacheKey: scopeKey,
        getCurrentTimeline: () => currentState.turnTimelinesByThreadScope.get(currentScopeKey) ?? null,
        reloadNonce: 0,
        setState: (update) => {
          currentState = typeof update === "function" ? update(currentState) : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness scopeKey={SCOPE_KEY} workspaceId={WORKSPACE_KEY} />);
      await wait(80);
    });
    expect(bootstrapCalls).toBe(1);

    currentScopeKey = cachedScopeKey;
    await act(async () => {
      renderer!.update(
        <Harness scopeKey={cachedScopeKey} workspaceId={cachedWorkspaceKey} />,
      );
      await wait(80);
    });

    expect(bootstrapCalls).toBe(1);
    expect(currentState.turnTimelinesByThreadScope.get(cachedScopeKey)?.phase).toBe("ready");
    expect(currentState.status).toBe("已从本地缓存恢复会话");
    act(() => renderer!.unmount());
  });

  test.each([true, false])("around取消%s时切owner再回访缓存仍可双向加载，旧响应不清新请求", async (settlesOnAbort) => {
    const apiPort = 9150;
    const otherWorkspaceKey = gatewayWorkspaceKey({ ...WORKSPACE_OWNER, workspace_id: "00000000-0000-4000-8000-000000000003" });
    const otherScopeKey = sessionScopeKey(otherWorkspaceKey, SESSION_ID);
    installWindow(apiPort);
    let currentScopeKey = SCOPE_KEY;
    let currentState = appState();
    currentState.turnTimelinesByThreadScope.set(otherScopeKey, {
      ...createSessionTurnTimeline(otherScopeKey), threadId: "thread-other-cached",
      phase: "ready", projectionEpoch: 1,
    });
    let history!: ReturnType<typeof useSessionTurnHistory>;
    let bootstrapCalls = 0;
    let resolveAround!: (response: Response) => void;
    let markAroundReached!: () => void;
    const aroundReached = new Promise<void>((resolve) => { markAroundReached = resolve; });
    let aroundSignal: AbortSignal | null | undefined;
    let resolveAfter!: (response: Response) => void;
    let markAfterReached!: () => void;
    const afterReached = new Promise<void>((resolve) => { markAfterReached = resolve; });
    const directionalRequests: Array<Record<string, unknown>> = [];
    const pageResponse = () => Response.json({ code: 0, message: "ok", request_id: "request-return-page", data: {
      thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING, items: [], internal_executions: [], projection_epoch: 1,
    } });
    globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
      const [input, init] = args;
      const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
      if (path === "/api/gateway/auth/local-credential") return Response.json({ data: { token: "history-return-token" } });
      if (path.endsWith("/pending-requests")) return emptyPendingResponse();
      if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
        bootstrapCalls += 1;
        return Response.json({ code: 0, message: "ok", request_id: "request-return-bootstrap", data: {
          ...bootstrap("ready", 1), latest_turn: null,
        } });
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/threads/${THREAD_ID}/history`) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        if (body.anchor_turn_id === "job_latest") return Response.json({ code: 0, message: "ok", request_id: "request-return-around", data: {
          thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING, items: [turnDetail(1)], internal_executions: [], projection_epoch: 1,
          has_before: true, before_cursor: "before-return", has_after: true, after_cursor: "after-return",
        } });
        aroundSignal = init?.signal;
        return new Promise<Response>((resolve, reject) => {
          resolveAround = resolve;
          if (settlesOnAbort) aroundSignal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
          markAroundReached();
        });
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        if (body.direction === "tail") return Response.json({ code: 0, message: "ok", request_id: "request-return-tail", data: {
          thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING, items: [turnDetail(1)], internal_executions: [], projection_epoch: 1,
          has_before: true, before_cursor: "before-return",
        } });
        directionalRequests.push(body);
        if (body.direction === "after") return new Promise<Response>((resolve) => { resolveAfter = resolve; markAfterReached(); });
        if (body.direction === "before") return pageResponse();
      }
      throw new Error(`回访缓存测试收到未预期请求: ${path}`);
    }, { preconnect: originalFetch.preconnect });
    const readTimeline = () => currentState.turnTimelinesByThreadScope.get(currentScopeKey) ?? null;
    const updateState: SetAppState = update => {
      currentState = typeof update === "function" ? update(currentState) : update;
    };
    function Harness({ scopeKey, workspaceId }: { scopeKey: string; workspaceId: string }): React.ReactNode {
      history = useSessionTurnHistory({ apiPort, sessionId: SESSION_ID, workspaceId, sessionCacheKey: scopeKey,
        getCurrentTimeline: readTimeline,
        reloadNonce: 0, setState: updateState });
      return null;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<Harness scopeKey={SCOPE_KEY} workspaceId={WORKSPACE_KEY} />); await wait(60); });
    await act(async () => { await history.loadAroundTurn("job_latest"); });
    const before = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
    expect(before.phase).toBe("ready");
    expect(before.orderedTurnIds).toEqual(["job_latest"]);
    let aroundOutcome!: Promise<unknown>;
    await act(async () => {
      aroundOutcome = history.loadAroundTurn("turn-old-target").then(() => null, (error: unknown) => error);
      await aroundReached;
    });
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingBefore).toBe(true);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingAfter).toBe(true);
    currentScopeKey = otherScopeKey;
    currentState.currentSessionWorkspaceId = otherWorkspaceKey;
    await act(async () => { renderer.update(<Harness scopeKey={otherScopeKey} workspaceId={otherWorkspaceKey} />); await wait(0); });
    expect(aroundSignal?.aborted).toBe(true);
    expect(currentState.turnTimelinesByThreadScope.get(otherScopeKey)?.generation).toBe(2);
    if (settlesOnAbort) {
      expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingBefore).toBe(false);
      expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingAfter).toBe(false);
    }
    currentScopeKey = SCOPE_KEY;
    currentState.currentSessionWorkspaceId = WORKSPACE_KEY;
    await act(async () => { renderer.update(<Harness scopeKey={SCOPE_KEY} workspaceId={WORKSPACE_KEY} />); await wait(0); });
    const returned = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
    expect(bootstrapCalls).toBe(1);
    expect(returned.generation).toBe(3);
    expect(returned.phase).toBe("ready");
    expect(returned.loadingBefore).toBe(false);
    expect(returned.loadingAfter).toBe(false);
    expect(returned.turnsById).toBe(before.turnsById);
    expect(returned.summaryTurnsById).toBe(before.summaryTurnsById);
    expect(returned.detailAccessOrder).toBe(before.detailAccessOrder);
    let afterOutcome!: Promise<void>;
    await act(async () => { afterOutcome = history.loadNewerTurns(); await afterReached; });
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingAfter).toBe(true);
    await act(async () => { resolveAround(pageResponse()); await aroundOutcome; });
    expect(await aroundOutcome).toBeInstanceOf(Error);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.generation).toBe(3);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingAfter).toBe(true);
    await act(async () => { resolveAfter(pageResponse()); await afterOutcome; await history.loadOlderTurns(); });
    expect(directionalRequests).toEqual([
      { direction: "after", cursor: "after-return", turns: 3 },
      { direction: "before", cursor: "before-return", turns: 3 },
    ]);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingBefore).toBe(false);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.loadingAfter).toBe(false);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.orderedTurnIds).toEqual(before.orderedTurnIds);
    act(() => renderer.unmount());
  });

  test("轮询直到 ready，且 epoch 切换会重新水合相同 revision 的最新 Turn", async () => {
    const apiPort = 9107;
    installWindow(apiPort);
    let currentState = appState();
    let bootstrapCalls = 0;
    let bootstrapInFlight = 0;
    let maxBootstrapInFlight = 0;
    let detailCalls = 0;
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_credential",
            data: { token: "turn-history-test-token" },
          });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          bootstrapCalls += 1;
          bootstrapInFlight += 1;
          maxBootstrapInFlight = Math.max(maxBootstrapInFlight, bootstrapInFlight);
          await wait(10);
          bootstrapInFlight -= 1;
          const payload = bootstrapCalls === 1
            ? bootstrap("partial", 1)
            : bootstrap("ready", 2);
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_bootstrap_${bootstrapCalls}`,
            data: payload,
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          detailCalls += 1;
          const detailRequestNumber = detailCalls;
          if (detailRequestNumber === 1) {
            await wait(330);
          }
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_details_${detailRequestNumber}`,
            data: {
              thread_id: THREAD_ID,
              ...HISTORY_SOURCE_BINDING,
              items: [turnDetail(detailRequestNumber)],
              projection_epoch: detailRequestNumber,
            },
          });
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      useSessionTurnHistory({
        apiPort,
        sessionId: SESSION_ID,
        workspaceId: WORKSPACE_KEY,
        sessionCacheKey: SCOPE_KEY,
        getCurrentTimeline: () => currentState.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        reloadNonce: 0,
        setState: (update) => {
          currentState = typeof update === "function" ? update(currentState) : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness />);
      await wait(360);
    });

    const timeline = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY);
    expect(bootstrapCalls).toBe(2);
    expect(maxBootstrapInFlight).toBe(1);
    expect(detailCalls).toBe(2);
    expect(timeline?.projectionState).toBe("ready");
    expect(timeline?.projectionEpoch).toBe(2);
    expect(timeline?.turnsById.job_latest.items_view).toBe("full");
    expect(
      timeline?.turnsById.job_latest
      && "final_response" in timeline.turnsById.job_latest
        ? timeline.turnsById.job_latest.final_response
        : null,
    ).toBe("epoch 2 完整回复");
    expect(currentState.status).toBe("最新 Turn 已加载");
    act(() => renderer!.unmount());
  });

  test("卸载会清除 partial 的下一次轮询 timer", async () => {
    const apiPort = 9108;
    installWindow(apiPort);
    let currentState = appState();
    let bootstrapCalls = 0;
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_credential_cleanup",
            data: { token: "turn-history-cleanup-token" },
          });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          bootstrapCalls += 1;
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_partial_${bootstrapCalls}`,
            data: { ...bootstrap("partial", 1), latest_turn: null },
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          return emptyHistoryPageResponse("req_history_partial_cleanup");
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      useSessionTurnHistory({
        apiPort,
        sessionId: SESSION_ID,
        workspaceId: WORKSPACE_KEY,
        sessionCacheKey: SCOPE_KEY,
        getCurrentTimeline: () => currentState.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        reloadNonce: 0,
        setState: (update) => {
          currentState = typeof update === "function" ? update(currentState) : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness />);
      await wait(30);
    });
    act(() => renderer!.unmount());
    await wait(partialBootstrapPollDelay(0) + 50);

    expect(bootstrapCalls).toBe(1);
  });

  test("重新加载会取消旧 scope 的详情和历史分页请求", async () => {
    const apiPort = 9113;
    installWindow(apiPort);
    let currentState = appState();
    let history: ReturnType<typeof useSessionTurnHistory> | null = null;
    let bootstrapCalls = 0;
    const requestSignals: {
      detail: AbortSignal | null;
      page: AbortSignal | null;
    } = { detail: null, page: null };
    let detailAbortObserved = false;
    let pageAbortObserved = false;

    const pendingUntilAbort = (
      signal: AbortSignal | null,
      onAbort: () => void,
    ): Promise<Response> => {
      if (!signal) throw new Error("Turn 历史请求缺少 AbortSignal");
      return new Promise<Response>((_resolve, reject) => {
        const rejectAbort = () => {
          onAbort();
          reject(new DOMException("aborted", "AbortError"));
        };
        if (signal.aborted) {
          rejectAbort();
          return;
        }
        signal.addEventListener("abort", rejectAbort, { once: true });
      });
    };

    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input, init] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_credential_abort",
            data: { token: "turn-history-abort-token" },
          });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          bootstrapCalls += 1;
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_bootstrap_abort_${bootstrapCalls}`,
            data: { ...bootstrap("ready", 1), latest_turn: null },
          });
        }
        if (
          path === `/api/v1/sessions/${SESSION_ID}/history`
          && JSON.parse(String(init?.body ?? "{}")).direction === "tail"
        ) {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_abort_initial_history",
            data: {
              thread_id: THREAD_ID,
              ...HISTORY_SOURCE_BINDING,
              items: [],
              internal_executions: [],
              before_cursor: "cursor_abort_before",
              has_before: true,
              projection_epoch: 1,
            },
          });
        }
        if (
          path === `/api/v1/sessions/${SESSION_ID}/history`
          && JSON.parse(String(init?.body ?? "{}")).direction === "before"
        ) {
          requestSignals.page = init?.signal ?? null;
          return pendingUntilAbort(requestSignals.page, () => {
            pageAbortObserved = true;
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          requestSignals.detail = init?.signal ?? null;
          return pendingUntilAbort(requestSignals.detail, () => {
            detailAbortObserved = true;
          });
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness({ reloadNonce }: { reloadNonce: number }): React.ReactNode {
      history = useSessionTurnHistory({
        apiPort,
        sessionId: SESSION_ID,
        workspaceId: WORKSPACE_KEY,
        sessionCacheKey: SCOPE_KEY,
        getCurrentTimeline: () => currentState.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        reloadNonce,
        setState: (update) => {
          currentState = typeof update === "function" ? update(currentState) : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness reloadNonce={0} />);
      await wait(30);
    });
    let detailRequest: Promise<void>;
    let pageRequest: Promise<void>;
    await act(async () => {
      detailRequest = history!.loadTurnDetails(["job_latest"]);
      pageRequest = history!.loadOlderTurns();
      await wait(20);
    });
    expect(requestSignals.detail?.aborted).toBe(false);
    expect(requestSignals.page?.aborted).toBe(false);

    await act(async () => {
      renderer!.update(<Harness reloadNonce={1} />);
      await wait(30);
    });
    await Promise.all([detailRequest!, pageRequest!]);

    expect(requestSignals.detail?.aborted).toBe(true);
    expect(requestSignals.page?.aborted).toBe(true);
    expect(detailAbortObserved).toBe(true);
    expect(pageAbortObserved).toBe(true);
    expect(bootstrapCalls).toBe(2);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.error).toBeNull();
    act(() => renderer!.unmount());
  });

  test("partial 轮询采用封顶的指数退避", () => {
    expect(partialBootstrapPollDelay(0)).toBe(250);
    expect(partialBootstrapPollDelay(1)).toBe(500);
    expect(partialBootstrapPollDelay(2)).toBe(1_000);
    expect(partialBootstrapPollDelay(20)).toBe(2_000);
  });
});
