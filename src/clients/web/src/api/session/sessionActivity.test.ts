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

async function flushMicrotasks(rounds = 50): Promise<void> {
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
  test("达到统一空闲阈值才响亮失败，不再无限静默挂起", async () => {
    // 活动流与其它常驻事件流共用空闲阈值。
    expect(REALTIME_IDLE_TIMEOUT_MS).toBeGreaterThan(15_000);

    const port = 48_204;
    let streamCancelled = 0;
    installSessionApiFetchMock(({ init }) => new Response(new ReadableStream<Uint8Array>({
        start() {},
        cancel() {
          streamCancelled += 1;
        },
      }), {
        status: 200,
        headers: { "content-type": "application/x-ndjson" },
      }), { credentialToken: "activity-token" });

    jest.useFakeTimers();
    const settled: { outcome: string | null; failure: Error | null } = {
      outcome: null,
      failure: null,
    };
    // 不 await：超时丢失时 promise 永不 settle，轮询终态把「挂起」本身变成失败。
    streamSessionActivity(port, workspaceTarget, { after: 0 }).then(
      () => {
        settled.outcome = "resolved";
      },
      (error: unknown) => {
        settled.outcome = "rejected";
        settled.failure = error instanceof Error ? error : new Error(String(error));
      },
    );
    await flushMicrotasks();

    // 阈值前必须仍然在等：健康的慢流不会被提前判死。
    jest.advanceTimersByTime(REALTIME_IDLE_TIMEOUT_MS - 1);
    await flushMicrotasks();
    expect(settled.outcome).toBeNull();

    jest.advanceTimersByTime(1);
    await flushMicrotasks();
    expect(settled.outcome).toBeNull();
    for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000]) {
      jest.advanceTimersByTime(REALTIME_IDLE_TIMEOUT_MS + delay);
      await flushMicrotasks();
    }
    jest.advanceTimersByTime(REALTIME_IDLE_TIMEOUT_MS);
    await flushMicrotasks();
    expect(settled.outcome).toBe("rejected");
    expect(settled.failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
    expect(settled.failure).toMatchObject({
      cause: {
        cause: expect.objectContaining({
          message: expect.stringContaining("未收到任何帧"),
        }),
      },
    });
    expect(streamCancelled).toBe(7);
  });
});
