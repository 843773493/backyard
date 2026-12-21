import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, describe, expect, jest, test } from "bun:test";

import {
  listSessionTraceHistory,
  SessionStreamIdleTimeoutError,
  streamSessionEvents,
  TraceCursorGoneError,
} from "./sessionTraceStream";
import { RealtimeConnectionExhaustedError } from "./realtime";
import type { SessionStreamEvent } from "../../types/backend";
import { gatewayWorkspaceKey } from "../workspaceIdentity";
import { installSessionApiFetchMock, unwrapSessionApiFetch } from "../session/sessionApiFetchMock";

const OWNER = { gatewayId: "gateway-trace", workspaceId: "00000000-0000-4000-8000-000000000066" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const businessRequests: string[] = [];

function installTraceBackend(...[handler, options]: Parameters<typeof installSessionApiFetchMock>): void {
  installSessionApiFetchMock((request) => {
    expect(/^\/api\/v1\/sessions\/[^/]+\/traces\/stream$/.test(request.path)
      || /^\/api\/v1\/sessions\/[^/]+\/traces$/.test(request.path)).toBe(true);
    const headers = new Headers(request.init?.headers);
    expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
    expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
    businessRequests.push(request.path);
    return handler(request);
  }, options);
}

function streamResponse(
  chunks: string[],
  headers: Record<string, string> = {},
): Response {
  const encoder = new TextEncoder();
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of chunks) {
          controller.enqueue(encoder.encode(chunk));
        }
        controller.close();
      },
    }),
    {
      status: 200,
      headers: { "content-type": "application/x-ndjson", ...headers },
    },
  );
}

function installStreamBackend(
  port: number,
  responseFactory: () => Response,
): Headers[] {
  const streamRequestHeaders: Headers[] = [];
  installTraceBackend(({ path, init }) => {
      expect(path).toMatch(/^\/api\/v1\/sessions\/[^/]+\/traces\/stream$/);
      streamRequestHeaders.push(new Headers(init?.headers));
      return responseFactory();
    }, { credentialToken: `test-local-token-${port}` });
  return streamRequestHeaders;
}

function traceEvent(eventId: string): SessionStreamEvent {
  return {
    event_id: eventId,
    part_id: null,
    session_id: "ses_stream_test",
    thread_id: "thr_00000000700070008000000000000001",
    job_id: "job_stream_test",
    step_id: null,
    timestamp: "2026-07-24T00:00:00Z",
    type: "job_started",
    phase: "job",
    title: "任务已开始",
    content: "任务已开始执行",
    raw: { agent_id: "default", payload: {} },
  };
}

function traceBlock(
  event: SessionStreamEvent,
  cursor: string = `tc1.${event.event_id}`,
): string {
  return JSON.stringify({ type: "event", event: "trace", id: String(cursor), data: event }) + "\n";
}

afterEach(() => {
  jest.useRealTimers();
  unwrapSessionApiFetch();
  const count = businessRequests.length;
  businessRequests.length = 0;
  expect(count).toBeGreaterThan(0);
});

