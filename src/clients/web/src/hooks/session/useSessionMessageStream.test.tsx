import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import type { ObservationFailure } from "../../api/stream/realtime";
import { HttpRequestError } from "../../api/http";
import { afterEach, describe, expect, jest, mock, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { observeTranscript, useSessionMessageStream } from "./useSessionMessageStream";
import * as messageStreamApi from "../../api/stream/sessionMessageStream";
import * as api from "../../api";
import * as sessionsApi from "../../api/session/sessions";
import * as teamsApi from "../../api/session/teams";
import { SESSION_STREAM_MAX_RECONNECT_ATTEMPTS } from "../sessionEventStream/sessionEventStreamPolicy";
import type { AppState } from "../../types/frontend";
import type { MessageStreamEvent, MessageStreamState } from "../../state/messageStream/index";
import { sessionScopeKey } from "../../state/session/sessionScope";
import { applySessionListConvergence } from "../../state/session/sessions";
import { useChildThreadLoader } from "./useChildThreadLoader";
import { useSessionTeams } from "./useSessionTeams";
import { useRequestLogLoader } from "../runtime/useRequestLogLoader";
import type { ChildThreadList } from "../../types/backend";
import { gatewayWorkspaceKey, type WorkspaceOwner } from "../../api/workspaceIdentity";
import { createAppStateMirror } from "../../tests/fixtures/session/appState";
import { createDeferredResult } from "../../tests/fixtures/session/asyncControl";
import {
  installGatewayFetch,
  restoreGatewayTestEnvironment,
} from "../../tests/fixtures/session/gatewayEnvironment";
import { installGatewayTestWindow } from "../../tests/fixtures/session/gatewayBrowserGlobals";
import {
  createSessionMessageStreamHarness,
} from "../../tests/fixtures/session/sessionMessageStream";

const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const REMOTE_OWNER = { ...OWNER, gatewayId: "gateway_00000000000040008000000000000002" };
const reconcileHistory = async () => {};
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const REMOTE_WORKSPACE_KEY = gatewayWorkspaceKey(REMOTE_OWNER);

test("团队目录订阅终止后刷新会重开观察并清除已恢复的错误", async () => {
  const source = { port: 49_761, workspaceId: WORKSPACE_KEY, sessionId: "ses_retry" };
  const data = { session_id: source.sessionId, items: [], threads: [], generation: "g", revision: 1 };
  let revision = 1;
  let changed: () => void;
  const observe = spyOn(sessionsApi, "observeSessionControl")
    .mockRejectedValueOnce(new Error("目录订阅终止"))
    .mockImplementation((_port, _workspace, _session, signal, callback) => {
      changed = () => callback({ generation: "g", revision: ++revision, previous_revision: revision - 1, resource_ids: null });
      callback({ generation: "g", revision: 1, previous_revision: null, resource_ids: null });
      return new Promise<void>(resolve => signal.addEventListener("abort", () => resolve(), { once: true }));
    });
  const read = spyOn(teamsApi, "listSessionTeams").mockImplementation(async () => ({ ...data, revision }));
  let snapshot!: ReturnType<typeof useSessionTeams>;
  let renderer: ReactTestRenderer | undefined;
  function Harness() {
    snapshot = useSessionTeams(source, true, false);
    return null;
  }
  try {
    await act(async () => { renderer = create(<Harness />); });
    expect(snapshot.error).toBe("目录订阅终止");
    expect(observe).toHaveBeenCalledTimes(1);

    await act(async () => { snapshot.refresh(); });
    expect(observe).toHaveBeenCalledTimes(2);
    expect(snapshot.data).toEqual(data);
    expect(snapshot.error).toBeNull();
    expect(snapshot.loading).toBe(false);

    const previousReads = read.mock.calls.length;
    await act(async () => { changed(); });
    expect(read).toHaveBeenCalledTimes(previousReads + 1);
  } finally {
    act(() => renderer?.unmount());
    observe.mockRestore();
    read.mockRestore();
  }
});

function expectOwnerHeaders(init: RequestInit | undefined): void {
  const headers = new Headers(init?.headers);
  expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
  expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
}

afterEach(restoreGatewayTestEnvironment);

afterEach(() => {
  mock.restore();
  jest.useRealTimers();
});

/** 逐字复用的 AppState 镜像：会话级 map 全部给空值，用例只覆盖关心的字段。 */
function minimalState(): AppState {
  return {
    eventQueuesByThreadScope: new Map(),
    sessionTraceHistoryByThreadScope: new Map(),
    pendingConversations: new Map(),
    activeJobIdsByThreadScope: new Map(),
    sessionAttachmentSummaries: new Map(),
    sessionsByWorkspace: new Map(),
    sessionGatewayWorkspaceById: new Map(),
    turnTimelinesByThreadScope: new Map(),
    messageStreamsByTurnStream: new Map(),
  } as unknown as AppState;
}

type Mirror = ReturnType<typeof createAppStateMirror>;

/** 读镜像里第一条（唯一一条）Turn 消息流状态。 */
function streamOf(mirror: Mirror): MessageStreamState | undefined {
  return [...(mirror.current().messageStreamsByTurnStream ?? new Map()).values()][0];
}

test("当前 Item 的接收时刻只来自开始样本，正文增量不重新校准旧耗时", async () => {
  installZeroDelayWindow();
  const sessionId = "ses_activity_clock";
  const turnId = "turn_activity_clock";
  const initialState = minimalState();
  initialState.sessionsByWorkspace.set(WORKSPACE_KEY, [{ session_id: sessionId } as NonNullable<AppState["currentSession"]>]);
  const mirror = createAppStateMirror(initialState);
  let receive!: (event: MessageStreamEvent) => void;
  spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
    receive = options!.onEvent!;
    await new Promise<void>(resolve => options!.signal!.addEventListener("abort", () => resolve(), {once:true}));
  });
  const Harness = createSessionMessageStreamHarness({apiPort:49_762, sessionId,
    threadId:"thr_00000000400070008000000000000002", workspaceId:WORKSPACE_KEY,
    sessionCacheKey:sessionScopeKey(WORKSPACE_KEY, sessionId)}, mirror.setState);
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness />); await Promise.resolve(); });
    await act(async () => { receive(streamEvent("clock", sessionId, turnId, 1, "stream.opened", {}));
      receive(streamEvent("clock", sessionId, turnId, 2, "block.started", {
      block_id:"thinking", carrier_type:"thinking", activity_timing:{elapsed_ms:1000},
    })); });
    expect(streamOf(mirror)?.lastEventReceivedAt).toBeNumber();
    await act(async () => { receive(streamEvent("clock", sessionId, turnId, 3, "block.delta", {
      block_id:"thinking", operation:"append", text:"继续思考",
    })); });
    expect(streamOf(mirror)?.blocks[0]?.activity_timing).toEqual({elapsed_ms:1000});
    expect(streamOf(mirror)?.lastEventReceivedAt).toBeUndefined();
  } finally {
    if (renderer) await act(async () => renderer.unmount());
  }
});

/**
 * 把 window.setTimeout 压成 0 延迟，避免真实退避把有界重连用例拖到分钟级。
 * 由 afterEach(restoreGatewayTestEnvironment) 还原。
 */
function installZeroDelayWindow(): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (handler: () => void) => globalThis.setTimeout(handler, 0),
      clearTimeout: (id: number) => globalThis.clearTimeout(id),
    },
  });
}

/** 构造一个 Turn 消息流事件信封，逐字段拼装避免每条用例手写完整 JSON。 */
function streamEvent(
  streamId: string,
  sessionId: string,
  turnId: string,
  eventSeq: number,
  type: MessageStreamEvent["type"],
  payload: Record<string, unknown>,
): MessageStreamEvent {
  return { thread_id: "thr_00000000400070008000000000000002",
    event_id: `evt_${streamId}_${eventSeq}`,
    job_id: streamId === "stream_open" ? "job_stream_open" : `job_${streamId}`,
    session_id: sessionId,
    turn_id: turnId,
    turn_stream_id: `strm_${streamId}`,
    event_seq: eventSeq,
    type,
    payload,
  } as MessageStreamEvent;
}

