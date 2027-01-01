import { RealtimeTestSocket, useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, describe, expect, jest, test } from "bun:test";

import { REALTIME_IDLE_TIMEOUT_MS } from "../../../../../shared/realtime.js";
import { streamThreadTranscript } from "./sessionMessageStream";
import { RealtimeConnectionExhaustedError } from "./realtime";

const subscriptions: AbortController[] = [];
function subscribe(port: number, sessionId: string, threadId: string,
  options: Partial<Parameters<typeof streamThreadTranscript>[2]> = {}) {
  const controller = new AbortController();
  subscriptions.push(controller);
  return streamThreadTranscript(port, { sessionId, threadId, workspaceRequestKey: null }, {
    signal: controller.signal, cursor: () => null, onHistoryVersion: () => {}, onEvent: () => {},
    onDisconnected: () => {}, onSettled: () => {}, ...options,
  });
}

const originalFetch = globalThis.fetch;

afterEach(() => {
  for (const controller of subscriptions.splice(0)) controller.abort();
  jest.useRealTimers();
  globalThis.fetch = originalFetch;
});

/** 只认领本地凭据与消息流两条隧道，其余请求响亮失败。 */
function installStreamBackend(
  port: number,
  responseFactory: () => Response,
): void {
  let requestCount = 0;
  globalThis.fetch = Object.assign(
    async (...args: Parameters<typeof fetch>) => {
      requestCount += 1;
      if (requestCount === 1) {
        return Response.json({ data: { token: `test-token-${port}` }, request_id: "req_test" });
      }
      return responseFactory();
    },
    { preconnect: originalFetch.preconnect },
  );
}

async function flushMicrotasks(rounds = 50): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}

function ndjsonHeaders(): ResponseInit {
  return { status: 200, headers: { "content-type": "application/x-ndjson", "X-Message-Stream-ID": "stream_message_test" } };
}

function streamResponse(chunks: string[]): Response {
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
    ndjsonHeaders(),
  );
}

function messageEvent(eventSeq: number) {
  return { thread_id: "thr_00000000400070008000000000000002",
    event_id: `evt_message_${eventSeq}`,
    session_id: "ses_message_test",
    turn_id: "turn_message_test",
    turn_stream_id: "stream_message_test",
    event_seq: eventSeq,
    type: "stream.opened",
    payload: { status: "open" },
  };
}

function messageBlock(frameId: string, eventSeq: number): string {
  return JSON.stringify({ type: "event", event: "stream.opened", id: String(frameId), data: messageEvent(eventSeq) }) + "\n";
}