describe("会话 SSE 客户端", () => {
  test("心跳只刷新连接活跃时间而不产生业务事件", async () => {
    const port = 49_001;
    installStreamBackend(port, () => streamResponse(['{"type":"heartbeat"}\n']));
    let activityCount = 0;
    const controller = new AbortController();
    const received: SessionStreamEvent[] = [];

    await streamSessionEvents(port, "ses_heartbeat_test", {
      workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50, signal: controller.signal,
      onActivity: () => {
        activityCount += 1;
        controller.abort();
      },
      onEvent: (event) => {
        received.push(event);
      },
    });

    expect(activityCount).toBe(1);
    expect(received).toEqual([]);
  });

  test("无字节的半死连接触发空闲超时并取消旧响应流", async () => {
    const port = 49_002;
    let streamCancelled = 0;
    installStreamBackend(
      port,
      () =>
        new Response(
          new ReadableStream<Uint8Array>({
            cancel() {
              streamCancelled += 1;
            },
          }),
          {
            status: 200,
            headers: { "content-type": "application/x-ndjson" },
          },
        ),
    );

    jest.useFakeTimers();
    const pending = streamSessionEvents(port, "ses_idle_test", {
      workspaceId: WORKSPACE_KEY,
      idleTimeoutMs: 10,
    }).catch((error: unknown) => error);
    for (let round = 0; round < 150; round += 1) await Promise.resolve();
    for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000]) {
      jest.advanceTimersByTime(10);
      for (let round = 0; round < 150; round += 1) await Promise.resolve();
      jest.advanceTimersByTime(delay);
      for (let round = 0; round < 150; round += 1) await Promise.resolve();
    }
    jest.advanceTimersByTime(10);
    for (let round = 0; round < 150; round += 1) await Promise.resolve();
    const failure = await pending;
    expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
    expect(failure).toMatchObject({
      cause: {
        path: "/api/v1/sessions/ses_idle_test/traces/stream?",
        cause: expect.any(SessionStreamIdleTimeoutError),
      },
    });
    expect(streamCancelled).toBe(7);
  });

  test("重连请求携带独立after_event_id且只交付服务端返回的新事件", async () => {
    const port = 49_003;
    const newEvent = traceEvent("evt_new");
    const requestHeaders = installStreamBackend(
      port,
      () => streamResponse([traceBlock(newEvent)]),
    );
    const received: SessionStreamEvent[] = [];
    const receivedCursors: string[] = [];
    const controller = new AbortController();

    await streamSessionEvents(port, "ses_stream_test", {
      afterCursor: "evt_previous", signal: controller.signal,
      workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50,
      onEvent: (event, cursor) => {
        received.push(event);
        receivedCursors.push(cursor);
        controller.abort();
      },
    });

    expect(requestHeaders).toHaveLength(1);
    expect(requestHeaders[0].get("Last-Event-ID")).toBeNull();
    expect(received.map((event) => event.event_id)).toEqual(["evt_new"]);
    expect(receivedCursors).toEqual(["tc1.evt_new"]);
  });

  test("拒绝同一连接内重复的 trace cursor", async () => {
    const port = 49_007;
    const event = traceEvent("evt_duplicate");
    installStreamBackend(
      port,
      () => streamResponse([
        traceBlock(event, "tc1.duplicate"),
        traceBlock(event, "tc1.duplicate"),
      ]),
    );

    await expect(
      streamSessionEvents(port, "ses_stream_test", { workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50 }),
    ).rejects.toThrow("Trace 事件 重复 cursor: tc1.duplicate");
  });

  test("真实 WS 订阅请求拒绝其它会话的 trace，且不交付事件", async () => {
    const port = 49_008;
    installStreamBackend(port, () => streamResponse([traceBlock({
      ...traceEvent("evt_foreign"), session_id: "ses_foreign",
    })]));
    const received: SessionStreamEvent[] = [];
    await expect(streamSessionEvents(port, "ses_stream_test", {
      workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50, onEvent: (event) => { received.push(event); },
    })).rejects.toThrow("Trace owner 不匹配: 请求 ses_stream_test/*，收到 ses_foreign/");
    expect(received).toEqual([]);
  });

  test("指定 Thread 的观察者拒绝同 Session 的其它 Thread，且不交付事件", async () => {
    const port = 49_009;
    installStreamBackend(port, () => streamResponse([traceBlock(traceEvent("evt_sibling"))]));
    const received: SessionStreamEvent[] = [];
    await expect(streamSessionEvents(port, "ses_stream_test", {
      threadId: "thr_00000000700070008000000000000002",
      workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50, onEvent: (event) => { received.push(event); },
    })).rejects.toThrow("Trace owner 不匹配");
    expect(received).toEqual([]);
  });

  test("事件订阅也拒绝缺少 Thread 身份的事件", async () => {
    const port = 49_010;
    const event: Record<string, unknown> = { ...traceEvent("evt_missing_thread") };
    delete event.thread_id;
    installStreamBackend(port, () => streamResponse([JSON.stringify({ type: "event", event: "trace", id: String("scope"), data: event }) + "\n"]));
    await expect(streamSessionEvents(port, "ses_stream_test", {
      workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50,
    })).rejects.toThrow("thread_id");
  });

  test("连接建立时暴露 Gateway 工作区路由代次", async () => {
    const port = 49_004;
    installStreamBackend(
      port,
      () => streamResponse(
        ['{"type":"heartbeat"}\n'],
        { "X-Backyard-Route-Revision": "gw_stream:7" },
      ),
    );
    let routeRevision = "";
    const controller = new AbortController();

    await streamSessionEvents(port, "ses_stream_test", {
      workspaceId: WORKSPACE_KEY, idleTimeoutMs: 50, signal: controller.signal,
      onConnected: (value) => {
        routeRevision = value ?? "";
        controller.abort();
      },
    });

    expect(routeRevision).toBe("gw_stream:7");
  });

  test("事件历史按 opaque cursor 向旧页分页", async () => {
    const port = 49_005;
    const requestedUrls: string[] = [];
    installTraceBackend(({ url, path }) => {
      const parsed = new URL(url);
      expect(path).toBe("/api/v1/sessions/ses_stream_test/traces");
      requestedUrls.push(`${path}${parsed.search}`);
      return Response.json({
        request_id: "req_trace_page",
        data: { items: [], next_cursor: "older-2", has_more: true },
      });
    });

    const page = await listSessionTraceHistory(
      port,
      "ses_stream_test",
      WORKSPACE_KEY,
      { cursor: "opaque cursor", limit: 100, threadId: "thr_00000000700070008000000000000001" },
    );

    expect(requestedUrls).toEqual([
      "/api/v1/sessions/ses_stream_test/traces?limit=100&cursor=opaque+cursor&thread_id=thr_00000000700070008000000000000001",
    ]);
    expect(page.next_cursor).toBe("older-2");
    expect(page.has_more).toBe(true);
  });

  test("历史 Trace 游标失效时抛出可恢复的专用错误", async () => {
    const port = 49_006;
    const requestedPaths: string[] = [];
    installTraceBackend(({ path }) => {
      requestedPaths.push(path);
      return Response.json(
        { detail: { code: "trace_cursor_gone" } },
        { status: 410, statusText: "Gone" },
      );
    });

    await expect(
      listSessionTraceHistory(
        port,
        "ses_stream_test",
        WORKSPACE_KEY,
        { cursor: "evt_expired" },
      ),
    ).rejects.toBeInstanceOf(TraceCursorGoneError);
    expect(requestedPaths).toEqual(["/api/v1/sessions/ses_stream_test/traces"]);
  });

  test("精确 Thread 历史拒绝错归属响应，聚合历史仍接受实际 Thread", async () => {
    const port = 49_013;
    const event = { ...traceEvent("evt_history_owner"), content: "" };
    installTraceBackend(() => Response.json({ request_id: "req_owner", data: {
      items: [event], next_cursor: null, has_more: false,
    } }));
    const page = await listSessionTraceHistory(port, event.session_id, WORKSPACE_KEY);
    expect(page.items).toEqual([event]);
    await expect(listSessionTraceHistory(port, event.session_id, WORKSPACE_KEY, {
      threadId: "thr_sibling",
    })).rejects.toThrow("Trace owner 不匹配");
    await expect(listSessionTraceHistory(port, "ses_other", WORKSPACE_KEY))
      .rejects.toThrow("Trace owner 不匹配");
  });
});