/** NDJSON 线格式的事件块。 */
function eventBlock(event: MessageStreamEvent): string {
  return JSON.stringify({ type: "event", event: event.type, id: String(event.event_seq), data: event }) + "\n";
}

/** 由事件序列拼出完整的 application/x-ndjson 响应。 */
function eventResponse(events: MessageStreamEvent[]): Response {
  const position = JSON.stringify({ type: "event", event: "transcript.history_version", id: null, data: {
    projection_epoch: 1, history_view_revision: 1, active_turn_stream_id: events[0]!.turn_stream_id, stream_epoch: "test",
  } }) + "\n";
  return new Response(position + events.map(eventBlock).join(""), {
    status: 200,
    headers: { "content-type": "application/x-ndjson", "X-Message-Stream-ID": events[0]!.turn_stream_id },
  });
}

/** 保持连接打开的 NDJSON 响应（用于「终态后服务端不关流」「半死连接」等场景）。 */
function eventStreamResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
    },
  });
  return new Response(body, {
    status: 200,
    headers: { "content-type": "application/x-ndjson", "X-Message-Stream-ID": JSON.parse(chunks[0]!).data.turn_stream_id },
  });
}

/** opened + completed 的最小成功流。 */
function terminalStreamResponse(
  streamId: string,
  sessionId: string,
  turnId: string,
): Response {
  return eventStreamResponse([
    eventBlock(streamEvent(streamId, sessionId, turnId, 1, "stream.opened", { status: "open" })),
    eventBlock(streamEvent(streamId, sessionId, turnId, 2, "stream.completed", {})),
  ]);
}

/** 只含前缀四种事件的非终态流，用于验收增量游标与正文。 */
function partialStreamResponse(): Response {
  return eventResponse([
    streamEvent("stream_async", "ses_stream_async", "turn_stream_async", 1, "stream.opened", { status: "open" }),
    streamEvent("stream_async", "ses_stream_async", "turn_stream_async", 2, "model.started", { model_call_id: "call_async", attempt: 1 }),
    streamEvent("stream_async", "ses_stream_async", "turn_stream_async", 3, "block.started", { block_id: "block_async", block_index: 0, carrier_type: "text" }),
    streamEvent("stream_async", "ses_stream_async", "turn_stream_async", 4, "block.delta", { block_id: "block_async", operation: "append", text: "实时增量" }),
  ]);
}

/** 终态后服务端仍保持事件连接：客户端不等待流关闭就必须收口。 */
function openAfterTerminalStreamResponse(): Response {
  return eventStreamResponse([
    eventBlock(streamEvent("stream_open", "ses_stream_open", "turn_stream_open", 1, "stream.opened", { status: "open" })),
    eventBlock(streamEvent("stream_open", "ses_stream_open", "turn_stream_open", 2, "stream.completed", {})),
  ]);
}

/** 终态 failure 用例的 stream.snapshot 快照流。 */
function snapshotStreamResponse(failureJson: string): Response {
  return eventResponse([
    streamEvent("failure_norm", "ses_failure_norm", "turn_failure_norm", 1, "stream.snapshot", {
      snapshot_seq: 1, stream_epoch: "test",
      stream_status: "failed",
      agent_loop_status: "failed",
      current_attempt: 1,
      blocks: [],
      tool_executions: [],
      tool_calls: [],
      model_calls: [],
      activities: [],
      resource_refs: [],
      resumable: false,
      failure: JSON.parse(failureJson),
    }),
  ]);
}

/** 终态 failure 用例的 stream.failed 事件流。 */
function failedStreamResponse(payload: Record<string, unknown>): Response {
  return eventResponse([
    streamEvent("failure_norm", "ses_failure_norm", "turn_failure_norm", 1, "stream.opened", {}),
    streamEvent("failure_norm", "ses_failure_norm", "turn_failure_norm", 2, "stream.failed", payload),
  ]);
}

/**
 * 装配消息流用例：镜像 + Harness。sessionCacheKey 与 workspaceId/sessionId 一致，
 * 省掉每条用例重写的 props 块。
 */
function streamHarness(props: {
  port: number;
  sessionId: string;
  turnId: string;
  workspaceId: string;
  initialState?: AppState;
}): { mirror: Mirror; Harness: () => React.ReactNode } {
  const mirror = createAppStateMirror(props.initialState ?? minimalState());
  mirror.current().sessionsByWorkspace.set(props.workspaceId, [
    { session_id: props.sessionId, thread_id: "thr_00000000400070008000000000000002" } as NonNullable<AppState["currentSession"]>,
  ]);
  const Harness = createSessionMessageStreamHarness({ threadId: "thr_00000000400070008000000000000002",
    apiPort: props.port,
    sessionId: props.sessionId,
    workspaceId: props.workspaceId,
    sessionCacheKey: sessionScopeKey(props.workspaceId, props.sessionId),
  }, mirror.setState);
  return { mirror, Harness };
}

/** 挂载渲染器，返回卸载函数。 */
async function renderHarness(
  Harness: () => React.ReactNode,
): Promise<{ renderer: ReactTestRenderer; unmount: () => void }> {
  let renderer: ReactTestRenderer;
  await act(async () => {
    renderer = create(<Harness />);
  });
  return { renderer: renderer!, unmount: () => act(() => renderer!.unmount()) };
}

/** 挂载、等待真实时间 waitMs、卸载；用于单次终态收敛类用例。 */
async function runFor(
  Harness: () => React.ReactNode,
  waitMs: number,
): Promise<void> {
  const { unmount } = await renderHarness(Harness);
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, waitMs));
  });
  unmount();
}

/** 有界重连类用例：压平退避后冲刷远超上限的轮次。 */
async function flushReconnectRounds(
  Harness: () => React.ReactNode,
): Promise<void> {
  const { unmount } = await renderHarness(Harness);
  for (let round = 0; round < SESSION_STREAM_MAX_RECONNECT_ATTEMPTS + 10; round += 1) {
    await act(async () => {
      await new Promise<void>((resolve) => setTimeout(resolve, 0));
    });
  }
  unmount();
}

