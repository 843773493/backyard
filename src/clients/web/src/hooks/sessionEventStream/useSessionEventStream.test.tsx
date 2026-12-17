import { gatewayWorkspaceKey, workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as traceStream from "../../api/stream/sessionTraceStream";
import { TraceCursorGoneError } from "../../api/stream/sessionTraceStream";
import { HttpRequestError } from "../../api/http";
import { SseProtocolError } from "../../sse/sseClient";
import type { AppState } from "../../types/frontend";
import { SESSION_STREAM_MAX_RECONNECT_ATTEMPTS } from "./sessionEventStreamPolicy";
import { useSessionEventStream } from "./useSessionEventStream";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";
import { flushSessionStreamEventBatch } from "./batchUpdates";
import { INITIAL_APP_STATE } from "../app/appStateSeed";
import type { Session, SessionStreamEvent } from "../../types/backend";
import { useSessionLifecycleActions } from "../session/useSessionLifecycleActions";
import { createSessionHookState } from "../../tests/fixtures/session/appState";
import { sessionScopeKey } from "../../state/session/sessionScope";
import * as pendingApi from "../../pendingRequestsApi";
import { cloneMaps } from "../../state/appStateMaps";

const workspaceKey = (workspaceId: string) => gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: workspaceId });

test("真实 SSE 批次按完整 owner 写附件摘要并排除其它会话的 payload", () => {
  const sessionId = "ses_same_attachments";
  const scope = `gateway_a::${sessionId}`;
  const otherScope = `gateway_b::${sessionId}`;
  let current: AppState = { ...INITIAL_APP_STATE, currentSession: { session_id: sessionId } as AppState["currentSession"],
    currentSessionWorkspaceId: "gateway_a", eventQueuesByThreadScope: new Map(), pendingConversations: new Map(),
    pendingQueueVersions: new Map(),
    sessionAttachmentSummaries: new Map([[otherScope, { count: 1, names: ["B.txt"], latestAt: null }]]) };
  const event = (payloadSession: string, name: string): SessionStreamEvent => ({
    event_id: `event_${payloadSession}`, session_id: sessionId, thread_id: "thr_00000000700070008000000000000001", job_id: "job_attachment", type: "message_created",
    phase: "message", title: "创建消息", content: "", timestamp: "2026-10-14T00:00:00Z",
    raw: { payload: { session_id: payloadSession, attachments: [{ file_id: name, name }] } },
  });
  flushSessionStreamEventBatch([event("ses_foreign", "foreign.txt"), event(sessionId, "A.txt")], {
    apiPort: 49_900, sessionId, workspaceId: "gateway_a", sessionCacheKey: scope,
    setState: (update) => { current = typeof update === "function" ? update(current) : update; },
  });
  expect(current.sessionAttachmentSummaries.get(scope)?.names).toEqual(["A.txt"]);
  expect(current.sessionAttachmentSummaries.get(otherScope)?.names).toEqual(["B.txt"]);
  expect(current.sessionAttachmentSummaries.has(sessionId)).toBe(false);
});

