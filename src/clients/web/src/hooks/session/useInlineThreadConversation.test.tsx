import { afterEach, expect, jest, test } from "bun:test";
import "fake-indexeddb/auto";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import { installSessionApiFetchMock as installFetchMock, unwrapSessionApiFetch, type SessionApiFetchHandler } from "../../api/session/sessionApiFetchMock";
import type { ChildThreadSummary, ComposerInputAccepted } from "../../types/backend";
import { gatewayWorkspaceKey, workspaceRequestKey, type WorkspaceOwner } from "../../api/workspaceIdentity";
import { loadMessageSubmissions, releaseMessageSubmission } from "../../state/messageSubmissions/storage";
import { useInlineThreadConversation } from "./useInlineThreadConversation";

const OWNER_A = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const OWNER_B = { ...OWNER_A, gatewayId: "gateway_00000000000040008000000000000002" };
const WORKSPACE_A = gatewayWorkspaceKey(OWNER_A);
const WORKSPACE_B = gatewayWorkspaceKey(OWNER_B);

const SESSION = "ses_019fca64740070008000000000000001";
useRealtimeSocket();
const HISTORY_FIELDS = ["user", "metadata", "reasoning_summary", "tool_summary", "final_response", "internal"];
const CHILDREN: ChildThreadSummary[] = [1, 2].map((index) => ({
  thread_id: `thr_019fca6474007000800000000000000${index}`,
  created_at: "2026-10-08T00:00:00Z", sort_at: "2026-10-08T00:00:00Z",
  activity: { thread_id: `thr_019fca6474007000800000000000000${index}`, status: "completed", paused: false }, archive_operation: undefined,
  report_execution_id: `execution-${index}`, report_turn_id: `report-turn-${index}`, report_status: "completed",
}));
let current: ReturnType<typeof useInlineThreadConversation>;
let renderer: ReactTestRenderer | null = null;
let renderCount = 0;
const response = (data: unknown) => Response.json({ code: 0, message: "ok", request_id: "req-child", data });
const history = (threadId: string) => ({
  thread_id: threadId, source_view_id: `view-${threadId}`, source_view_revision: 1,
  items: [], internal_executions: [], projection_epoch: 1, has_before: false,
});
const reportTurn = (turnId: string) => ({
  turn_id: turnId, session_id: SESSION, job_id: "job-report", ordinal: 1,
  status: "completed", created_at: "2026-10-08T00:00:00Z", updated_at: "2026-10-08T00:00:01Z",
  revision: 1, root_logical_item_ordinal: 0,
});
const reportPage = (threadId: string, turnId: string) => ({
  ...history(threadId), items: [reportTurn(turnId)],
});
function installSessionApiFetchMock(handler: SessionApiFetchHandler) {
  installFetchMock(request => {
    if (!request.path.endsWith("/events")) return handler(request);
    if (request.path.endsWith("/transcript/events")) {
      if (provideHistoryEvents) return handler(request);
      return new Response(new ReadableStream(), { headers: { "Content-Type": "application/x-ndjson" } });
    }
    const threadId = new URL(request.url).searchParams.get("thread_id");
    const sessionId = request.path.split("/").at(-3);
    return new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(JSON.stringify({
          type: "event", event: "thread_selection", id: null,
          data: {
            session_id: sessionId, thread_id: threadId, agent_id: "default", model_plan_id: "default",
            revision: 7, session_node_revision: 1, thread_catalog_revision: 1,
          },
        }) + "\n"));
      },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
  });
}

let provideHistoryEvents = false;
const acceptedMessage = (threadId: string, operationId: string, messageId: string): ComposerInputAccepted => ({
  operation_id: operationId, session_id: SESSION, thread_id: threadId, message_id: messageId,
  disposition: "queued", delivery: "after_execution", received_commit_id: 1, revision: 1,
  job_id: null, turn_id: null, execution_id: null, assembly_id: null,
});

function Harness({
  workspaceId = WORKSPACE_A,
  sessionId = SESSION,
  threads = CHILDREN,
  enabled = true,
}: {
  workspaceId?: string;
  sessionId?: string;
  threads?: ChildThreadSummary[];
  enabled?: boolean;
}) {
  renderCount += 1;
  current = useInlineThreadConversation({ apiPort: 49199, workspaceId, sessionId, threads, enabled });
  return null;
}

async function until(condition: () => boolean) {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (condition()) return;
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 1)); });
  }
  throw new Error("子线程状态未按预期收敛");
}

async function drainMicrotasks(): Promise<void> {
  for (let round = 0; round < 50; round += 1) await Promise.resolve();
}