describe("useSessionMessageStream 有界重连", () => {
  test("正文拒绝在首帧前仍可观察，首帧后不伪报耗尽", async () => {
    const open = spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, owner, options) => {
      if (owner.sessionId === "visible") options.onEvent(streamEvent("denied", owner.sessionId, "turn", 1, "stream.opened", {}));
      throw new HttpRequestError(403, "Forbidden", "拒绝", "/stream", null);
    });
    const states: string[] = [];
    const failures: unknown[] = [];
    const stops = ["empty", "visible"].map(sessionId => observeTranscript(49750, {
      sessionId, threadId: "thr_00000000400070008000000000000002", workspaceRequestKey: WORKSPACE_KEY,
    }, { update: state => states.push(state.connectionStatus), failure: issue => failures.push(issue) }));
    try {
      await new Promise(resolve => setTimeout(resolve, 5));
      expect(open).toHaveBeenCalledTimes(2);
      expect(states).not.toContain("retry_exhausted");
      expect(failures).toHaveLength(2);
      expect(failures[0]).toMatchObject({ category: "denied" });
    } finally { for (const stop of stops) stop(); open.mockRestore(); }
  });

  test("按不同 Thread 限制页面观察，共享和释放原观察不占新名额", async () => {
    const open = spyOn(messageStreamApi, "streamThreadTranscript").mockResolvedValue(undefined);
    const failure = mock((_issue?: ObservationFailure) => {});
    const watch = (id: number) => observeTranscript(49_759, {
      sessionId: "ses_page_budget", threadId: `thr_${id}`, workspaceRequestKey: WORKSPACE_KEY,
    }, { failure });
    const stops = Array.from({ length: 16 }, (_, i) => watch(i));
    try {
      stops.push(watch(0), watch(16));
      await Promise.resolve();
      expect(open).toHaveBeenCalledTimes(16);
      expect(failure).toHaveBeenCalledTimes(1);
      const issue = failure.mock.calls[0][0]!;
      expect(issue.message).toContain("页面");
      issue.retry!();
      stops[1]();
      issue.retry!();
      await Promise.resolve();
      expect(open).toHaveBeenCalledTimes(17);
      open.mock.calls[16][2].onHistoryVersion({projection_epoch: 1, history_view_revision: 0,
        active_turn_stream_id: null, stream_epoch: null});
      expect(failure.mock.calls.at(-1)).toEqual([undefined]);
    } finally {
      for (const stop of stops) stop();
    }
  });

  test("多个块合计超限撤销续点，超额快照只报告容量错误", async () => {
    const sessionId = "ses_body_limit", turnId = "turn_body_limit";
    let receive!: Parameters<typeof messageStreamApi.streamThreadTranscript>[2];
    spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
      receive = options;
    });
    const stop = observeTranscript(49_759, {
      sessionId, threadId: "thr_00000000400070008000000000000002", workspaceRequestKey: WORKSPACE_KEY,
    }, {});
    try {
      await Promise.resolve();
      receive.onHistoryVersion({ projection_epoch: 1, history_view_revision: 1,
        active_turn_stream_id: "strm_bulk", stream_epoch: "bulk" });
      let seq = 0;
      const send = (kind: MessageStreamEvent["type"], payload: Record<string, unknown>) =>
        receive.onEvent(streamEvent("bulk", sessionId, turnId, ++seq, kind, payload));
      send("stream.opened", {});
      const blocks = Array.from({ length: 4 }, (_, index) => ({
        block_id: `block_${index}`, carrier_type: "text", block_index: index,
        text: "文".repeat(256 * 1024), status: "completed", items: [],
      }));
      for (const { text, ...block } of blocks.slice(0, 3)) {
        send("block.started", block);
        send("block.delta", { block_id: block.block_id, text, operation: "append" });
      }
      expect(receive.cursor()?.afterSeq).toBe(seq);
      send("block.started", { block_id: blocks[3].block_id, carrier_type: "text", block_index: 3 });
      expect(() => send("block.delta", {
        block_id: blocks[3].block_id, text: blocks[3].text, operation: "append",
      })).toThrow("展示上限");
      expect(receive.cursor()).toBeNull();
      expect(() => send("stream.snapshot", { snapshot_seq: seq + 1, blocks, stream_status: "open",
        tool_calls: [], tool_executions: [], activities: [], model_calls: [], resource_refs: [],
      })).toThrow("快照超过");
    } finally {
      stop();
    }
  });

  test("两个视图共享原 Thread 订阅，换 execution 后忽略原流迟到终态", async () => {
    installGatewayTestWindow(49_759);
    const sessionId = "ses_shared_transcript";
    const turnId = "turn_shared_transcript";
    const { Harness, mirror } = streamHarness({ port: 49_759, sessionId, turnId, workspaceId: WORKSPACE_KEY });
    let observe!: Parameters<typeof messageStreamApi.streamThreadTranscript>[2];
    const stream = spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
      observe = options;
      await new Promise<void>(resolve => options.signal.addEventListener("abort", () => resolve(), { once: true }));
    });
    function Views({ split }: { split: boolean }) {
      return <><Harness key="primary" />{split && <Harness key="secondary" />}</>;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<Views split />); });
    try {
      expect(stream).toHaveBeenCalledTimes(1);
      await act(async () => {
        observe.onHistoryVersion({ projection_epoch: 1, history_view_revision: 1, active_turn_stream_id: "strm_first", stream_epoch: "first" });
        observe.onEvent({ ...streamEvent("first", sessionId, turnId, 1, "stream.opened", {}), execution_id: "exec_first" });
        observe.onEvent({ ...streamEvent("first", sessionId, turnId, 2, "stream.completed", {}), execution_id: "exec_first" });
        observe.onHistoryVersion({ projection_epoch: 1, history_view_revision: 2, active_turn_stream_id: "strm_second", stream_epoch: "second" });
        observe.onEvent({ ...streamEvent("second", sessionId, turnId, 1, "stream.opened", {}), execution_id: "exec_second" });
        observe.onEvent({ ...streamEvent("first", sessionId, turnId, 3, "stream.failed", {}), execution_id: "exec_first" });
      });
      expect(streamOf(mirror)).toMatchObject({ executionId: "exec_second", streamStatus: "open" });
      expect(observe.cursor()).toEqual({ turnStreamId: "strm_second", streamEpoch: "second", afterSeq: 1 });
      await act(async () => renderer.update(<Views split={false} />));
      expect(observe.signal.aborted).toBe(false);
      expect(stream).toHaveBeenCalledTimes(1);
    } finally {
      await act(async () => renderer.unmount());
    }
    expect(observe.signal.aborted).toBe(true);
  });

  test("虚线帧单独到达不推进续点，断线后随正文重放一次并拒绝旧 epoch", async () => {
    const port = 49_758, sessionId = "ses_marker_resume", turnId = "turn_marker_resume";
    const threadId = "thr_00000000400070008000000000000002";
    const streamName = "marker_resume", streamId = `strm_${streamName}`;
    installGatewayTestWindow(port);
    const opened = streamEvent(streamName, sessionId, turnId, 1, "stream.opened", { status: "open" });
    const started = streamEvent(streamName, sessionId, turnId, 2, "model.started", { model_call_id: "call_resume", attempt: 1 });
    const next = streamEvent(streamName, sessionId, turnId, 3, "model.started", { model_call_id: "call_next", attempt: 2 });
    const position = JSON.stringify({ type: "event", event: "transcript.history_version", id: null, data: {
      projection_epoch: 2, history_view_revision: 8, active_turn_stream_id: streamId, stream_epoch: "resume",
    } }) + "\n";
    const marker = (seq: number, epoch: number, id: string) => JSON.stringify({
      type: "event", event: "transcript.context_notices", id: null, data: {
        turn_stream_id: streamId, turn_id: turnId, event_seq: seq, projection_epoch: epoch,
        items: [{ id, projection: "summary", kind: "context_notice", source: { message_sequence: 1 },
          context_anchor: "before_user_message", context_content_ref: { kind: "item", item_id: id } }],
      },
    }) + "\n";
    const prefix = marker(2, 2, "reminder");
    const requests: Array<string | null> = [];
    installGatewayFetch(({ url }) => {
      requests.push(new URL(url).searchParams.get("after_seq"));
      expect(new URL(url).searchParams.get("stream_epoch")).toBe(requests.length === 1 ? null : "resume");
      if (requests.length === 1) {
        return new Response(position + eventBlock(opened) + prefix, {
          headers: { "content-type": "application/x-ndjson" },
        });
      }
      return eventStreamResponse([position, prefix, eventBlock(started), prefix, eventBlock(started),
        marker(3, 1, "hidden-after-rewind"), eventBlock(next)]);
    });
    const updates: MessageStreamState[] = [];
    const errors: string[] = [];
    const stop = observeTranscript(port, { sessionId, threadId, workspaceRequestKey: WORKSPACE_KEY }, {
      update: state => updates.push(state),
      failure: error => { if (error) errors.push(error.message); },
    });
    try {
      const until = Date.now() + 4_000;
      while (updates.at(-1)?.lastEventSeq !== 3 && !errors.length && Date.now() < until) {
        await new Promise(resolve => setTimeout(resolve, 10));
      }
      expect(errors).toEqual([]);
      expect(requests).toEqual([null, "1"]);
      expect(updates.filter(update => update.lastEventSeq === 1).every(update => !update.contextNotices)).toBe(true);
      expect(updates.filter(update => update.lastEventSeq === 2)).toHaveLength(1);
      expect(updates.at(-1)).toMatchObject({ lastEventSeq: 3, contextNotices: [{ id: "reminder" }] });
    } finally { stop(); }
  });

  test("同步探测卸载不发订阅，存活挂载在微任务中立即订阅", async () => {
    installGatewayTestWindow(49_760);
    const { Harness } = streamHarness({
      port: 49_760, sessionId: "ses_effect_probe", turnId: "turn_effect_probe", workspaceId: WORKSPACE_KEY,
    });
    const signals: AbortSignal[] = [];
    spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
      signals.push(options!.signal!);
      await new Promise<void>(resolve => options!.signal!.addEventListener("abort", () => resolve(), { once: true }));
    });
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<Harness />); });
    act(() => renderer.unmount());
    act(() => { renderer = create(<Harness />); });
    expect(signals).toHaveLength(0);
    try {
      await act(async () => { await Promise.resolve(); });
      expect(signals).toHaveLength(1);
      expect(signals[0]!.aborted).toBe(false);
    } finally {
      act(() => renderer.unmount());
    }
    expect(signals[0]!.aborted).toBe(true);
  });

  test("两端同一首帧故障只唤醒一次，发起者关闭后剩余视图仍接收后续正文", async () => {
    const owner = { sessionId: "ses_shared", threadId: "thr_00000000400070008000000000000002", workspaceRequestKey: WORKSPACE_KEY };
    const calls: Parameters<typeof messageStreamApi.streamThreadTranscript>[2][] = [];
    spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
      calls.push(options);
      if (calls.length === 1) throw new Error("停止");
      await new Promise<void>(resolve => options.signal.addEventListener("abort", () => resolve(), { once: true }));
    });
    const issues: (ObservationFailure | undefined)[] = [];
    const updates: number[] = [];
    const a = observeTranscript(49760, owner, { failure: issue => issues.push(issue) });
    await new Promise(resolve => setTimeout(resolve, 5));
    const b = observeTranscript(49760, owner, { failure: issue => issues.push(issue), update: state => updates.push(state.lastEventSeq) });
    try {
      expect(issues[0]).toBe(issues[1]);
      const retry = issues[0]!.retry!;
      retry(); retry(); a();
      await Promise.resolve();
      expect(calls).toHaveLength(2);
      expect(calls[0].signal.aborted).toBe(true);
      const position = { projection_epoch: 1, history_view_revision: 1, active_turn_stream_id: "strm_shared", stream_epoch: "epoch" };
      calls[1].onHistoryVersion(position);
      expect(issues.at(-1)?.recovering).toBe(true);
      const opened = streamEvent("shared", owner.sessionId, "turn", 1, "stream.opened", {});
      calls[0].onEvent(opened);
      expect(updates).toEqual([]);
      calls[1].onEvent(opened);
      calls[1].onEvent(streamEvent("shared", owner.sessionId, "turn", 2, "model.started", {model_call_id: "call"}));
      expect(updates).toEqual([1, 2]);
      expect(issues.at(-1)).toBeUndefined();
      retry();
      expect(calls).toHaveLength(2);
      expect(calls[1].signal.aborted).toBe(false);
    } finally { b(); }
    expect(calls[1].signal.aborted).toBe(true);
  });

  test("child 列表切到同 Session ID 的另一 Gateway 时，新 render 不暴露旧 owner 列表", async () => {
    installGatewayTestWindow(49_761);
    const sessionId = "ses_same_children";
    const requests: WorkspaceOwner[] = [];
    let resolveSecond!: (response: Response) => void;
    installGatewayFetch(({ path, init }) => {
      if (path.endsWith("/control/events")) {
        return new Response(new ReadableStream({
          start(controller) {
            controller.enqueue(new TextEncoder().encode('{"type":"event","event":"session_changed","id":null,"data":{"resource_ids":null,"generation":"a","revision":1,"previous_revision":null}}\n'));
          },
        }));
      }
      if (!path.endsWith("/child-threads")) return undefined;
      const headers = new Headers(init?.headers);
      const owner = { gatewayId: headers.get("X-Backyard-Target-Gateway-Id")!, workspaceId: headers.get("X-Backyard-Workspace-Id")! };
      expect([OWNER, REMOTE_OWNER]).toContainEqual(owner);
      requests.push(owner);
      const result: ChildThreadList = { parent_session_id: sessionId, total: 1, generation: "a", revision: 1, removed_thread_ids: [],
        items: [{ thread_id: "thr_child_a", archive_operation: undefined, created_at: "2026-10-14T00:00:00Z", sort_at: "2026-10-14T00:00:00Z",
          activity: { thread_id: "thr_child_a", status: "idle", paused: false } }] };
      return owner.gatewayId === OWNER.gatewayId ? Response.json({ data: result, request_id: "req_child_a" })
        : new Promise((resolve) => { resolveSecond = resolve; });
    });
    const renders: Array<{ owner: string; threads: string[] }> = [];
    function Harness({ owner }: { owner: string }): React.ReactNode {
      const snapshot = useChildThreadLoader({ port: 49_761, workspaceId: owner, sessionId }, true);
      renders.push({ owner, threads: snapshot.threads.map((thread) => thread.thread_id) });
      return null;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<Harness owner={WORKSPACE_KEY} />); await Promise.resolve(); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(renders[renders.length - 1]).toEqual({ owner: WORKSPACE_KEY, threads: ["thr_child_a"] });
    await act(async () => { renderer.update(<Harness owner={REMOTE_WORKSPACE_KEY} />); await Promise.resolve(); });
    expect(renders.filter((render) => render.owner === REMOTE_WORKSPACE_KEY).every((render) => render.threads.length === 0)).toBe(true);
    expect(requests).toEqual([OWNER, REMOTE_OWNER]);
    resolveSecond(Response.json({ data: { parent_session_id: sessionId, items: [], total: 0, generation: "a", revision: 1, removed_thread_ids: [] }, request_id: "req_child_b" }));
    await act(async () => { await Promise.resolve(); renderer.unmount(); });
  });

  test("真实消息流入口在同 session/turn/stream ID 下分别保留两个 Gateway owner", async () => {
    installGatewayTestWindow(49_760);
    const sessionId = "ses_same_owner";
    const turnId = "turn_same_owner";
    const mirror = createAppStateMirror(minimalState());
    const workspaceKeys = [WORKSPACE_KEY, REMOTE_WORKSPACE_KEY];
    for (const workspaceKey of workspaceKeys) {
      mirror.current().sessionsByWorkspace.set(workspaceKey, [{ session_id: sessionId, thread_id: "thr_00000000400070008000000000000002" } as NonNullable<AppState["currentSession"]>]);
    }
    const targets: string[] = [];
    const streamSpy = spyOn(messageStreamApi, "streamThreadTranscript")
      .mockImplementation(async (_port, owner, options) => {
        if (!owner.workspaceRequestKey) throw new Error("消息流缺少冻结的 Gateway 目标");
        targets.push(owner.workspaceRequestKey);
        options?.onEvent?.(streamEvent("same_owner", sessionId, turnId, 1, "stream.snapshot", {
          snapshot_seq: 1, stream_status: "completed", agent_loop_status: "completed", current_attempt: 1,
          blocks: [], tool_executions: [], tool_calls: [], model_calls: [], activities: [], resource_refs: [],
          resumable: false,
        }));
      });
    function Stream({ workspaceId }: { workspaceId: string }): React.ReactNode {
      useSessionMessageStream({ threadId: "thr_00000000400070008000000000000002", apiPort: 49_760, sessionId, workspaceId,
        sessionCacheKey: sessionScopeKey(workspaceId, sessionId), setState: mirror.setState, reconcileHistory });
      return null;
    }
    function Harness(): React.ReactNode {
      return <><Stream workspaceId={WORKSPACE_KEY} /><Stream workspaceId={REMOTE_WORKSPACE_KEY} /></>;
    }
    const { unmount } = await renderHarness(Harness);
    try {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 150)); });
      expect(targets).toEqual(workspaceKeys);
      const streams = mirror.current().messageStreamsByTurnStream!;
      expect(streams.size).toBe(2);
      for (const workspaceId of targets) {
        const scope = sessionScopeKey(workspaceId, sessionId);
        expect(streams.get(`${scope}::thr_00000000400070008000000000000002::strm_same_owner`)).toMatchObject({
          sessionCacheKey: scope, sessionId, turnId, turnStreamId: "strm_same_owner", streamStatus: "completed",
        });
      }
    } finally {
      unmount();
      streamSpy.mockRestore();
    }
  });

  test("共享入口交付的永久 HTTP 错误只报告一次，不在 Hook 外层重开预算", async () => {
    installZeroDelayWindow();
    const streamSpy = spyOn(messageStreamApi, "streamThreadTranscript")
      .mockRejectedValue(new HttpRequestError(404, "Not Found", "not found", "/stream", null));

    const { mirror, Harness } = streamHarness({
      port: 49_731,
      sessionId: "ses_bounded",
      turnId: "turn_bounded",
      workspaceId: "ws_bounded",
    });
    await flushReconnectRounds(Harness);

    expect(streamSpy).toHaveBeenCalledTimes(1);
        expect(mirror.current().status).toContain("not found");
    streamSpy.mockRestore();
  });

  test("共享入口恢复期间通过 onDisconnected 显示状态且不重建 Hook 订阅", async () => {
    installZeroDelayWindow();
    const streamSpy = spyOn(messageStreamApi, "streamThreadTranscript")
      .mockImplementation(async (_port, _owner, options) => {
        options.onEvent(streamEvent("bounded_active", _owner.sessionId, "turn_bounded_active", 1,
          "stream.opened", { status: "open" }));
        options?.onDisconnected?.(new TypeError("断开"));
        await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve(), { once: true });
        });
      });

    const { mirror, Harness } = streamHarness({
      port: 49_732,
      sessionId: "ses_bounded_active",
      turnId: "turn_bounded_active",
      workspaceId: "ws_bounded_active",
    });
    await flushReconnectRounds(Harness);

    expect(streamSpy).toHaveBeenCalledTimes(1);
    expect(streamOf(mirror)?.connectionStatus).toBe("disconnected");
    expect(streamOf(mirror)?.protocolError).toBe("断开");
    streamSpy.mockRestore();
  });

});

