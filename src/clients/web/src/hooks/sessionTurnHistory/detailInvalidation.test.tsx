import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import {
  HISTORY_SOURCE_BINDING,
  SESSION_ID,
  THREAD_ID,
  SCOPE_KEY,
  WORKSPACE_KEY,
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

afterEach(() => {
  restoreTurnHistoryTestGlobals();
});

describe("useSessionTurnHistory detail invalidation", () => {
  test("同 Session 重新加载后旧强刷完成不能抵扣新 scope 的刷新", async () => {
    const apiPort = 9116;
    const turnId = "turn_scope_force_refresh";
    installWindow(apiPort);
    let currentState = appState();
    let history!: ReturnType<typeof useSessionTurnHistory>;
    let detailCalls = 0;
    let releaseOld!: () => void;
    const oldGate = new Promise<void>((resolve) => { releaseOld = resolve; });
    globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
      const path = new URL(String(args[0]), `http://127.0.0.1:${apiPort}`).pathname;
      if (path === "/api/gateway/auth/local-credential") return Response.json({ data: { token: "force-scope-token" } });
      if (path.endsWith("/pending-requests")) return emptyPendingResponse();
      if (path.endsWith("/bootstrap")) return Response.json({ code: 0, message: "ok", request_id: "req_force_scope_bootstrap",
        data: { ...bootstrap("ready", 1), latest_turn: null } });
      if (path.endsWith("/history")) {
        const parameters = JSON.parse(String(args[1]?.body));
        if (parameters.direction === "tail") return emptyHistoryPageResponse("req_force_scope_tail");
        const requestNumber = ++detailCalls;
        if (requestNumber === 1) await oldGate;
        return Response.json({ code: 0, message: "ok", request_id: `req_force_scope_${requestNumber}`, data: {
          thread_id: THREAD_ID,
          ...HISTORY_SOURCE_BINDING,
          projection_epoch: 1, items: [{ ...turnDetail(1), turn_id: turnId,
            job_id: "job_scope_force_refresh", revision: requestNumber, final_response: `scope ${requestNumber}` }],
        } });
      }
      throw new Error(`测试收到未预期请求: ${path}`);
    }, { preconnect: originalFetch.preconnect });
    function Harness({ reloadNonce }: { reloadNonce: number }): React.ReactNode {
      history = useSessionTurnHistory({ apiPort, sessionId: SESSION_ID,
        workspaceId: WORKSPACE_KEY, sessionCacheKey: SCOPE_KEY,
        getCurrentTimeline: () => currentState.turnTimelinesByThreadScope.get(SCOPE_KEY) ?? null,
        reloadNonce, setState: (update) => {
          currentState = typeof update === "function" ? update(currentState) : update;
        } });
      return null;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<Harness reloadNonce={0} />); await wait(40); });
    let oldRefresh!: Promise<void>;
    await act(async () => {
      oldRefresh = history.loadTurnDetails([turnId], "terminal-old-scope", true);
      await wait(30);
    });
    expect(detailCalls).toBe(1);
    await act(async () => { renderer.update(<Harness reloadNonce={1} />); await wait(40); await oldRefresh; });
    await act(async () => { await history.loadTurnDetails([turnId], "terminal-new-scope", true); });
    expect(detailCalls).toBe(2);
    const refreshedTurn = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.turnsById[turnId];
    expect(refreshedTurn && "final_response" in refreshedTurn ? refreshedTurn.final_response : null).toBe("scope 2");
    await act(async () => { releaseOld(); await wait(30); });
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.turnsById[turnId]?.revision).toBe(2);
    act(() => renderer.unmount());
  });

  test("连续失效会在每个悬挂详情请求后追取更高 revision", async () => {
    const apiPort = 9116;
    installWindow(apiPort);
    let currentState = appState();
    let history: ReturnType<typeof useSessionTurnHistory> | null = null;
    let detailCalls = 0;
    let releaseFirst: () => void = () => undefined;
    let releaseSecond: () => void = () => undefined;
    const firstGate = new Promise<void>((resolve) => {
      releaseFirst = resolve;
    });
    const secondGate = new Promise<void>((resolve) => {
      releaseSecond = resolve;
    });
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const path = new URL(String(args[0]), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({ data: { token: "turn-history-dirty-token" } });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_bootstrap_dirty",
            data: bootstrap("ready", 1),
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          detailCalls += 1;
          const requestNumber = detailCalls;
          if (requestNumber === 1) await firstGate;
          if (requestNumber === 2) await secondGate;
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_details_dirty_${requestNumber}`,
            data: {
              thread_id: THREAD_ID,
              ...HISTORY_SOURCE_BINDING,
              projection_epoch: 1,
              items: [{
                ...turnDetail(1),
                revision: requestNumber,
                final_response: `revision ${requestNumber}`,
              }],
            },
          });
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      history = useSessionTurnHistory({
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
    expect(detailCalls).toBe(1);
    const firstInvalidation = history!.loadTurnDetails(["job_latest"], null, true);
    await act(async () => {
      releaseFirst();
      await wait(30);
    });
    expect(detailCalls).toBe(2);
    const secondInvalidation = history!.loadTurnDetails(["job_latest"], null, true);
    await act(async () => {
      releaseSecond();
      await Promise.all([firstInvalidation, secondInvalidation]);
    });

    expect(detailCalls).toBe(3);
    const finalTurn = currentState.turnTimelinesByThreadScope
      .get(SCOPE_KEY)?.turnsById.job_latest;
    expect(finalTurn?.revision).toBe(3);
    expect(finalTurn && "final_response" in finalTurn
      ? finalTurn.final_response
      : null).toBe("revision 3");
    act(() => renderer!.unmount());
  });

  test("详情响应来自未来 epoch 时不合并并递增 reloadNonce", async () => {
    const apiPort = 9109;
    installWindow(apiPort);
    let currentState = appState();
    let history: ReturnType<typeof useSessionTurnHistory> | null = null;
    let detailCalls = 0;
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input, init] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_credential_future",
            data: { token: "turn-history-future-token" },
          });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_bootstrap_current",
            data: { ...bootstrap("ready", 1), latest_turn: null },
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          const request = JSON.parse(String(init?.body ?? "{}")) as {
            direction?: string;
          };
          if (request.direction === "tail") {
            return emptyHistoryPageResponse("req_initial_history_future");
          }
          detailCalls += 1;
          await wait(10);
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_details_future",
            data: { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING, items: [turnDetail(2)], projection_epoch: 2 },
          });
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      history = useSessionTurnHistory({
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
    await act(async () => {
      await Promise.all([
        history!.loadTurnDetails(["job_latest"]),
        history!.loadTurnDetails(["job_latest"]),
      ]);
    });

    const timeline = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY);
    expect(timeline?.projectionEpoch).toBe(1);
    expect(timeline?.turnsById.job_latest).toBeUndefined();
    expect(currentState.sessionHistoryReloadNonce).toBe(1);
    expect(currentState.status).toBe("Turn 投影已更新，正在重新加载");
    expect(detailCalls).toBe(1);
    act(() => renderer!.unmount());
  });

  test("bootstrap 返回旧历史位置时不会移除实时回合或重复请求", async () => {
    const apiPort = 9117;
    installWindow(apiPort);
    let currentState = appState();
    let history: ReturnType<typeof useSessionTurnHistory> | null = null;
    let historyCalls = 0;
    let bootstrapCalls = 0;
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const path = new URL(
          String(args[0]),
          `http://127.0.0.1:${apiPort}`,
        ).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({ data: { token: "turn-history-stale-token" } });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          bootstrapCalls += 1;
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_bootstrap_stale_${bootstrapCalls}`,
            data: bootstrap("ready", 1),
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          historyCalls += 1;
          return Response.json(
            {
              detail: {
                code: "stale_turn_reference",
                session_id: SESSION_ID,
                turn_ids: ["job_latest"],
                message: "Turn 已不属于当前上下文视图",
              },
            },
            { status: 409 },
          );
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      history = useSessionTurnHistory({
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
      await wait(250);
    });

    const timeline = currentState.turnTimelinesByThreadScope.get(SCOPE_KEY);
    expect(historyCalls).toBe(1);
    expect(bootstrapCalls).toBe(1);
    expect(timeline?.orderedTurnIds).toContain("job_latest");
    expect(timeline?.invalidatedTurnIds).not.toContain("job_latest");
    act(() => renderer!.unmount());
  });

  test("详情返回 stale_turn_reference 后登记失效且不重复请求", async () => {
    const apiPort = 9118;
    installWindow(apiPort);
    let currentState = appState();
    let history: ReturnType<typeof useSessionTurnHistory> | null = null;
    let historyCalls = 0;
    let bootstrapCalls = 0;
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const [input, init] = args;
        const path = new URL(String(input), `http://127.0.0.1:${apiPort}`).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({ data: { token: "turn-history-stale-detail-token" } });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          bootstrapCalls += 1;
          return Response.json({
            code: 0,
            message: "ok",
            request_id: `req_bootstrap_stale_detail_${bootstrapCalls}`,
            data: { ...bootstrap("ready", 1), latest_turn: null },
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          const request = JSON.parse(String(init?.body ?? "{}")) as {
            direction?: string;
          };
          if (request.direction === "tail") {
            return emptyHistoryPageResponse("req_initial_history_stale_detail");
          }
          historyCalls += 1;
          return Response.json(
            {
              detail: {
                code: "stale_turn_reference",
                session_id: SESSION_ID,
                turn_ids: ["job_latest"],
                message: "Turn 已不属于当前上下文视图",
              },
            },
            { status: 409 },
          );
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      history = useSessionTurnHistory({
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
    expect(bootstrapCalls).toBe(1);

    await act(async () => {
      await history!.loadTurnDetails(["job_latest"]);
      await wait(40);
    });
    expect(historyCalls).toBe(1);

    await act(async () => {
      await history!.loadTurnDetails(["job_latest"]);
    });
    expect(historyCalls).toBe(1);
    expect(bootstrapCalls).toBe(2);
    act(() => renderer!.unmount());
  });

  test("Job 终态早于 rollout 提交时会短暂重试 Turn 详情", async () => {
    const apiPort = 9110;
    installWindow(apiPort);
    let currentState = appState();
    let history: ReturnType<typeof useSessionTurnHistory> | null = null;
    let detailCalls = 0;
    globalThis.fetch = Object.assign(
      async (...args: Parameters<typeof fetch>) => {
        const path = new URL(
          String(args[0]),
          `http://127.0.0.1:${apiPort}`,
        ).pathname;
        if (path === "/api/gateway/auth/local-credential") {
          return Response.json({ data: { token: "turn-history-retry-token" } });
        }
        if (path.endsWith("/pending-requests")) return emptyPendingResponse();
        if (path === `/api/v1/sessions/${SESSION_ID}/bootstrap`) {
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_bootstrap_retry",
            data: bootstrap("ready", 1),
          });
        }
        if (path === `/api/v1/sessions/${SESSION_ID}/history`) {
          detailCalls += 1;
          if (JSON.parse(String(args[1]?.body)).direction === "tail") {
            detailCalls--;
            return emptyHistoryPageResponse("initial", 1);
          }
          if (detailCalls < 3) {
            return Response.json(
              { detail: "rollout Turn 不存在: ['job_latest']" },
              { status: 404 },
            );
          }
          return Response.json({
            code: 0,
            message: "ok",
            request_id: "req_details_retry",
            data: { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING, projection_epoch: 1, items: [turnDetail(1)] },
          });
        }
        throw new Error(`测试收到未预期请求: ${path}`);
      },
      { preconnect: originalFetch.preconnect },
    );

    function Harness(): React.ReactNode {
      history = useSessionTurnHistory({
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
      await history!.loadTurnDetails(["job_latest"], "terminal-turn:job_latest", true);
    });

    expect(detailCalls).toBe(3);
    expect(currentState.sessionHistoryReloadNonce).toBe(0);
    expect(currentState.turnTimelinesByThreadScope.get(SCOPE_KEY)?.error).toBeNull();
    act(() => renderer!.unmount());
  });
});