test("Trace保留Goal诊断事件，但不能第二次写入统一任务的Goal镜像", () => {
  const sessionId = "session-goal-trace";
  const goal = { goal_id: "goal-one", session_id: sessionId, thread_id: "main", objective: "任务快照的目标", status: "paused" as const,
    token_budget: null, tokens_used: 7, time_used_seconds: 2, revision: 1, control_revision: 1, sync_version: 3,
    created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z" };
  let current: AppState = { ...INITIAL_APP_STATE, currentSession: { session_id: sessionId, thread_id: "main" } as AppState["currentSession"],
    currentSessionWorkspaceId: "workspace", currentGoal: goal, currentGoalSyncVersion: 3, currentGoalControlRevision: 1 };
  flushSessionStreamEventBatch([{ event_id: "trace-goal", session_id: sessionId, thread_id: "main", job_id: "job", type: "goal_cleared",
    phase: "goal", title: "目标清空", content: "", timestamp: "2026-11-15T00:00:00Z",
    raw: { payload: { session_id: sessionId, thread_id: "main", control_revision: 2, sync_version: 4 } },
  }], { apiPort: 8111, sessionId, workspaceId: "workspace", sessionCacheKey: "workspace-session-main", threadId: "main",
    setState: update => { current = typeof update === "function" ? update(current) : update; } });
  expect(current.currentGoal).toBe(goal);
  expect(current.currentGoalSyncVersion).toBe(3);
  expect(current.eventQueuesByThreadScope.get("workspace-session-main")?.some(item =>
    item.kind === "trace" && item.event.type === "goal_cleared")).toBe(true);
});

const originalFetch = globalThis.fetch;

test.each(["enqueued", "pending_policy_updated", "pending_order_updated", "boundary_turn_end"])("队列水位通知 %s 重读精确 Thread 快照", async reason => {
  const sessionId = "ses_queue_events", threadId = "thr_queue_events", scope = "queue-events";
  let current: AppState = { ...cloneMaps(INITIAL_APP_STATE), currentSessionWorkspaceId: "workspace",
    currentSession: { session_id: sessionId, thread_id: threadId } as Session };
  const snapshot = { session_id: sessionId, thread_id: threadId, active_job_id: null,
    requests: [], snapshot_version: 12, thread_revision: 12 };
  const read = spyOn(pendingApi, "listThreadPendingRequests").mockResolvedValue(snapshot);
  try {
    flushSessionStreamEventBatch([{ event_id: `evt_${reason}`, session_id: sessionId, thread_id: threadId, job_id: "job_active",
      type: "status_change", phase: "queue", title: "队列更新", content: "", timestamp: "2026-11-17T00:00:00Z",
      raw: { payload: { reason, status: "running", queue_snapshot_version: 12 } },
    }], { apiPort: 8111, sessionId, threadId, workspaceId: "workspace", sessionCacheKey: scope,
      setState: update => { current = typeof update === "function" ? update(current) : update; } });
    await flush();
    expect(read).not.toHaveBeenCalled();
    expect(current.pendingQueueVersions.get(scope)?.get(threadId)).toBeUndefined();
  } finally { read.mockRestore(); }
});

function workspaceRequestTarget(workspaceId: string) {
  const owner = workspaceOwnerFromKey(workspaceId);
  return { gateway_id: owner.gatewayId, workspace_id: owner.workspaceId };
}
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
const originalDocumentDescriptor = Object.getOwnPropertyDescriptor(globalThis, "document");

afterEach(() => {
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindowDescriptor);
  restoreGlobalDescriptor("document", originalDocumentDescriptor);
});

/** 最小 window/document 桩：定时器压成 0 延迟，避免真实退避把测试拖到分钟级。 */
function installWindow(): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (handler: () => void) => globalThis.setTimeout(handler, 0),
      clearTimeout: (id: number) => globalThis.clearTimeout(id),
      setInterval: () => 0,
      clearInterval: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    },
  });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      visibilityState: "hidden",
      hasFocus: () => false,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    },
  });
}

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

async function mountSessionStream(
  state: { value: AppState },
): Promise<ReactTestRenderer> {
  function Probe(): React.ReactNode {
    useSessionEventStream({
      apiPort: 49_902,
      sessionId: "session-reconnect",
      workspaceId: workspaceKey("workspace-reconnect"),
      workspaceRequestTarget: workspaceRequestTarget(workspaceKey("workspace-reconnect")),
      sessionCacheKey: sessionScopeKey(workspaceKey("workspace-reconnect"), "session-reconnect"),
      timelineReady: true,
      initialEventCursor: null,
      refreshTurnHistory: () => undefined,
      loadTerminalJobTurn: async () => undefined,
      setState: (update) => {
        state.value = typeof update === "function"
          ? update(state.value)
          : update;
      },
    });
    return null;
  }
  let renderer: ReactTestRenderer | undefined;
  await act(async () => {
    renderer = create(<Probe />);
  });
  return renderer!;
}