describe("useSessionMessageStream 首次连接", () => {
  test("同 Session/Turn/stream 的 sibling 首帧前独立，切换后的旧终态不能收掉新队列", async () => {
    installZeroDelayWindow();
    const sessionId = "ses_thread_switch";
    const turnId = "turn_same";
    const scope = "workspace_thread::ses_thread_switch";
    const main = "thr_main";
    const child = "thr_child";
    const callbacks = new Map<string, (event: MessageStreamEvent) => void>();
    const requests: string[] = [];
    const streamSpy = spyOn(messageStreamApi, "streamThreadTranscript")
      .mockImplementation(async (_port, _owner, options) => {
        requests.push(_owner.threadId);
        callbacks.set(_owner.threadId, options.onEvent!);
        await new Promise<void>((resolve) => options.signal!.addEventListener("abort", () => resolve(), { once: true }));
      });
    const initial = minimalState();
    initial.sessionsByWorkspace.set("workspace_thread", [{ session_id: sessionId, thread_id: main } as NonNullable<AppState["currentSession"]>]);
    const mirror = createAppStateMirror(initial);
    function Harness({ threadId }: { threadId: string }): React.ReactNode {
      useSessionMessageStream({ apiPort: 49_883, sessionId, threadId,
        workspaceId: "workspace_thread", sessionCacheKey: scope, setState: mirror.setState, reconcileHistory });
      return null;
    }
    let renderer!: ReactTestRenderer;
    try {
      await act(async () => { renderer = create(<Harness threadId={main} />); });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
      await act(async () => callbacks.get(main)!({ ...streamEvent("same", sessionId, turnId, 1, "stream.opened", {}), thread_id: main }));
      expect(mirror.current().messageStreamsByTurnStream?.get(`${scope}::${main}::strm_same`)?.threadId).toBe(main);
      await act(async () => { renderer.update(<Harness threadId={child} />); });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
      expect(requests).toEqual([main, child]);
      await act(async () => callbacks.get(child)!({ ...streamEvent("same", sessionId, turnId, 1, "stream.opened", {}), thread_id: child }));
      expect(mirror.current().messageStreamsByTurnStream?.size).toBe(2);
      mirror.setState((previous) => ({ ...previous,
        currentSession: { session_id: sessionId, thread_id: child } as NonNullable<AppState["currentSession"]>,
        currentSessionWorkspaceId: "workspace_thread", activeGatewayWorkspaceId: "workspace_thread", status: "child 正在运行",
        activeJobIdsByThreadScope: new Map([[scope, "another-job"]]),
        pendingConversations: new Map([[scope, [{ conversationId: "same-message", displayMode: "live", sessionId,
          threadId: child, turnId, jobId: "child-job", executionId: "execution-child", userMessage: null, assistantMessages: [], events: [],
          status: "running", pending: true, source: "pending" }]]]),
      }));
      const before = mirror.current();
      await act(async () => { callbacks.get(main)!({ ...streamEvent("same", sessionId, turnId, 2, "stream.failed", {
        code: "old-failure", message: "main 的迟到失败", resumable: false,
      }), thread_id: main }); });
      expect(mirror.current()).toBe(before);
      expect(mirror.current().activeJobIdsByThreadScope.get(scope)).toBe("another-job");
      expect(mirror.current().pendingConversations.get(scope)?.[0]?.pending).toBe(true);
      await act(async () => { callbacks.get(child)!({ ...streamEvent("same", sessionId, turnId, 2, "stream.completed", {}), thread_id: child, job_id: "child-job" }); });
      expect(mirror.current().activeJobIdsByThreadScope.get(scope)).toBe("another-job");
      expect(mirror.current().pendingConversations.get(scope)?.[0]).toMatchObject({ jobId: "child-job", pending: false, status: "done" });
      expect(mirror.current().messageStreamsByTurnStream?.get(`${scope}::${child}::strm_same`)?.streamStatus).toBe("completed");
    } finally {
      if (renderer) act(() => renderer.unmount());
      streamSpy.mockRestore();
    }
  });

  for (const fails of [false, true]) {
    test(`同 Session ID 切 Gateway 后，旧请求日志${fails ? "失败" : "成功"}不覆盖新 owner`, async () => {
      const sessionId = "ses_same_logs";
      const mirror = createAppStateMirror({ ...minimalState(), currentSession: { session_id: sessionId, thread_id: "thr_00000000400070008000000000000002" } as AppState["currentSession"],
        currentSessionWorkspaceId: "gateway_logs_a", activeGatewayWorkspaceId: "gateway_logs_a", contentView: "requests" });
      const gate = createDeferredResult<Awaited<ReturnType<typeof api.getLLMRequestLogs>>>();
      const logSpy = spyOn(api, "getLLMRequestLogs").mockImplementation(async () => {
        const logs = await gate.promise;
        if (fails) throw new Error("旧 Gateway 日志失败");
        return logs;
      });
      let refresh!: ReturnType<typeof useRequestLogLoader>["refreshLLMRequestLogs"];
      function Logs({ workspaceId }: { workspaceId: string }): React.ReactNode {
        refresh = useRequestLogLoader({ apiPort: 49_763, workspaceId, setState: mirror.setState }).refreshLLMRequestLogs;
        return null;
      }
      let renderer!: ReactTestRenderer;
      await act(async () => { renderer = create(<Logs workspaceId="gateway_logs_a" />); });
      try {
        const oldRead = refresh(sessionId);
        mirror.setState((previous) => ({ ...previous, currentSessionWorkspaceId: "gateway_logs_b", activeGatewayWorkspaceId: "gateway_logs_b",
          status: "新 Gateway 日志状态", llmRequestLogsLoading: false, llmRequestLogsError: null }));
        const newOwner = mirror.current();
        await act(async () => { renderer.update(<Logs workspaceId="gateway_logs_b" />); });
        gate.release({ items: [] });
        await oldRead;
        expect(logSpy).toHaveBeenCalledWith(49_763, sessionId, "gateway_logs_a", expect.any(AbortSignal), undefined);
        expect(logSpy.mock.calls[0]?.[3]?.aborted).toBe(true);
        expect(mirror.current()).toBe(newOwner);
      } finally {
        act(() => renderer.unmount()); logSpy.mockRestore();
      }
    });
  }

  test("权威列表删除 owner 后，在途消息流 callback 不能重建被清除的缓存", async () => {
    installGatewayTestWindow(49_762);
    const sessionId = "ses_deleted_stream";
    const workspaceId = "gateway_deleted_stream";
    const scope = sessionScopeKey(workspaceId, sessionId);
    let onEvent!: (event: MessageStreamEvent) => void;
    const streamSpy = spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
      onEvent = options!.onEvent!;
      await new Promise<void>((resolve) => options!.signal!.addEventListener("abort", () => resolve(), { once: true }));
    });
    const { mirror, Harness } = streamHarness({ port: 49_762, sessionId, turnId: "turn_deleted", workspaceId });
    const { unmount } = await renderHarness(Harness);
    try {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 150)); });
      expect(onEvent).toBeDefined();
      await act(async () => onEvent(streamEvent("deleted", sessionId, "turn_deleted", 1, "stream.opened", {})));
      expect(mirror.current().messageStreamsByTurnStream?.size).toBe(1);
      mirror.setState((previous) => applySessionListConvergence(previous, workspaceId, []));
      await act(async () => {
        onEvent(streamEvent("deleted", sessionId, "turn_deleted", 1, "stream.opened", { status: "open" }));
      });
      expect(mirror.current().messageStreamsByTurnStream?.has(`${scope}::thr_00000000400070008000000000000002::strm_deleted`)).toBe(false);
      expect(mirror.current().messageStreamsByTurnStream?.size).toBe(0);
    } finally {
      unmount(); streamSpy.mockRestore();
    }
  });

  test("首个 503 由共享入口有限退避重试，随后 200 继续消费终态", async () => {
    const port = 49_410;
    installGatewayTestWindow(port);
    let streamRequests = 0;
    installGatewayFetch(({ init }) => {
      expectOwnerHeaders(init);
      streamRequests += 1;
      if (streamRequests === 1) {
        return new Response("not ready", { status: 503, statusText: "Service Unavailable" });
      }
      return terminalStreamResponse("stream_retry", "ses_stream_retry", "turn_stream_retry");
    }, { token: "stream-retry-token" });

    const { mirror, Harness } = streamHarness({
      port,
      sessionId: "ses_stream_retry",
      turnId: "turn_stream_retry",
      workspaceId: WORKSPACE_KEY,
    });
    const { unmount } = await renderHarness(Harness);
    try {
      const deadline = performance.now() + 4_000;
      while (streamOf(mirror)?.connectionStatus !== "terminal" && performance.now() < deadline) {
        await act(async () => { await new Promise(resolve => setTimeout(resolve, 25)); });
      }
    } finally { unmount(); }

    expect(streamRequests).toBe(2);
    expect(streamOf(mirror)?.streamStatus).toBe("completed");
    expect(streamOf(mirror)?.connectionStatus).toBe("terminal");
    expect(streamOf(mirror)?.protocolError).toBeNull();
  });

  test("组件更新不会重新建立已连接的消息流", async () => {
    const port = 49_411;
    installGatewayTestWindow(port);
    let streamRequests = 0;
    let releaseStream: ((response: Response) => void) | undefined;
    installGatewayFetch(({ init }) => {
      expectOwnerHeaders(init);
      streamRequests += 1;
      return new Promise<Response>((resolve) => {
        releaseStream = resolve;
      });
    }, { token: "stable-stream-token" });

    const { mirror, Harness } = streamHarness({
      port,
      sessionId: "ses_stream_stable",
      turnId: "turn_stream_stable",
      workspaceId: WORKSPACE_KEY,
    });
    const { renderer, unmount } = await renderHarness(Harness);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 180));
    });
    expect(streamRequests).toBe(1);

    await act(async () => {
      renderer.update(<Harness />);
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(streamRequests).toBe(1);

    await act(async () => {
      releaseStream?.(terminalStreamResponse("stream_stable", "ses_stream_stable", "turn_stream_stable"));
      await new Promise((resolve) => setTimeout(resolve, 80));
    });
    expect(streamOf(mirror)?.streamStatus).toBe("completed");
    unmount();
  });

  test("收到终态事件后不等待 事件流关闭就清理前端运行态", async () => {
    const port = 49_412;
    installGatewayTestWindow(port);
    installGatewayFetch(
      ({ init }) => {
        expectOwnerHeaders(init);
        return openAfterTerminalStreamResponse();
      },
      { token: "stream-terminal-token" },
    );

    const initialState = minimalState();
    initialState.activeJobIdsByThreadScope.set(sessionScopeKey(WORKSPACE_KEY, "ses_stream_open"), "job_stream_open");
    initialState.pendingConversations.set(sessionScopeKey(WORKSPACE_KEY, "ses_stream_open"), [{
      conversationId: "msg_stream_open", threadId: "thr_00000000400070008000000000000002", displayMode: "live", sessionId: "ses_stream_open",
      userMessage: null, events: [], status: "running", jobId: "job_stream_open",
      turnId: "turn_stream_open", pending: true, source: "pending",
    }]);
    const { mirror, Harness } = streamHarness({
      port,
      sessionId: "ses_stream_open",
      turnId: "turn_stream_open",
      workspaceId: WORKSPACE_KEY,
      initialState,
    });
    await runFor(Harness, 200);

    expect(mirror.current().activeJobIdsByThreadScope.has(sessionScopeKey(WORKSPACE_KEY, "ses_stream_open"))).toBe(false);
    expect(streamOf(mirror)?.streamStatus).toBe("completed");
  });

  test("旧工作区迟到终态仍清理旧队列，但不覆盖新 owner 状态", async () => {
    const port = 49_414;
    installZeroDelayWindow();
    const sessionId = "ses_same_id";
    const turnId = "turn_old_owner";
    const oldWorkspaceId = "ws_old_owner";
    const newWorkspaceId = "ws_new_owner";
    const oldScope = sessionScopeKey(oldWorkspaceId, sessionId);
    let onEvent: ((event: MessageStreamEvent) => void) | undefined;
    const streamSpy = spyOn(messageStreamApi, "streamThreadTranscript")
      .mockImplementation(async (_port, _owner, options) => {
        onEvent = options?.onEvent;
        await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve(), { once: true });
        });
      });

    const initialState = minimalState();
    initialState.currentSession = { session_id: sessionId, thread_id: "thr_00000000400070008000000000000002" } as AppState["currentSession"];
    initialState.currentSessionWorkspaceId = oldWorkspaceId;
    initialState.activeGatewayWorkspaceId = oldWorkspaceId;
    initialState.status = "旧 owner 状态";
    initialState.sessionsByWorkspace.set(oldWorkspaceId, [{ session_id: sessionId, thread_id: "thr_00000000400070008000000000000002" } as NonNullable<AppState["currentSession"]>]);
    initialState.activeJobIdsByThreadScope.set(oldScope, "job_old_owner");
    initialState.pendingConversations.set(oldScope, [{
      conversationId: "msg_old_owner", threadId: "thr_00000000400070008000000000000002",
      displayMode: "live",
      sessionId,
      userMessage: null,
      assistantMessages: [],
      events: [],
      status: "running",
      jobId: "job_old_owner",
      turnId,
      pending: true,
      activeJobOverlay: true,
      source: "pending",
    }] as never);

    let latestState = initialState;
    let updateAppState: React.Dispatch<React.SetStateAction<AppState>> | undefined;
    function Harness(): React.ReactNode {
      const [state, setState] = React.useState(initialState);
      latestState = state;
      updateAppState = setState;
      useSessionMessageStream({ threadId: "thr_00000000400070008000000000000002",
        apiPort: port,
        sessionId,
        workspaceId: oldWorkspaceId,
        sessionCacheKey: oldScope,
        setState, reconcileHistory,
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness />);
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(streamSpy).toHaveBeenCalledTimes(1);
    expect(onEvent).toBeDefined();

    act(() => {
      updateAppState?.((previous) => ({
        ...previous,
        currentSessionWorkspaceId: newWorkspaceId,
        activeGatewayWorkspaceId: newWorkspaceId,
        status: "新 owner 状态",
      }));
    });
    await act(async () => {
      onEvent?.(streamEvent("old_owner", sessionId, turnId, 1, "stream.opened", { status: "open" }));
      onEvent?.(streamEvent("old_owner", sessionId, turnId, 2, "stream.interrupted", {
        interrupt_request_id: "intr_old_owner",
        status: "interrupted",
      }));
      await Promise.resolve();
    });

    expect(latestState.status).toBe("新 owner 状态");
    expect(latestState.activeJobIdsByThreadScope.has(oldScope)).toBe(false);
    expect(latestState.pendingConversations.get(oldScope)?.[0]?.turnStatus).toBe("cancelled");
    act(() => renderer!.unmount());
    streamSpy.mockRestore();
  });

  test("真实 React 异步状态更新不会丢失增量事件游标和正文", async () => {
    const port = 49_413;
    installGatewayTestWindow(port);
    const messageStreamUrls: string[] = [];
    let streamRequests = 0;
    installGatewayFetch(({ url, init }) => {
      expectOwnerHeaders(init);
      messageStreamUrls.push(url);
      streamRequests += 1;
      return streamRequests === 1
        ? partialStreamResponse()
        : eventResponse([
            streamEvent("stream_async", "ses_stream_async", "turn_stream_async", 5, "stream.completed", {}),
          ]);
    }, { token: "stream-async-token" });

    // 本用例必须走真实 React 状态更新，才能复现异步 setState 下的游标丢失，
    // 因此保留独立的 useState Harness，不复用闭包镜像夹具。
    const initialState = minimalState();
    initialState.sessionsByWorkspace.set(WORKSPACE_KEY, [
      { session_id: "ses_stream_async", thread_id: "thr_00000000400070008000000000000002" } as NonNullable<AppState["currentSession"]>,
    ]);
    let latestState = initialState;
    function Harness(): React.ReactNode {
      const [state, setState] = React.useState(initialState);
      latestState = state;
      useSessionMessageStream({ threadId: "thr_00000000400070008000000000000002",
        apiPort: port,
        sessionId: "ses_stream_async",
        workspaceId: WORKSPACE_KEY,
        sessionCacheKey: sessionScopeKey(WORKSPACE_KEY, "ses_stream_async"),
        setState, reconcileHistory,
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness />);
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 1_500));
    });

    expect(messageStreamUrls).toHaveLength(2);
    const reconnectUrl = new URL(messageStreamUrls[1]!, "http://localhost");
    expect(reconnectUrl.searchParams.get("after_seq")).toBe("4");
    const stream = [...(latestState.messageStreamsByTurnStream ?? new Map()).values()][0];
    expect(stream?.blocks[0]?.text).toBe("实时增量");
    expect(stream?.streamStatus).toBe("completed");
    act(() => renderer!.unmount());
  });
});