describe("Thread 正文订阅", () => {
  test("按 Thread 订阅并拒绝 sibling 的正文", async () => {
    const port = 49_881;
    const threadId = "thr_00000000400070008000000000000003";
    const requests: string[] = [];
    globalThis.fetch = Object.assign(async (input: RequestInfo | URL): Promise<Response> => {
      const url = String(input);
      if (url.includes("/auth/local-credential")) {
        return Response.json({ data: { token: "thread-first-frame" }, request_id: "req_thread" });
      }
      requests.push(url);
      return streamResponse([messageBlock("1", 1)]);
    }, { preconnect: originalFetch.preconnect });
    const events: unknown[] = [];
    await expect(subscribe(port, "ses_message_test", threadId, {
      onEvent: (event) => events.push(event),
    })).rejects.toThrow("Thread 正文事件归属或序号与信封不一致");
    expect(requests).toHaveLength(1);
    expect(new URL(requests[0]!, "http://localhost").pathname).toContain(`/threads/${threadId}/transcript/events`);
    expect(events).toEqual([]);
  });

  test("阈值必须严格大于服务端 15s 心跳间隔", () => {
    // 小于心跳间隔会把健康空闲流误判断线；该断言把口径钉死在代码里。
    expect(REALTIME_IDLE_TIMEOUT_MS).toBeGreaterThan(15_000);
  });

  test("同连接的其它 Thread 保持心跳时，静默正文到默认阈值后仅耗用本项预算", async () => {
    const port = 49_870;
    jest.useFakeTimers();
    let healthy: ReadableStreamDefaultController<Uint8Array> | undefined;
    let streamCancelled = 0;
    installStreamBackend(port, () => new Response(new ReadableStream<Uint8Array>({
      start(controller) { healthy ??= controller; },
      cancel() { streamCancelled += 1; },
    }), ndjsonHeaders()));
    const threadId = "thr_00000000400070008000000000000002";
    const controller = new AbortController();
    const sibling = subscribe(port, "ses_healthy", threadId, { signal: controller.signal });
    await flushMicrotasks();
    const silent = subscribe(port, "ses_idle", threadId).catch((error: unknown) => error);
    await flushMicrotasks();
    async function advance(milliseconds: number) {
      while (milliseconds > 0) {
        const step = Math.min(15_000, milliseconds);
        healthy!.enqueue(new TextEncoder().encode('{"type":"heartbeat"}\n'));
        await flushMicrotasks();
        jest.advanceTimersByTime(step);
        await flushMicrotasks();
        milliseconds -= step;
      }
    }
    try {
      await advance(REALTIME_IDLE_TIMEOUT_MS - 1);
      expect(streamCancelled).toBe(0);
      await advance(1);
      expect(streamCancelled).toBe(1);
      for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000]) {
        await advance(delay);
        await advance(REALTIME_IDLE_TIMEOUT_MS);
      }
      expect(streamCancelled).toBe(7);
      const failure = await silent;
      expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
      expect(failure).toMatchObject({ cause: { message: expect.stringContaining("未收到任何数据") } });
    } finally {
      controller.abort();
      await sibling;
    }
  });

  test("心跳帧会重置空闲计时，而不是从建连起固定判死", async () => {
    const port = 49_871;
    const encoder = new TextEncoder();
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    installStreamBackend(port, () => new Response(
      new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller;
        },
      }),
      ndjsonHeaders(),
    ));
    jest.useFakeTimers();
    const pending = subscribe(port, "ses_hb", "thr_00000000400070008000000000000002", {
    });
    pending.catch(() => undefined);
    await flushMicrotasks();

    // 建连后 30s 内发一个心跳，再等 30s：若计时没有重置，建连满 45s 就会失败。
    jest.advanceTimersByTime(30_000);
    await flushMicrotasks();
    streamController!.enqueue(encoder.encode('{"type":"heartbeat"}\n'));
    await flushMicrotasks();
    jest.advanceTimersByTime(30_000);
    await flushMicrotasks();

    let failed = false;
    pending.catch(() => {
      failed = true;
    });
    await flushMicrotasks();
    expect(failed).toBe(false);
  });

  test("服务端按 15s 心跳保持的健康空闲流不会被误判断开", async () => {
    const port = 49_872;
    const encoder = new TextEncoder();
    let heartbeatTimer: ReturnType<typeof setInterval> | null = null;
    installStreamBackend(port, () => new Response(
      new ReadableStream<Uint8Array>({
        start(controller) {
          heartbeatTimer = setInterval(
            () => controller.enqueue(encoder.encode('{"type":"heartbeat"}\n')),
            15_000,
          );
        },
      }),
      ndjsonHeaders(),
    ));
    jest.useFakeTimers();
    const received: unknown[] = [];
    const pending = subscribe(port, "ses_live", "thr_00000000400070008000000000000002", {
      onEvent: (event) => {
        received.push(event);
      },
    });
    pending.catch(() => undefined);
    await flushMicrotasks();

    // 心跳帧不是业务事件：应当只刷新活跃时间，不产生任何事件分发。
    for (let round = 0; round < 8; round += 1) {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    }
    let failed = false;
    pending.catch(() => {
      failed = true;
    });
    await flushMicrotasks();
    expect(failed).toBe(false);
    expect(received).toEqual([]);
    if (heartbeatTimer !== null) clearInterval(heartbeatTimer);
  });
});

describe("Thread 正文信封序号校验", () => {
  test("接受服务端生成的非负安全整数 id", async () => {
    const port = 49_876;
    const received: number[] = [];
    installStreamBackend(port, () => streamResponse([messageBlock("1", 1)]));

    const controller = new AbortController();
    await subscribe(port, "ses_message_test", "thr_00000000400070008000000000000002", {
      signal: controller.signal,
      onEvent: (event) => {
        received.push(event.event_seq);
        controller.abort();
      },
    });

    expect(received).toEqual([1]);
  });

  test("拒绝非非负安全整数的 id", async () => {
    const port = 49_873;
    installStreamBackend(port, () => streamResponse([messageBlock("not-a-seq", 1)]));

    await expect(
      subscribe(port, "ses_message_test", "thr_00000000400070008000000000000002", { }),
    ).rejects.toThrow("序号与信封不一致");
  });

  test("拒绝负数 id", async () => {
    const port = 49_877;
    installStreamBackend(port, () => streamResponse([messageBlock("-1", 1)]));

    await expect(
      subscribe(port, "ses_message_test", "thr_00000000400070008000000000000002", { }),
    ).rejects.toThrow("序号与信封不一致");
  });

  test("拒绝与 event_seq 不一致的 id", async () => {
    const port = 49_874;
    installStreamBackend(port, () => streamResponse([messageBlock("2", 1)]));

    await expect(
      subscribe(port, "ses_message_test", "thr_00000000400070008000000000000002", { }),
    ).rejects.toThrow("序号与信封不一致");
  });
});

