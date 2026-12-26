import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, describe, expect, jest, test } from "bun:test";
import { REALTIME_IDLE_TIMEOUT_MS } from "../../../../../shared/realtime.js";
import { RealtimeConnectionExhaustedError } from "../stream/realtime";
import {
  listSessionActivity,
  streamSessionActivity,
  SessionActivityCursorGoneError,
} from "./sessionActivity";
import {
  installSessionApiFetchMock,
  unwrapSessionApiFetch,
} from "./sessionApiFetchMock";

function streamResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  }), {
    status: 200,
    headers: { "content-type": "application/x-ndjson" },
  });
}

afterEach(() => {
  jest.useRealTimers();
  unwrapSessionApiFetch();
});

const workspaceTarget = {
  workspace_id: "00000000-0000-4000-8000-000000000001",
  gateway_id: "gateway-test",
} as const;

async function flushMicrotasks(rounds = 150): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}

describe("Workspace 会话活动 API", () => {
  test("列表请求携带工作区并返回持久游标", async () => {
    let request: RequestInit | undefined;
    installSessionApiFetchMock(({ init }) => {
      request = init;
      return Response.json({
        data: {
          items: [{
            event_seq: 7,
            event_id: "evt-7",
            session_id: "session-7",
            status: "completed",
            summary: "任务完成",
            occurred_at: "2026-08-16T00:00:00Z",
          }],
          next_cursor: null,
          has_more: false,
        },
        request_id: "req-activity",
      });
    }, { credentialToken: "activity-token" });

    const page = await listSessionActivity(48_201, workspaceTarget, { after: 6 });
    expect(page.items[0]?.event_seq).toBe(7);
    expect(new Headers(request?.headers).get("X-Backyard-Workspace-Id"))
      .toBe("00000000-0000-4000-8000-000000000001");
    expect(new Headers(request?.headers).get("X-Backyard-Target-Gateway-Id"))
      .toBe("gateway-test");
  });

  test("活动事件解析 id 并转发游标，取消后释放观察", async () => {
    let request: RequestInit | undefined;
    installSessionApiFetchMock(({ init }) => {
      request = init;
      return streamResponse([
        JSON.stringify({ type: "event", event: "session_activity", id: String("8"), data: {"event_seq":8,"event_id":"evt-8","session_id":"session-8","status":"failed","summary":"任务失败","occurred_at":"2026-08-16T00:00:00Z"} }) + "\n",
      ]);
    }, { credentialToken: "activity-token" });
    const received: number[] = [];
    const controller = new AbortController();

    await streamSessionActivity(48_202, workspaceTarget, {
      after: 7,
      signal: controller.signal,
      onEvent: (event, cursor) => {
        expect(event.session_id).toBe("session-8");
        received.push(cursor);
        controller.abort();
      },
    });
    expect(received).toEqual([8]);
    expect(request?.method).toBe("GET");
  });

  test("游标失效直接暴露给调用方", async () => {
    installSessionApiFetchMock(() => new Response("{}", { status: 410, statusText: "Gone" }), {
      credentialToken: "activity-token",
    });

    await expect(
      streamSessionActivity(48_203, workspaceTarget, { after: 3 }),
    ).rejects.toBeInstanceOf(SessionActivityCursorGoneError);
  });
});

describe("Workspace 会话活动流空闲超时", () => {
  test("入口整体静默走共享重连，保留活动游标，不消耗单项预算", async () => {
    jest.useFakeTimers();
    const controller = new AbortController();
    const paths: string[] = [];
    const failures: unknown[] = [];
    installSessionApiFetchMock(({ url }) => {
      paths.push(new URL(url).search);
      return new Response(new ReadableStream());
    });
    const pending = streamSessionActivity(48_205, workspaceTarget, {
      after: 8, signal: controller.signal, onDisconnected: error => failures.push(error),
    });
    try {
      await flushMicrotasks();
      jest.advanceTimersByTime(REALTIME_IDLE_TIMEOUT_MS - 1);
      await flushMicrotasks();
      expect(failures).toHaveLength(0);
      jest.advanceTimersByTime(1);
      await flushMicrotasks();
      expect(failures).toMatchObject([{ parentDisconnected: true, message: expect.stringContaining("未收到任何帧") }]);
      jest.advanceTimersByTime(1_000);
      await flushMicrotasks();
      expect(paths).toEqual(["?after=8", "?after=8"]);
    } finally { controller.abort(); await pending; }
  });

  test("同一连接有其它心跳时，静默的活动订阅独立耗尽六次重试", async () => {
    jest.useFakeTimers();
    const port = 48_204;
    let streamCancelled = 0;
    let healthy!: ReadableStreamDefaultController<Uint8Array>;
    installSessionApiFetchMock(({ url }) => {
      const sibling = new URL(url).search === "?after=1";
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { if (sibling) healthy = controller; },
        cancel() { if (!sibling) streamCancelled++; },
      }));
    });
    const controller = new AbortController();
    const peer = streamSessionActivity(port, workspaceTarget, { after: 1, signal: controller.signal });
    const result = streamSessionActivity(port, workspaceTarget, { after: 0, signal: controller.signal })
      .catch((error: unknown) => error);
    const advance = async (ms: number) => {
      while (ms > 0) {
        const step = Math.min(ms, 15_000);
        jest.advanceTimersByTime(step);
        healthy.enqueue(new TextEncoder().encode('{"type":"heartbeat"}\n'));
        await flushMicrotasks();
        ms -= step;
      }
    };
    try {
      await flushMicrotasks();
      await advance(REALTIME_IDLE_TIMEOUT_MS - 1);
      expect(streamCancelled).toBe(0);
      await advance(1);
      expect(streamCancelled).toBe(1);
      for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000]) {
        await advance(delay);
        await advance(REALTIME_IDLE_TIMEOUT_MS);
      }
      expect(streamCancelled).toBe(7);
      const failure = await result;
      expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
      expect(failure).toMatchObject({
        cause: { path: "/api/v1/session-catalog/events/stream?after=0", message: expect.stringContaining("未收到任何数据") },
      });
    } finally { controller.abort(); await peer; await result; }
  });
});