describe("useSessionMessageStream 终态 failure 归一", () => {
  // 真实线格式：proto3 string 无 presence，空 message 会在编码时整个键被省略，
  // 因此「缺失 message」与「显式空串」都必须按同一语义处理。
  const cases: Array<{ label: string; snapshotFailure: string; eventPayload: Record<string, unknown>; expectStatus: string }> = [
    {
      label: "空串 message",
      snapshotFailure: JSON.stringify({ code: "execution_error", message: "" }),
      eventPayload: { code: "execution_error", message: "" },
      expectStatus: "任务失败前",
    },
    {
      label: "缺失 message",
      snapshotFailure: JSON.stringify({ code: "execution_error", after_interrupt_requested: false, resumable: false }),
      eventPayload: { code: "execution_error", resumable: false },
      expectStatus: "任务失败前",
    },
    {
      // 非字符串 message：前端校验只要求 payload 是对象，不会拦下非法 failure；
      // 唯一归一实现必须判定为无效 failure，不得伪造 "任务失败: 42" 这类假文案。
      label: "非字符串 message",
      snapshotFailure: JSON.stringify({ code: "execution_error", message: 42 }),
      eventPayload: { code: "execution_error", message: 42 },
      expectStatus: "任务失败前",
    },
    {
      label: "合法 message",
      snapshotFailure: JSON.stringify({ code: "execution_error", message: "真实失败原因" }),
      eventPayload: { code: "execution_error", message: "真实失败原因" },
      expectStatus: "任务失败: 真实失败原因",
    },
  ];

  async function runFailureCase(
    port: number,
    response: Response,
  ): Promise<{ status: string; failure: unknown }> {
    installGatewayTestWindow(port);
    installGatewayFetch(({ init }) => {
      expectOwnerHeaders(init);
      return response;
    }, { token: "failure-norm-token" });
    const initialState = minimalState();
    initialState.status = "任务失败前";
    initialState.currentSession = { session_id: "ses_failure_norm", thread_id: "thr_00000000400070008000000000000002" } as NonNullable<AppState["currentSession"]>;
    initialState.currentSessionWorkspaceId = WORKSPACE_KEY;
    initialState.activeGatewayWorkspaceId = WORKSPACE_KEY;
    const { mirror, Harness } = streamHarness({
      port,
      sessionId: "ses_failure_norm",
      turnId: "turn_failure_norm",
      workspaceId: WORKSPACE_KEY,
      initialState,
    });
    await runFor(Harness, 250);
    return { status: mirror.current().status, failure: streamOf(mirror)?.failure };
  }

  let port = 49_510;
  for (const testCase of cases) {
    test(`${testCase.label}：stream.failed 与 stream.snapshot 归一一致`, async () => {
      port += 1;
      const eventResult = await runFailureCase(port, failedStreamResponse(testCase.eventPayload));
      port += 1;
      const snapshotResult = await runFailureCase(port, snapshotStreamResponse(testCase.snapshotFailure));

      expect(snapshotResult.status).toBe(eventResult.status);
      expect(snapshotResult.status).toBe(testCase.expectStatus);
      expect(snapshotResult.failure).toEqual(eventResult.failure);
    });
  }
});