afterEach(async () => {
  if (renderer) act(() => renderer?.unmount());
  renderer = null;
  renderCount = 0;
  provideHistoryEvents = false;
  jest.useRealTimers();
  unwrapSessionApiFetch();
  for (const workspaceKey of [WORKSPACE_A, WORKSPACE_B]) {
    for (const thread of CHILDREN) {
      const owner = { workspaceKey, sessionId: SESSION, threadId: thread.thread_id };
      for (const record of await loadMessageSubmissions(owner)) await releaseMessageSubmission(record);
    }
  }
});

test("fork 初选在新 owner 未解析时保留 owner，加载后可选择并关闭", () => {
  const forkOwner = { workspaceId: WORKSPACE_B, sessionId: "ses_fork" };
  const initialThread = CHILDREN[0]!.thread_id;
  act(() => { renderer = create(<Harness enabled={false} />); });
  act(() => current.selectThreadForOwner(forkOwner, initialThread));
  expect(current.selectionIntent).toBeNull();

  act(() => renderer!.update(<Harness {...forkOwner} threads={[]} enabled={false} />));
  expect(current.selectionIntent).toEqual({ ...forkOwner, threadId: initialThread, view: "history" });
  expect(current.selectedThread).toBeNull();

  act(() => renderer!.update(<Harness {...forkOwner} threads={CHILDREN} enabled={false} />));
  expect(current.selectedThread?.thread_id).toBe(initialThread);
  act(() => current.close());
  expect(current.selectionIntent).toBeNull();
});

test("首次发送和失败重试共用 child 的提交准入，离开后旧动作失效", async () => {
  const threadId = CHILDREN[0]!.thread_id;
  const revisions: number[] = [];
  installSessionApiFetchMock(({ path, init }) => {
    if (!path.endsWith("/messages")) return response(history(threadId));
    const request = JSON.parse(String(init?.body));
    revisions.push(request.selection_revision);
    return response(acceptedMessage(threadId, request.operation_id, "accepted-message"));
  });
  act(() => { renderer = create(<Harness enabled={false} />); });
  expect(current.submissionRecovery).toBeNull();

  act(() => current.selectThread(threadId));
  act(() => current.setDraft("等待确认后发送"));
  expect(current.submissionRecovery).toBeNull();
  act(() => renderer!.update(<Harness enabled />));
  expect(current.submissionRecovery).toMatchObject({
    port: 49199,
    owner: { workspaceKey: WORKSPACE_A, sessionId: SESSION, threadId },
    backendBlocked: true,
  });
  const requireWrite = current.submissionRecovery!.requireWrite;
  const send = current.send;
  expect(requireWrite).toThrow();
  await act(async () => { await send(); });
  expect(revisions).toEqual([]);
  expect(current.snapshot.draft).toBe("等待确认后发送");
  await until(() => current.submissionRecovery?.backendBlocked === false);
  expect(requireWrite).not.toThrow();
  await act(async () => { await current.send(); });
  expect(revisions).toEqual([7]);
  expect(current.snapshot.accepted?.message_id).toBe("accepted-message");

  act(() => renderer!.update(<Harness threads={[]} enabled />));
  expect(current.submissionRecovery).toBeNull();
  expect(requireWrite).toThrow();
});

test("冷历史和报告请求冻结 child owner，草稿和未读按 child 独立保存", async () => {
  const requests: { path: string; body: Record<string, unknown>; owner: WorkspaceOwner }[] = [];
  installSessionApiFetchMock(({ path, init }) => {
    const body = JSON.parse(String(init?.body));
    const threadId = path.split("/").slice(-2)[0]!;
    const headers = new Headers(init?.headers);
    requests.push({ path, body, owner: { gatewayId: headers.get("X-Backyard-Target-Gateway-Id")!, workspaceId: headers.get("X-Backyard-Workspace-Id")! } });
    return response(body.turn_ids ? reportPage(threadId, body.turn_ids[0]) : history(threadId));
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => current.snapshot.history !== null && current.submitBlocked === null);
  act(() => current.setDraft("child A 的草稿"));
  act(() => current.selectThread(CHILDREN[1]!.thread_id));
  await until(() => current.snapshot.history !== null);
  expect(current.snapshot.draft).toBe("");
  act(() => current.setDraft("child B 的草稿"));
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => !current.snapshot.loading);
  expect(current.snapshot.draft).toBe("child A 的草稿");
  expect(current.isUnread(CHILDREN[0]!)).toBe(true);
  let navigation!: ReturnType<typeof useInlineThreadConversation>;
  function NavigationMirror() {
    navigation = useInlineThreadConversation({ apiPort: 49199, workspaceId: WORKSPACE_A,
      sessionId: SESSION, threads: CHILDREN, enabled: false });
    return null;
  }
  let mirror!: ReactTestRenderer;
  act(() => { mirror = create(<NavigationMirror />); });
  try {
    expect(navigation.isUnread(CHILDREN[0]!)).toBe(true);
    await act(async () => { await current.openReport(); });
    expect(current.isUnread(CHILDREN[0]!)).toBe(false);
    expect(navigation.isUnread(CHILDREN[0]!)).toBe(false);
    expect(navigation.isUnread(CHILDREN[1]!)).toBe(true);
    await act(async () => { await current.refresh(); });
    await until(() => current.snapshot.view === "history" && !current.snapshot.loading);
    expect(current.selectionIntent?.view).toBe("history");
    const beforeReport = requests.length;
    act(() => current.openReport());
    await until(() => current.snapshot.view === "report" && !current.snapshot.loading);
    expect(requests).toHaveLength(beforeReport + 1);
    const relay = workspaceRequestKey({ ...OWNER_A, gatewayConnectionId: "relay" });
    act(() => renderer!.update(<Harness workspaceId={relay} />));
    await until(() => current.snapshot.view === "report" && !current.snapshot.loading);
    expect(current.snapshot.draft).toBe("child A 的草稿");
    expect(current.isUnread(CHILDREN[0]!)).toBe(false);
  } finally { act(() => mirror.unmount()); }
  expect(requests.every((request) => request.owner.gatewayId === OWNER_A.gatewayId
    && request.owner.workspaceId === OWNER_A.workspaceId && request.path.includes("/threads/thr_"))).toBe(true);
  expect(requests[requests.length - 1]!.body).toEqual({ direction: "tail", turn_ids: ["report-turn-1"], include: HISTORY_FIELDS });
});