const referenceModes = ["current", "late-success", "late-failure", "disconnect", "404", "410", "409", "denied", "lower", "gone"];
test.each(referenceModes)("引用正文只按本轮实际水位交付 %s", async mode => {
  const port = 49_890 + referenceModes.indexOf(mode);
  if (mode === "disconnect" || mode === "gone") jest.useFakeTimers();
  let streams = 0;
  const { session_id, thread_id, turn_id, turn_stream_id } = messageEvent(1);
  const started = Promise.withResolvers<void>();
  const body = Promise.withResolvers<Response>();
  const controller = new AbortController();
  const received: number[] = [];
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/auth/local-credential")) {
      return Response.json({ data: { token: "snapshot" }, request_id: "req_snapshot" });
    }
    if (url.includes("/message-stream/snapshot")) {
      expect(new URL(url).searchParams.get("stream_epoch")).toBe("epoch");
      started.resolve();
      return body.promise;
    }
    if (++streams === 2) return streamResponse([messageBlock("6", 6)]);
    return new Response(new ReadableStream<Uint8Array>({
      start(stream) {
        stream.enqueue(new TextEncoder().encode(JSON.stringify({
          type: "event", event: "transcript.history_version", id: null,
          data: { projection_epoch: 1, history_view_revision: 1, active_turn_stream_id: turn_stream_id, stream_epoch: "epoch" },
        }) + "\n" + JSON.stringify({
          type: "event", event: "transcript.snapshot_reference", id: "3",
          data: { turn_id, turn_stream_id, event_seq: 3, stream_epoch: "epoch" },
        }) + "\n"));
      },
    }), ndjsonHeaders());
  }, { preconnect: originalFetch.preconnect });
  const reading = subscribe(port, session_id, thread_id, {
    signal: controller.signal, onEvent(event) { received.push(event.event_seq); controller.abort(); },
  });
  await started.promise;
  if (mode === "disconnect") RealtimeTestSocket.sockets[0]!.close();
  else if (mode === "late-failure" || mode === "late-success") controller.abort();
  if (["404", "409", "410", "denied", "gone"].includes(mode)) {
    const status = mode === "denied" ? 403 : mode === "gone" ? 410 : Number(mode);
    body.resolve(Response.json({ detail: mode === "gone" ? {code:"message_stream_epoch_gone",turn_stream_id} : "读取失败" }, {status}));
    if (mode !== "gone") {
      await expect(reading).rejects.toMatchObject({status});
      expect(streams).toBe(1);
      expect(received).toEqual([]);
      return;
    }
  } else
  if (mode === "late-failure") body.reject(new Error("已取消的请求"));
  else body.resolve(Response.json({
    code: 0, request_id: "req_read", data: {
      session_id, thread_id, turn_id, turn_stream_id, stream_epoch: "epoch", snapshot_seq: mode === "lower" ? 2 : 5, stream_status: "open",
      agent_loop_status: "running", current_attempt: 1, blocks: [], tool_executions: [],
      tool_calls: [], model_calls: [], activities: [], resource_refs: [], resumable: true,
    },
  }));
  if (mode === "lower") {
    await expect(reading).rejects.toThrow("水位不一致");
    expect(received).toEqual([]);
    expect(streams).toBe(1);
    return;
  }
  if (mode === "disconnect" || mode === "gone") {
    await flushMicrotasks(150);
    expect(received).toEqual([]);
    jest.advanceTimersByTime(1000);
    await flushMicrotasks(150);
    expect(streams).toBe(2);
    expect(received).toEqual([6]);
  } else {
    await flushMicrotasks();
    expect(received).toEqual(mode === "current" ? [5] : []);
  }
  await reading;
});