describe("useSessionMessageStream 连接与终态语义", () => {
  test("协议非法事件必须写出可见诊断，不能只标记断开后无限静默重连", async () => {
    const port = 49_719;
    installGatewayTestWindow(port);
    installGatewayFetch(
      ({ init }): Response => {
        expectOwnerHeaders(init);
        return new Response(
          // 信封缺失 event_id / turn_stream_id：非法事件，重复取同一字节永远失败。
          JSON.stringify({ type: "event", event: "block.delta", id: "1", data:
            { session_id: "ses_protocol", turn_id: "turn_protocol", event_seq: 1, type: "block.delta", payload: {} } }) + "\n",
          { status: 200, headers: { "content-type": "application/x-ndjson", "X-Message-Stream-ID": "strm_test" } },
        );
      },
      { token: "ms-protocol-token" },
    );

    const { mirror, Harness } = streamHarness({
      port,
      sessionId: "ses_protocol",
      turnId: "turn_protocol",
      workspaceId: WORKSPACE_KEY,
    });
    await runFor(Harness, 250);

    // 非法协议事件不会自愈；必须把真实原因写进诊断字段供用户与开发者定位。
    expect(mirror.current().status).toContain("消息流事件缺少合法的信封字段");
  });

  test("interrupted 终态归类为已取消而不是任务失败", async () => {
    const port = 49_721;
    installGatewayTestWindow(port);
    installGatewayFetch(({ init }) => {
      expectOwnerHeaders(init);
      return eventResponse([
        streamEvent("cancel", "ses_cancel", "turn_cancel", 1, "stream.opened", {}),
        streamEvent("cancel", "ses_cancel", "turn_cancel", 2, "stream.interrupted", { interrupt_request_id: "ir_1", status: "interrupted" }),
      ]);
    }, { token: "ms-guard-cancel-token" });

    const initialState = minimalState();
    initialState.status = "任务失败前";
    initialState.currentSession = { session_id: "ses_cancel", thread_id: "thr_00000000400070008000000000000002" } as NonNullable<AppState["currentSession"]>;
    initialState.currentSessionWorkspaceId = WORKSPACE_KEY;
    initialState.activeGatewayWorkspaceId = WORKSPACE_KEY;
    initialState.activeJobIdsByThreadScope.set(sessionScopeKey(WORKSPACE_KEY, "ses_cancel"), "job_cancel");
    initialState.pendingConversations.set(sessionScopeKey(WORKSPACE_KEY, "ses_cancel"), [
      {
        conversationId: "msg_cancel", threadId: "thr_00000000400070008000000000000002",
        displayMode: "live",
        sessionId: "ses_cancel",
        userMessage: null,
        assistantMessages: [],
        events: [],
        status: "running",
        jobId: "job_cancel",
        turnId: "turn_cancel",
        pending: true,
        activeJobOverlay: true,
        source: "pending",
      },
    ] as never);
    const { mirror, Harness } = streamHarness({
      port,
      sessionId: "ses_cancel",
      turnId: "turn_cancel",
      workspaceId: WORKSPACE_KEY,
      initialState,
    });
    await runFor(Harness, 250);

    // 用户主动取消产生的 interrupted 必须归入 cancelled，不能报成任务失败。
    expect(mirror.current().status).toBe("任务已取消");
    const pending = mirror.current().pendingConversations.get(sessionScopeKey(WORKSPACE_KEY, "ses_cancel")) ?? [];
    expect(pending[0]?.turnStatus).toBe("cancelled");
  });

  test("组件卸载会 abort 在途消息流连接", async () => {
    const port = 49_722;
    installGatewayTestWindow(port);
    let streamSignal: AbortSignal | null = null;
    const hanging = createDeferredResult<Response>();
    installGatewayFetch(({ path, init }) => {
      expectOwnerHeaders(init);
      if (path.includes("/transcript/events")) {
        streamSignal = init?.signal ?? null;
        return hanging.promise;
      }
      return undefined;
    }, { token: "ms-guard-abort-token" });

    const { Harness } = streamHarness({
      port,
      sessionId: "ses_abort",
      turnId: "turn_abort",
      workspaceId: WORKSPACE_KEY,
    });
    const { unmount } = await renderHarness(Harness);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200));
    });

    // 连接已建立且仍在途，卸载必须主动取消它，否则长连接会泄漏。
    expect(streamSignal).not.toBeNull();
    const signal = streamSignal as unknown as AbortSignal;
    expect(signal.aborted).toBe(false);
    unmount();
    expect(signal.aborted).toBe(true);
  });

});