test("历史变化通知先确认版本，失败恢复和手动刷新读取完整摘要", async () => {
  jest.useFakeTimers();
  provideHistoryEvents = true;
  let events!: ReadableStreamDefaultController<Uint8Array>;
  const notifyChanged = async () => {
    await act(async () => {
      events.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "transcript.history_version",
        id: null, data: { projection_epoch: historyEpoch, history_view_revision: historyRevision, active_turn_stream_id: null, stream_epoch: null },
      }) + "\n"));
      await drainMicrotasks();
      jest.advanceTimersByTime(120);
      await drainMicrotasks();
    });
  };
  let historyEpoch = 1;
  let historyRevision = 7;
  let pauseNext = false;
  let failNext = false;
  let completeRead!: (reply: Response) => void;
  const requests: { include: string[]; turns: number }[] = [];
  const page = (direction = "tail") => response({
    ...history(CHILDREN[0]!.thread_id), projection_epoch: historyEpoch, source_view_revision: historyRevision,
    ...(historyEpoch === 1 ? { items: [reportTurn(direction === "before" ? "older-turn" : "tail-turn")],
      has_before: direction === "tail", before_cursor: direction === "tail" ? "history-cursor" : undefined } : {}),
  });
  installSessionApiFetchMock(({ path, init }) => {
    if (path.endsWith("/transcript/events")) return new Response(new ReadableStream({
      start(controller) { events = controller; },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
    const query = JSON.parse(String(init?.body));
    requests.push(query);
    if (pauseNext) {
      pauseNext = false;
      return new Promise<Response>((resolve) => { completeRead = resolve; });
    }
    if (failNext) {
      failNext = false;
      return Response.json({ detail: "历史读取失败" }, { status: 503 });
    }
    return page(query.direction);
  });

  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await act(async () => { await drainMicrotasks(); });
  expect(current.snapshot.history?.source_view_revision).toBe(7);
  const fullRead = requests[0]!;
  expect(fullRead.include).toEqual(HISTORY_FIELDS);
  const initialHistory = current.snapshot.history;
  const renderedAfterInitialRead = renderCount;

  await act(async () => {
    jest.advanceTimersByTime(2_500);
    await drainMicrotasks();
  });
  expect(requests).toEqual([fullRead]);

  await notifyChanged();
  expect(requests).toEqual([fullRead]);
  expect(current.snapshot.history).toBe(initialHistory);
  expect(renderCount).toBe(renderedAfterInitialRead);

  historyRevision = 8;
  await notifyChanged();
  expect(requests).toEqual([fullRead, fullRead]);
  expect(current.snapshot.history?.source_view_revision).toBe(8);
  expect(renderCount).toBeGreaterThan(renderedAfterInitialRead);

  historyRevision = 9;
  failNext = true;
  await notifyChanged();
  expect(current.snapshot.error).toContain("历史读取失败");
  await notifyChanged();
  expect(requests.at(-1)).toEqual(fullRead);
  expect(current.snapshot.error).toBeNull();
  expect(current.snapshot.history?.source_view_revision).toBe(9);

  pauseNext = true;
  let manualRefresh!: Promise<void>;
  await act(async () => { manualRefresh = current.refresh(); await drainMicrotasks(); });
  expect(requests.at(-1)).toEqual(fullRead);
  expect(current.snapshot.loading).toBe(true);
  const stalePage = page();
  const readsInFlight = requests.length;
  historyRevision = 10;
  await notifyChanged();
  expect(requests).toHaveLength(readsInFlight);
  await act(async () => { completeRead(stalePage); await manualRefresh; await drainMicrotasks(); });
  expect(current.snapshot.loading).toBe(false);
  await act(async () => { jest.advanceTimersByTime(120); await drainMicrotasks(); });
  expect(requests).toHaveLength(readsInFlight + 1);
  expect(current.snapshot.history?.source_view_revision).toBe(10);

  await act(async () => { await current.loadEarlier(); });
  expect(current.snapshot.paged).toBe(true);
  expect(current.snapshot.history?.items).toHaveLength(2);
  historyEpoch = 2;
  historyRevision = 11;
  await notifyChanged();
  expect(requests.at(-1)).toEqual(fullRead);
  expect(current.snapshot.history).toMatchObject({ projection_epoch: 2, items: [] });
  expect(current.snapshot.paged).toBe(false);
});

test("子 Thread 合并同一详情请求，迟到正文不会覆盖已刷新的历史", async () => {
  const thread = CHILDREN[0]!;
  let revision = 1;
  let detailRequests = 0;
  let finishDetail!: (reply: Response) => void;
  installSessionApiFetchMock(({init}) => {
    const request = JSON.parse(String(init?.body));
    if (request.item_ids) {
      detailRequests += 1;
      return new Promise<Response>(resolve => { finishDetail = resolve; });
    }
    return response({...history(thread.thread_id), source_view_revision: revision});
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(thread.thread_id));
  await until(() => current.snapshot.history?.source_view_revision === 1);
  const fetchDetail = () => current.loadProcessDetails([], null, false, ["internal", "reasoning_detail"],
    undefined, {executionId: thread.report_execution_id ?? undefined, itemIds: ["item-1"],
      sourceViewId: `view-${thread.thread_id}`, sourceViewRevision: 1});
  let pending!: Promise<void[]>;
  await act(async () => { pending = Promise.all([fetchDetail(), fetchDetail()]); await drainMicrotasks(); });
  expect(detailRequests).toBe(1);
  revision = 2;
  await act(async () => { await current.refresh(); });
  await act(async () => { finishDetail(response(history(thread.thread_id))); await pending; });
  expect(current.snapshot.history?.source_view_revision).toBe(2);
  expect(current.snapshot.error).toBeNull();
});

test("来源报告固定历史 Turn，新报告发布后不改投或误标已读", async () => {
  const turnIds: string[] = [];
  installSessionApiFetchMock(({ init }) => {
    const body = JSON.parse(String(init?.body));
    turnIds.push(body.turn_ids[0]);
    return response(reportPage(CHILDREN[0]!.thread_id, body.turn_ids[0]));
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThreadForOwner(
    { workspaceId: WORKSPACE_A, sessionId: SESSION }, CHILDREN[0]!.thread_id, "report", "historical-turn",
  ));
  await until(() => current.snapshot.report !== null && !current.snapshot.loading);
  expect(turnIds).toEqual(["historical-turn"]);
  expect(current.isUnread(CHILDREN[0]!)).toBe(true);

  const latest = { ...CHILDREN[0]!, report_turn_id: "newer-turn" };
  await act(async () => { renderer!.update(<Harness threads={[latest, CHILDREN[1]!]} />); await drainMicrotasks(); });
  expect(turnIds).toEqual(["historical-turn"]);
  expect(current.snapshot.report?.items[0]?.turn_id).toBe("historical-turn");
  expect(current.isUnread(latest)).toBe(true);

  act(() => current.selectThread(latest.thread_id, "report"));
  await until(() => turnIds.length === 2 && !current.snapshot.loading);
  expect(turnIds[1]).toBe("newer-turn");
  expect(current.isUnread(latest)).toBe(false);
});

test("报告徽标更新保留已向前翻页的普通历史且不重读尾页", async () => {
  const thread = CHILDREN[0]!;
  const directions: string[] = [];
  installSessionApiFetchMock(({ init }) => {
    const { direction } = JSON.parse(String(init?.body));
    directions.push(direction);
    const turn = direction === "tail" ? { ...reportTurn("tail-turn"), ordinal: 2 } : reportTurn("older-turn");
    return response({ ...history(thread.thread_id), items: [turn],
      has_before: direction === "tail", before_cursor: direction === "tail" ? "history-cursor" : undefined });
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(thread.thread_id));
  await until(() => current.snapshot.history !== null && !current.snapshot.loading);
  await act(async () => { await current.loadEarlier(); });
  const paged = current.snapshot.history;
  expect(paged?.items.map(turn => turn.turn_id)).toEqual(["older-turn", "tail-turn"]);

  await act(async () => { renderer!.update(<Harness threads={[{ ...thread, report_turn_id: "next-report" }]} />); await drainMicrotasks(); });
  expect(current.snapshot.history).toBe(paged);
  expect(directions).toEqual(["tail", "before"]);
});

test("新报告失败时不显示上一报告的正文或游标，重试仍读取新报告", async () => {
  const thread = CHILDREN[0]!;
  const latest = { ...thread, report_turn_id: "newer-turn" };
  const turnIds: string[] = [];
  installSessionApiFetchMock(({ init }) => {
    const [turnId] = JSON.parse(String(init?.body)).turn_ids;
    turnIds.push(turnId);
    if (turnIds.length === 2) return Response.json({ detail: "报告读取失败" }, { status: 503 });
    return response({ ...reportPage(thread.thread_id, turnId),
      ...(turnId === thread.report_turn_id ? { has_before: true, before_cursor: "old-report-cursor" } : {}) });
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(thread.thread_id, "report"));
  await until(() => current.snapshot.report?.before_cursor === "old-report-cursor");
  act(() => renderer!.update(<Harness threads={[latest]} />));

  act(() => current.openReport());
  expect(current.snapshot.report).toBeNull();
  await until(() => !current.snapshot.loading && current.snapshot.error !== null);
  expect(current.snapshot.report).toBeNull();
  expect(current.isUnread(latest)).toBe(true);
  await act(async () => { await current.loadEarlier(); });
  expect(turnIds).toEqual([thread.report_turn_id!, "newer-turn"]);

  act(() => current.openReport());
  await until(() => current.snapshot.report?.items[0]?.turn_id === "newer-turn");
  expect(turnIds).toEqual([thread.report_turn_id!, "newer-turn", "newer-turn"]);
  expect(current.snapshot.error).toBeNull();
  expect(current.isUnread(latest)).toBe(false);
});

test("同一 child 快速切换报告，旧成功和错误都不能覆盖新 Turn", async () => {
  const replies = new Map<string, (response: Response) => void>();
  installSessionApiFetchMock(({ init }) => {
    const turnId = JSON.parse(String(init?.body)).turn_ids[0] as string;
    return new Promise<Response>((resolve) => { replies.set(turnId, resolve); });
  });
  const select = (execution: string) => act(() => current.selectThreadForOwner(
    { workspaceId: WORKSPACE_A, sessionId: SESSION }, CHILDREN[0]!.thread_id, "report", execution,
  ));
  act(() => { renderer = create(<Harness />); });
  select("old-success");
  await until(() => replies.has("old-success"));
  select("old-error");
  await until(() => replies.has("old-error"));
  select("selected-turn");
  await until(() => replies.has("selected-turn"));
  const report = (turnId: string) => response(reportPage(CHILDREN[0]!.thread_id, turnId));
  await act(async () => { replies.get("selected-turn")!(report("selected-turn")); });
  await until(() => current.snapshot.report !== null && !current.snapshot.loading);
  await act(async () => {
    replies.get("old-success")!(report("old-success"));
    replies.get("old-error")!(Response.json({ detail: "过期报告读取失败" }, { status: 409 }));
  });
  expect(current.snapshot.report?.items.map((turn) => turn.turn_id)).toEqual(["selected-turn"]);
  expect(current.snapshot.error).toBeNull();
  expect(current.isUnread(CHILDREN[0]!)).toBe(true);
});

test("报告选择已提交但 passive effect 尚未取消旧请求时，旧正文不得发布", async () => {
  let reply!: (response: Response) => void;
  let signal: AbortSignal | null = null;
  installSessionApiFetchMock(({ init }) => {
    signal = init?.signal ?? null;
    return new Promise<Response>((resolve) => { reply = resolve; });
  });
  act(() => { renderer = create(<Harness />); });
  const owner = { workspaceId: WORKSPACE_A, sessionId: SESSION };
  act(() => current.selectThreadForOwner(owner, CHILDREN[0]!.thread_id, "report", "old-execution"));
  await until(() => signal !== null);
  // 刻意不包 act：观察 render 已更新选择、passive effect 尚未 abort 的真实窗口。
  current.selectThreadForOwner(owner, CHILDREN[0]!.thread_id, "report", "new-execution");
  expect(current.selectionIntent?.reportTurnId).toBe("new-execution");
  expect((signal as AbortSignal | null)?.aborted).toBe(false);
  reply(response(reportPage(CHILDREN[0]!.thread_id, "old-execution")));
  for (let microtask = 0; microtask < 20; microtask += 1) await Promise.resolve();
  expect(current.snapshot.report).toBeNull();
  await act(async () => {});
});

test("报告请求在途时重复点击同一 child 报告保留唯一读取并正常收敛", async () => {
  let complete!: (reply: Response) => void;
  let signal: AbortSignal | null = null;
  let requests = 0;
  installSessionApiFetchMock(({ init }) => {
    requests += 1;
    signal = init?.signal ?? null;
    return new Promise<Response>((resolve) => { complete = resolve; });
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id, "report"));
  await until(() => requests === 1 && current.snapshot.loading);
  act(() => current.selectThread(CHILDREN[0]!.thread_id, "report"));
  expect(requests).toBe(1);
  expect((signal as AbortSignal | null)?.aborted).toBe(false);
  await act(async () => {
    complete(response(reportPage(CHILDREN[0]!.thread_id, "report-turn-1")));
  });
  await until(() => !current.snapshot.loading);
  expect(current.snapshot.report?.thread_id).toBe(CHILDREN[0]!.thread_id);
  expect(current.snapshot.error).toBeNull();
});

test("报告续页合并同一 Turn 的 300 个独立 Item 并按成员坐标排序", async () => {
  const threadId = CHILDREN[0]!.thread_id;
  const part = (
    logicalItemOrdinal: number,
    projection: "summary" | "detail" = "detail",
    text = `正文 ${logicalItemOrdinal}`,
  ) => ({
    id: `item-${logicalItemOrdinal}`,
    kind: "text",
    projection,
    status: "completed",
    source: {
      message_sequence: logicalItemOrdinal + 1,
      item_id: `item-${logicalItemOrdinal}`,
      item_sequence: logicalItemOrdinal + 1,
      logical_item_ordinal: logicalItemOrdinal,
      created_at: "2026-10-08T00:00:00Z",
    },
    text,
  });
  const tailParts = Array.from({ length: 256 }, (_, index) => index + 44)
    .map((ordinal) => part(ordinal, ordinal === 100 ? "summary" : "detail", ordinal === 100 ? "摘要投影" : undefined));
  const olderParts = Array.from({ length: 44 }, (_, ordinal) => part(ordinal));
  olderParts.push(part(100, "detail", "完整投影"));
  const requests: { path: string; body: Record<string, unknown> }[] = [];
  installSessionApiFetchMock(({ path, init }) => {
    const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
    requests.push({ path, body });
    const thread = path.split("/").slice(-2)[0]!;
    const isTail = body.direction === "tail";
    return response({
      ...history(thread),
      before_cursor: body.include instanceof Array && body.include.includes("activity_outline") && isTail ? "cursor-before-256" : null,
      items: [{ ...reportTurn("report-turn-1"), response_items: body.include instanceof Array
        && body.include.includes("activity_outline") ? isTail ? tailParts : olderParts : [] }],
    });
  });

  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(threadId, "report"));
  await until(() => !current.snapshot.loading && current.snapshot.report !== null);
  const outline = (beforeCursor?: string) => current.loadProcessDetails(["report-turn-1"], null, false, ["activity_outline"],
    undefined, {sourceViewId: `view-${threadId}`, sourceViewRevision: 1, beforeCursor});
  await act(async () => { await outline(); });
  expect(current.snapshot.report?.items[0]?.activityOutline?.beforeCursor).toBe("cursor-before-256");
  expect(current.snapshot.report?.items[0]?.response_items).toHaveLength(256);
  await act(async () => { await outline("cursor-before-256"); });
  const loaded = current.snapshot.report?.items[0];
  expect(requests.map(({ body }) => body)).toEqual([
    {direction: "tail", turn_ids: ["report-turn-1"], include: HISTORY_FIELDS},
    {direction: "tail", turn_ids: ["report-turn-1"], source_view_id: `view-${threadId}`,
      source_view_revision: 1, include: ["activity_outline"]},
    {direction: "before", turn_ids: ["report-turn-1"], cursor: "cursor-before-256", source_view_id: `view-${threadId}`,
      source_view_revision: 1, include: ["activity_outline"]},
  ]);
  expect(requests.every(({ path }) => path === `/api/v1/sessions/${SESSION}/threads/${threadId}/history`)).toBe(true);
  expect(loaded?.activityOutline?.beforeCursor).toBeNull();
  const entries = loaded?.response_items;
  if (!entries) throw new Error("缺少已加载的报告条目");
  expect(entries).toHaveLength(300);
  expect(new Set(entries.map(({ id }) => id)).size).toBe(300);
  expect(entries.map((entry) => entry.source.logical_item_ordinal))
    .toEqual(Array.from({ length: 300 }, (_, ordinal) => ordinal));
  expect(entries.filter(({ source }) => source.item_id === "item-50").map(({ id }) => id))
    .toEqual(["item-50"]);
  expect(entries.find(({ id }) => id === "item-100"))
    .toMatchObject({ projection: "detail", text: "完整投影" });
});

test.each(["sibling", "report"] as const)("发送期间切到 %s，原 child 的迟到回执不覆盖新视图", async (view) => {
  let completeSend: ((reply: Response) => void) | null = null;
  const sends: { path: string; owner: WorkspaceOwner; content: string; operationId: string }[] = [];
  installSessionApiFetchMock(({ path, init }) => {
    if (path.endsWith("/messages")) {
      const body = JSON.parse(String(init?.body));
      const headers = new Headers(init?.headers);
      sends.push({ path, owner: { gatewayId: headers.get("X-Backyard-Target-Gateway-Id")!, workspaceId: headers.get("X-Backyard-Workspace-Id")! },
        content: body.message.content, operationId: body.operation_id });
      return new Promise<Response>((resolve) => { completeSend = resolve; });
    }
    const id = path.split("/").slice(-2)[0]!;
    const body = JSON.parse(String(init?.body ?? "{}"));
    return response(body.turn_ids ? reportPage(id, body.turn_ids[0]) : history(id));
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => current.snapshot.history !== null && current.submitBlocked === null);
  act(() => current.setDraft("只发给 child A"));
  let pending: Promise<void>;
  act(() => { pending = current.send(); });
  await until(() => completeSend !== null);
  const selected = view === "sibling" ? CHILDREN[1]! : CHILDREN[0]!;
  act(() => current.selectThread(selected.thread_id, view === "report" ? "report" : "history"));
  await until(() => current.snapshot[view === "report" ? "report" : "history"] !== null && !current.snapshot.loading);
  await act(async () => {
    completeSend!(response(acceptedMessage(CHILDREN[0]!.thread_id, sends[0]!.operationId, "message-a")));
    await pending!;
  });
  expect(sends).toEqual([expect.objectContaining({
    path: `/api/v1/sessions/${SESSION}/threads/${CHILDREN[0]!.thread_id}/messages`,
    owner: OWNER_A,
    content: "只发给 child A",
  })]);
  expect(sends[0]!.operationId).toMatch(/^op_[0-9a-f]{32}$/);
  expect(current.selectedThread?.thread_id).toBe(selected.thread_id);
  if (view === "report") {
    expect(current.snapshot.view).toBe("report");
    expect(current.snapshot.report?.items[0]?.turn_id).toBe(selected.report_turn_id);
    expect(current.snapshot.accepted?.message_id).toBe("message-a");
  } else {
    expect(current.snapshot.history?.thread_id).toBe(selected.thread_id);
    expect(current.snapshot.accepted).toBeNull();
  }
  expect(current.snapshot.loading).toBe(false);
});

test.each(["accepted", "rejected"] as const)("跨工作区切换后原 child 的 %s 回执只结算原 owner", async (outcome) => {
  let completeSend: ((reply: Response) => void) | null = null;
  const requestOwners: WorkspaceOwner[] = [];
  const sendOwners: WorkspaceOwner[] = [];
  let operationId: string | undefined;
  installSessionApiFetchMock(({ path, init }) => {
    const headers = new Headers(init?.headers);
    const owner = { gatewayId: headers.get("X-Backyard-Target-Gateway-Id")!, workspaceId: headers.get("X-Backyard-Workspace-Id")! };
    requestOwners.push(owner);
    if (path.endsWith("/messages")) {
      sendOwners.push(owner);
      operationId = JSON.parse(String(init?.body)).operation_id;
      return new Promise<Response>((resolve) => { completeSend = resolve; });
    }
    if (path.includes("/message-submissions/")) {
      const id = decodeURIComponent(path.split("/").at(-1)!);
      return response({ session_id: SESSION, thread_id: CHILDREN[0]!.thread_id,
        operation_id: id, status: "unknown", accepted: null });
    }
    return response(history(path.split("/").slice(-2)[0]!));
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => current.snapshot.history !== null && current.submitBlocked === null);
  act(() => current.setDraft("原工作区请求"));
  let pending: Promise<void>;
  act(() => { pending = current.send(); });
  await until(() => completeSend !== null && current.snapshot.sending);

  act(() => { renderer!.update(<Harness workspaceId={WORKSPACE_B} />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => current.snapshot.history !== null && current.submitBlocked === null);
  act(() => current.setDraft("另一工作区草稿"));
  expect(sendOwners).toEqual([OWNER_A]);
  expect(requestOwners).toContainEqual(OWNER_B);
  expect(requestOwners.every(owner => owner.workspaceId === OWNER_A.workspaceId
    && [OWNER_A.gatewayId, OWNER_B.gatewayId].includes(owner.gatewayId))).toBe(true);
  const accepted = acceptedMessage(CHILDREN[0]!.thread_id, operationId!, "message-a");
  await act(async () => {
    completeSend!(outcome === "accepted" ? response(accepted)
      : Response.json({ detail: "原工作区拒绝消息" }, { status: 422 }));
    await pending!;
  });
  expect(current.snapshot).toMatchObject({ draft: "另一工作区草稿", sending: false, accepted: null, error: null });

  // 先检查原 owner 的回执收尾，避免自动刷新清除其请求错误。
  act(() => { renderer!.update(<Harness enabled={false} />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  expect(current.snapshot.history).toBeNull();
  expect(current.snapshot.sending).toBe(false);
  expect(current.snapshot.draft).toBe("");
  expect(current.snapshot.accepted).toEqual(outcome === "accepted" ? accepted : null);
  const frozen = await loadMessageSubmissions({
    workspaceKey: WORKSPACE_A, sessionId: SESSION, threadId: CHILDREN[0]!.thread_id,
  });
  if (outcome === "rejected") {
    expect(current.snapshot.error).toContain("原工作区拒绝消息");
    expect(frozen).toHaveLength(1);
    expect(frozen[0]).toMatchObject({ state: "rejected", request: { message: { content: "原工作区请求" } } });
  } else {
    expect(frozen).toHaveLength(0);
  }
});

test("消息已接受后，历史读取未返回仍允许向同一 child 继续发送", async () => {
  const sends: { content: string; operationId: string }[] = [];
  const reads: ((reply: Response) => void)[] = [];
  let holdReads = false;
  installSessionApiFetchMock(({ path, init }) => {
    if (path.endsWith("/messages")) {
      const body = JSON.parse(String(init?.body));
      sends.push({ content: body.message.content, operationId: body.operation_id });
      holdReads = true;
      return response(acceptedMessage(CHILDREN[0]!.thread_id, body.operation_id, `message-${sends.length}`));
    }
    return holdReads ? new Promise<Response>((resolve) => { reads.push(resolve); }) : response(history(CHILDREN[0]!.thread_id));
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => current.snapshot.history !== null && current.submitBlocked === null);
  act(() => current.setDraft("第一条"));
  let first: Promise<void>;
  let second: Promise<void> | undefined;
  act(() => { first = current.send(); });
  try {
    await until(() => current.snapshot.accepted !== null && !current.snapshot.sending && reads.length > 0);
    act(() => current.setDraft("第二条"));
    act(() => { second = current.send(); });
    await until(() => sends.length === 2);
    expect(sends.map(({ content }) => content)).toEqual(["第一条", "第二条"]);
    expect(new Set(sends.map(({ operationId }) => operationId)).size).toBe(2);
  } finally {
    holdReads = false;
    await act(async () => {
      for (const resolve of reads) resolve(response(history(CHILDREN[0]!.thread_id)));
      await Promise.all([first!, second]);
    });
  }
});

test("旧发送失败的历史刷新结算不能释放后继仍待回执的发送锁", async () => {
  let sends = 0;
  let firstRead: ((reply: Response) => void) | null = null;
  let secondSend: ((reply: Response) => void) | null = null;
  let secondOperationId: string | undefined;
  let holdRead = false;
  installSessionApiFetchMock(({ path, init }) => {
    if (path.endsWith("/messages")) {
      sends += 1;
      if (sends === 1) {
        holdRead = true;
        return Response.json({ detail: "首条发送失败" }, { status: 422 });
      }
      secondOperationId = JSON.parse(String(init?.body)).operation_id;
      return new Promise<Response>((resolve) => { secondSend = resolve; });
    }
    if (path.includes("/message-submissions/")) {
      const id = decodeURIComponent(path.split("/").at(-1)!);
      return response({ session_id: SESSION, thread_id: CHILDREN[0]!.thread_id,
        operation_id: id, status: "unknown", accepted: null });
    }
    return holdRead ? new Promise<Response>((resolve) => { firstRead = resolve; }) : response(history(CHILDREN[0]!.thread_id));
  });
  act(() => { renderer = create(<Harness />); });
  act(() => current.selectThread(CHILDREN[0]!.thread_id));
  await until(() => current.snapshot.history !== null && current.submitBlocked === null);
  act(() => current.setDraft("第一条"));
  let first: Promise<void>;
  let second: Promise<void> | undefined;
  act(() => { first = current.send(); });
  try {
    await until(() => firstRead !== null && !current.snapshot.sending);
    act(() => current.setDraft("第二条"));
    act(() => { second = current.send(); });
    await until(() => secondSend !== null && current.snapshot.sending);
    holdRead = false;
    await act(async () => {
      firstRead!(response(history(CHILDREN[0]!.thread_id)));
      await first!;
    });
    expect(current.snapshot.sending).toBe(true);
    await act(async () => { await current.send(); });
    expect(sends).toBe(2);
  } finally {
    holdRead = false;
    await act(async () => {
      firstRead?.(response(history(CHILDREN[0]!.thread_id)));
      secondSend?.(response(acceptedMessage(CHILDREN[0]!.thread_id, secondOperationId!, "message-2")));
      await Promise.all([first!, second]);
    });
  }
});