function initialAppState(): AppState {
  return { status: "准备就绪" } as unknown as AppState;
}

for (const entry of ["session", "workspace"] as const) {
  test(`${entry} 选择经真实 React 合并 A→B→A 后保留 A 订阅，提交 B 后清理并连接 B`, async () => {
    installWindow();
    const sessionA = { session_id: "ses_selection_a", title: "会话 A" } as Session;
    const sessionB = { session_id: "ses_selection_b", title: "会话 B" } as Session;
    const workspaceA = workspaceKey("gw_selection_a");
    const workspaceB = entry === "workspace" ? workspaceKey("gw_selection_b") : workspaceA;
    const targets = [workspaceRequestTarget(workspaceA), workspaceRequestTarget(workspaceB)];
    const initial = createSessionHookState({
      workspaceId: workspaceA, currentSession: sessionA, sessions: [sessionA, sessionB],
      gatewayWorkspaces: targets.map((target) => ({
        gateway_id: target.gateway_id, workspace_id: target.workspace_id, name: target.workspace_id,
      })),
    });
    initial.sessionsByWorkspace.set(workspaceB, workspaceB === workspaceA ? [sessionA, sessionB] : [sessionB]);
    const subscriptions: Array<{
      sessionId: string;
      workspaceId: string | null | undefined;
      signal: AbortSignal;
      onEvent: NonNullable<NonNullable<Parameters<typeof traceStream.streamSessionEvents>[2]>["onEvent"]>;
    }> = [];
    const streamSpy = spyOn(traceStream, "streamSessionEvents").mockImplementation(
      async (_port, sessionId, options) => {
        if (!options?.signal || !options.onEvent) throw new Error("真实订阅缺少 signal 或事件消费者");
        subscriptions.push({ sessionId, workspaceId: options.workspaceId,
          signal: options.signal, onEvent: options.onEvent });
        await new Promise<void>((resolve) => options.signal!.addEventListener("abort", () => resolve(), { once: true }));
      },
    );
    let latest = initial;
    let actions: ReturnType<typeof useSessionLifecycleActions> | null = null;
    let invalidations = 0;
    const invalidateAgentState = () => { invalidations += 1; };
    const refreshTurnHistory = () => undefined;
    const loadTerminalJobTurn = async () => undefined;
    function Harness(): React.ReactNode {
      const [current, setState] = React.useState(initial);
      const currentRef = React.useRef(current);
      currentRef.current = current;
      latest = current;
      const readState = React.useCallback(() => currentRef.current, []);
      const selectionIntentRef = React.useRef(0);
      const workspaceId = current.currentSessionWorkspaceId ?? current.activeGatewayWorkspaceId;
      const { abortCurrentStream } = useSessionEventStream({
        apiPort: 49_908, sessionId: current.currentSession?.session_id ?? null,
        workspaceId, workspaceRequestTarget: targets.find((target) => gatewayWorkspaceKey(target) === workspaceId) ?? null,
        sessionCacheKey: current.currentSession ? sessionScopeKey(workspaceId, current.currentSession.session_id) : null,
        timelineReady: true, initialEventCursor: null,
        refreshTurnHistory, loadTerminalJobTurn, setState,
      });
      actions = useSessionLifecycleActions({
        apiPort: 49_908, currentSession: current.currentSession,
        activeGatewayWorkspaceId: current.activeGatewayWorkspaceId,
        currentSessionGatewayWorkspaceId: workspaceId,
        defaultGatewayWorkspaceId: workspaceA, workspaceRequestTargets: targets,
        readState, setState, abortCurrentStream, invalidateAgentState, selectionIntentRef,
      });
      return null;
    }
    let renderer: ReactTestRenderer | undefined;
    const select = (workspaceId: string, sessionId: string) => {
      if (!actions) throw new Error("生命周期动作尚未挂载");
      if (entry === "session") actions.selectSession(sessionId);
      else actions.selectWorkspaceSession(workspaceId, sessionId);
    };
    try {
      act(() => { renderer = create(<Harness />); });
      await flush();
      expect(subscriptions).toHaveLength(1);
      const original = subscriptions[0];
      act(() => {
        select(workspaceB, sessionB.session_id);
        select(workspaceA, sessionA.session_id);
      });
      await flush();
      expect(latest.currentSession?.session_id).toBe(sessionA.session_id);
      expect(latest.currentSessionWorkspaceId).toBe(workspaceA);
      expect(original.signal.aborted).toBe(false);
      expect(subscriptions).toHaveLength(1);
      expect(invalidations).toBe(0);
      act(() => original.onEvent({
        event_id: "evt_selection_a", session_id: sessionA.session_id, thread_id: "thr_00000000700070008000000000000001", job_id: "job_selection_a",
        type: "model_text_delta", phase: "model", title: "模型增量", content: "A 仍接收事件",
        timestamp: "2026-10-14T00:00:00Z", raw: {},
      }, "cursor_selection_a"));
      await flush();
      expect(latest.eventQueuesByThreadScope.get(sessionScopeKey(workspaceA, sessionA.session_id))?.some(
        (event) => event.kind === "trace" && event.event.event_id === "evt_selection_a",
      )).toBe(true);
      act(() => select(workspaceB, sessionB.session_id));
      await flush();
      expect(original.signal.aborted).toBe(true);
      expect(subscriptions).toHaveLength(2);
      expect(subscriptions[1].sessionId).toBe(sessionB.session_id);
      expect(subscriptions[1].workspaceId).toBe(workspaceB);
      expect(invalidations).toBe(1);
      act(() => renderer!.unmount());
      renderer = undefined;
      expect(subscriptions[1].signal.aborted).toBe(true);
    } finally {
      if (renderer) act(() => renderer!.unmount());
      streamSpy.mockRestore();
    }
  });
}