test("换代首个权威快照可回退水位并撤下未提交尾文，同轮迟到快照仍被忽略", async () => {
  const port = 49_766, sessionId = "ses_recovered", turnId = "turn_recovered";
  installGatewayTestWindow(port);
  const { Harness, mirror } = streamHarness({ port, sessionId, turnId, workspaceId: WORKSPACE_KEY });
  let observe!: Parameters<typeof messageStreamApi.streamThreadTranscript>[2];
  spyOn(messageStreamApi, "streamThreadTranscript").mockImplementation(async (_port, _owner, options) => {
    observe = options;
    await new Promise<void>(resolve => options.signal.addEventListener("abort", () => resolve(), { once: true }));
  });
  const version = { projection_epoch: 3, history_view_revision: 5, active_turn_stream_id: "strm_tail", stream_epoch: "original" };
  const snapshot = (seq: number, text: string) => streamEvent("tail", sessionId, turnId, seq, "stream.snapshot", {
    snapshot_seq: seq, stream_epoch: version.stream_epoch, stream_status: "open", agent_loop_status: "running", current_attempt: 1,
    blocks: [{ block_id: "b", carrier_type: "text", status: "running", text, items: [] }],
    tool_calls: [], tool_executions: [], model_calls: [], activities: [], resource_refs: [], resumable: true,
  });
  const { unmount } = await renderHarness(Harness);
  try {
    observe.onHistoryVersion({ ...version });
    observe.onEvent(snapshot(8, "旧尾文"));
    for (const seq of [6, 6, 8]) {
      observe.onDisconnected(new Error("工作区重连"));
      if (seq === 8) version.projection_epoch++;
      else version.stream_epoch += "a";
      observe.onHistoryVersion({ ...version });
      expect(observe.cursor()).toBeNull();
      expect(streamOf(mirror)).toBeUndefined();
      const text = "正文" + seq + streamOf(mirror)?.blocks[0]?.text;
      observe.onEvent(snapshot(seq, text));
      observe.onEvent(snapshot(seq - 1, "迟到"));
      expect(streamOf(mirror)?.blocks[0]?.text).toBe(text);
      expect(observe.cursor()).toEqual({ turnStreamId: "strm_tail", streamEpoch: version.stream_epoch, afterSeq: seq });
    }
    const outOfOrder = (seq: number, text: string) => observe.onEvent(streamEvent(
      "tail", sessionId, turnId, seq, "block.delta", { block_id: "b", operation: "append", text },
    ));
    expect(() => outOfOrder(10, "🌍".repeat(70_000))).toThrow("超过接收上限");
    observe.onDisconnected(new Error("超出缓冲"));
    expect(observe.cursor()).toBeNull();
    observe.onHistoryVersion({ ...version });
    observe.onEvent(snapshot(10, "新基线"));
    expect(() => outOfOrder(12, "尾")).toThrow("event_seq 不连续");
    observe.onDisconnected(new Error("短缺口"));
    expect(observe.cursor()?.afterSeq).toBe(10);
    observe.onHistoryVersion({ ...version });
    observe.onEvent(snapshot(11, "中间"));
    expect(observe.cursor()?.afterSeq).toBe(12);
    expect(streamOf(mirror)?.blocks[0]?.text).toBe("中间尾");
    const covered = snapshot(12, "同水位旧正文");
    if (covered.type !== "stream.snapshot") throw new Error("缺少快照");
    covered.payload.history_handoff = {view_id:"new", view_revision:20, snapshot_seq:12,
      item_count:4, tool_count:1, reasoning_count:1, subcall_count:0};
    observe.onEvent(covered);
    expect(streamOf(mirror)?.historyHandoff?.view_revision).toBe(20);
    expect(streamOf(mirror)?.blocks[0]?.text).toBe("中间尾");
    observe.onDisconnected(new Error("工作区换代"));
    observe.onHistoryVersion({ ...version, active_turn_stream_id: null, stream_epoch: null });
    expect(observe.cursor()).toBeNull();
    expect(streamOf(mirror)).toBeUndefined();
  } finally { unmount(); }
});