describe("useSessionEventStream readiness", () => {
  test("Turn projection 尚未 ready 时不请求会话 Trace stream", async () => {
    let fetchCount = 0;
    globalThis.fetch = Object.assign(async () => {
      fetchCount += 1;
      throw new Error("partial 阶段不应连接网络");
    }, { preconnect: originalFetch.preconnect });

    function Harness(): React.ReactNode {
      useSessionEventStream({
        apiPort: 49_401,
        sessionId: "session-partial",
        workspaceId: workspaceKey("workspace-partial"),
        workspaceRequestTarget: workspaceRequestTarget(workspaceKey("workspace-partial")),
        sessionCacheKey: sessionScopeKey(workspaceKey("workspace-partial"), "session-partial"),
          timelineReady: false,
        initialEventCursor: null,
        refreshTurnHistory: () => undefined,
        loadTerminalJobTurn: async () => undefined,
        setState: (update) => {
          void update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer;
    await act(async () => {
      renderer = create(<Harness />);
      await Promise.resolve();
    });

    expect(fetchCount).toBe(0);
    act(() => renderer!.unmount());
  });
});

describe("useSessionEventStream 有界重连", () => {
  test.each([
    new HttpRequestError(401, "Unauthorized", "凭据已失效", "/stream", "request-auth"),
    new HttpRequestError(403, "Forbidden", "禁止观察当前工作区", "/stream", "request-denied"),
    new SseProtocolError("Trace 归属错误"),
  ])("协议和鉴权失败不伪装成网络断开并停止重试: %s", async (error) => {
    installWindow();
    const streamSpy = spyOn(traceStream, "streamSessionEvents").mockRejectedValue(error);
    const state = { value: initialAppState() };
    const renderer = await mountSessionStream(state);
    try {
      for (let round = 0; round < 10; round += 1) await flush();
      expect(streamSpy).toHaveBeenCalledTimes(1);
      expect(state.value.status).toContain("未确认");
      expect(state.value.sessionExecutionSyncError).toBe(error.message);
    } finally { act(() => renderer.unmount()); streamSpy.mockRestore(); }
  });

  test("Trace 重连和游标失效不重复查询独立执行订阅的快照", async () => {
    installWindow();
    const read = spyOn(pendingApi, "listThreadPendingRequests");
    const streamSpy = spyOn(traceStream, "streamSessionEvents").mockImplementation(async (_port, _session, options) => {
      options?.onConnected?.("route-new");
      throw new TraceCursorGoneError("expired");
    });
    const state = { value: initialAppState() };
    const renderer = await mountSessionStream(state);
    try {
      await flush();
      expect(read).not.toHaveBeenCalled();
    } finally { act(() => renderer.unmount()); streamSpy.mockRestore(); read.mockRestore(); }
  });

  test("共享入口交付的建连失败只报告一次，不在 Hook 外层重开预算", async () => {
    installWindow();
    const streamSpy = spyOn(traceStream, "streamSessionEvents")
      .mockRejectedValue(new Error("连接被拒绝"));
    const state = { value: initialAppState() };
    const renderer = await mountSessionStream(state);

    for (let round = 0; round < SESSION_STREAM_MAX_RECONNECT_ATTEMPTS + 10; round += 1) {
      await flush();
    }

    expect(streamSpy).toHaveBeenCalledTimes(1);
    expect(state.value.status).toContain("事件流已停止");
    expect(state.value.sessionExecutionSyncError).toBe("连接被拒绝");
    streamSpy.mockRestore();
    act(() => renderer.unmount());
  });

  test("共享入口恢复期间通过 onDisconnected 显示状态且不重建 Hook 订阅", async () => {
    installWindow();
    const streamSpy = spyOn(traceStream, "streamSessionEvents")
      .mockImplementation(async (_port, _sessionId, options) => {
        options?.onDisconnected?.(new TypeError("连接断开"));
        await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve(), { once: true });
        });
      });
    const state = { value: initialAppState() };
    const renderer = await mountSessionStream(state);

    await flush();
    expect(streamSpy).toHaveBeenCalledTimes(1);
    expect(state.value.status).toContain("正在由共享订阅恢复: 连接断开");
    streamSpy.mockRestore();
    act(() => renderer.unmount());
  });
});

describe("useSessionEventStream 有界游标失效恢复", () => {
  test("上游持续 410 时停在上限并给出可见终态，不再无上限重建事件流", async () => {
    installWindow();
    const streamSpy = spyOn(traceStream, "streamSessionEvents")
      .mockRejectedValue(new TraceCursorGoneError("stale-cursor"));
    const state = { value: initialAppState() };

    // 410 恢复会调用 refreshTurnHistory，真实链路里该调用会重载 Turn bootstrap
    // 并因 timelineReady 变化而重建事件流 effect。这里用 ready 的收敛来回放同一
    // 序列：若游标失效计数只放局部变量，每次 effect 重建都会把它清零。
    function Probe(): React.ReactNode {
      const [timelineReady, setTimelineReady] = React.useState(true);
      const refreshTurnHistory = React.useCallback(() => {
        setTimelineReady(false);
        globalThis.setTimeout(() => {
          setTimelineReady(true);
        }, 0);
      }, []);
      useSessionEventStream({
        apiPort: 49_903,
        sessionId: "session-cursor-gone",
        workspaceId: workspaceKey("workspace-cursor-gone"),
        workspaceRequestTarget: workspaceRequestTarget(workspaceKey("workspace-cursor-gone")),
        sessionCacheKey: sessionScopeKey(workspaceKey("workspace-cursor-gone"), "session-cursor-gone"),
          timelineReady,
        initialEventCursor: "stale-cursor",
        refreshTurnHistory,
        loadTerminalJobTurn: async () => undefined,
        setState: (update) => {
          state.value = typeof update === "function"
            ? update(state.value)
            : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer | undefined;
    await act(async () => {
      renderer = create(<Probe />);
    });

    // 冲刷远超上限的轮次：若游标失效计数缺失，重建次数会随轮次线性无界增长。
    for (let round = 0; round < 40; round += 1) {
      await flush();
    }

    expect(streamSpy.mock.calls.length)
      .toBe(SESSION_STREAM_MAX_RECONNECT_ATTEMPTS);
    expect(state.value.status).toContain("已停止自动恢复");
    streamSpy.mockRestore();
    act(() => renderer!.unmount());
  });

  test("连接建立并收到活动后游标失效计数归零，恢复重新获得完整预算", async () => {
    installWindow();
    let connectedCount = 0;
    // 每轮先真正建立连接（上报活动）再以 410 断开：onActivity 归零计数，
    // 因此只要持续有活动，就不能被误判为停止自动恢复。
    const streamSpy = spyOn(traceStream, "streamSessionEvents")
      .mockImplementation(async (_port, _sessionId, options) => {
        options?.onActivity?.();
        connectedCount += 1;
        throw new TraceCursorGoneError("stale-cursor");
      });
    const state = { value: initialAppState() };

    function Probe(): React.ReactNode {
      const [timelineReady, setTimelineReady] = React.useState(true);
      const refreshTurnHistory = React.useCallback(() => {
        setTimelineReady(false);
        globalThis.setTimeout(() => setTimelineReady(true), 0);
      }, []);
      useSessionEventStream({
        apiPort: 49_904,
        sessionId: "session-cursor-gone-active",
        workspaceId: workspaceKey("workspace-cursor-gone-active"),
        workspaceRequestTarget: workspaceRequestTarget(workspaceKey("workspace-cursor-gone-active")),
        sessionCacheKey: sessionScopeKey(workspaceKey("workspace-cursor-gone-active"), "session-cursor-gone-active"),
          timelineReady,
        initialEventCursor: "stale-cursor",
        refreshTurnHistory,
        loadTerminalJobTurn: async () => undefined,
        setState: (update) => {
          state.value = typeof update === "function"
            ? update(state.value)
            : update;
        },
      });
      return null;
    }

    let renderer: ReactTestRenderer | undefined;
    await act(async () => {
      renderer = create(<Probe />);
    });

    for (let round = 0; round < 30; round += 1) {
      await flush();
    }

    expect(connectedCount)
      .toBeGreaterThan(SESSION_STREAM_MAX_RECONNECT_ATTEMPTS + 1);
    expect(state.value.status).not.toContain("已停止自动恢复");
    streamSpy.mockRestore();
    act(() => renderer!.unmount());
  });
});

test("同源端口 0 的两个 Thread 各自连接并在卸载时取消自身订阅", async () => {
  installWindow();
  const workspace = workspaceKey("00000000-0000-0000-0000-000000000001");
  const signals: AbortSignal[] = [];
  const calls: string[] = [];
  const stream = spyOn(traceStream, "streamSessionEvents").mockImplementation(async (port, sessionId, options) => {
    expect(port).toBe(0); expect(sessionId).toBe("ses_parallel");
    expect(options?.workspaceId).toBe(workspace);
    calls.push(options!.threadId!); signals.push(options!.signal!);
    await new Promise<void>(resolve => options!.signal!.addEventListener("abort", () => resolve(), { once: true }));
  });
  const refresh = () => undefined;
  const load = async () => undefined;
  const setState = () => undefined;
  function Thread({ id }: { id: string }) {
    useSessionEventStream({ apiPort: 0, sessionId: "ses_parallel", threadId: id,
      workspaceId: workspace, workspaceRequestTarget: workspaceRequestTarget(workspace), sessionCacheKey: `${sessionScopeKey(workspace, "ses_parallel")}::${id}`,
      timelineReady: true, initialEventCursor: null,
      refreshTurnHistory: refresh, loadTerminalJobTurn: load, setState });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<><Thread id="a" /><Thread id="b" /></>); });
    await flush();
    expect([...calls].sort()).toEqual(["a", "b"]);
    expect(signals.every(signal => !signal.aborted)).toBe(true);
    act(() => renderer.unmount());
    expect(signals.every(signal => signal.aborted)).toBe(true);
  } finally { renderer?.unmount(); stream.mockRestore(); }
});
