import React from "react";
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { RealtimeTestSocket, useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import { apiErrorResponse, apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment,
  TEST_GATEWAY_WORKSPACE_KEY } from "../../tests/fixtures/session/gatewayEnvironment";
import { useExecutionControls } from "./useExecutionControls";

useRealtimeSocket();
let renderer: ReactTestRenderer | undefined;
afterEach(() => {
  act(() => renderer?.unmount());
  renderer = undefined;
  restoreGatewayTestEnvironment();
});

const snapshot = { session_id: "ses_control", thread_id: "thr_control", job_id: null,
  execution_id: "exec_lost", pause_id: "pause-original", state: "paused" as const, advancement_paused: true, can_resume: true };

async function until(check: () => boolean): Promise<void> {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (check()) return;
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 1)); });
  }
  throw new Error("执行控制状态未收敛");
}

test("执行状态通过共享实时订阅更新，控制失败从后端重新读取后恢复", async () => {
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  let cancelled = 0;
  let failControl = true;
  let failRead = false;
  let threadConfirmed = true;
  const requests: string[] = [];
  installGatewayFetch(({ path, method }) => {
    requests.push(`${method} ${path}`);
    if (path === "/api/v1/jobs/control/events") return new Response(new ReadableStream<Uint8Array>({
      start(controller) { stream = controller; controller.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "control", id: null, data: snapshot }) + "\n")); },
      cancel() { cancelled++; },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
    expect(path).toBe("/api/v1/jobs/control");
    if (method === "GET" && failRead) return apiErrorResponse(500, "本次读取失败");
    if (method === "POST" && failControl) return apiErrorResponse(503, "后端重启中");
    return apiSuccessResponse(method === "GET" ? snapshot : { ...snapshot, state: "running", can_resume: false });
  });
  let controls!: ReturnType<typeof useExecutionControls>;
  function Probe({ active }: { active: boolean }) {
    controls = useExecutionControls({ apiPort: 49961, workspaceId: TEST_GATEWAY_WORKSPACE_KEY,
      sessionId: snapshot.session_id, threadId: snapshot.thread_id, active,
      requireWrite: () => { if (!threadConfirmed) throw new Error("Thread 观察已断开"); } });
    return null;
  }
  await act(async () => { renderer = create(<Probe active />); });
  await until(() => controls.snapshot?.can_resume === true);
  expect(RealtimeTestSocket.sockets).toHaveLength(1);
  expect(requests).toEqual(["GET /api/v1/jobs/control/events"]);
  threadConfirmed = false;
  // 旧菜单可能仍握有可暂停的执行快照；快照不替代当前 Thread 准入。
  await expect(controls.control("resume")).rejects.toThrow("Thread 观察已断开");
  expect(requests).toEqual(["GET /api/v1/jobs/control/events"]);
  threadConfirmed = true;
  await act(async () => { await controls.control("resume"); });
  expect(controls.snapshot).toEqual(snapshot);
  expect(controls.command?.message).toContain("后端重启中");
  expect(requests.slice(-2)).toEqual(["POST /api/v1/jobs/control", "GET /api/v1/jobs/control"]);
  failRead = true;
  await act(async () => { await Promise.all([controls.refresh(), controls.refresh()]); });
  expect(requests.filter(x => x === "GET /api/v1/jobs/control")).toHaveLength(2);
  expect(controls.query?.message).toContain("本次读取失败");
  expect(controls.command?.message).toContain("后端重启中");
  failRead = false;
  const retry = controls.query!.retry!;
  await act(async () => { retry(); retry(); });
  await until(() => !!controls.snapshot);
  retry();
  expect(controls.query).toBeUndefined();
  expect(controls.command?.message).toContain("后端重启中");
  expect(requests.filter(x => x === "GET /api/v1/jobs/control")).toHaveLength(3);
  expect(requests.filter(x => x.startsWith("POST"))).toHaveLength(1);
  failControl = false;
  await act(async () => { await controls.control("resume"); });
  expect(controls.snapshot?.state).toBe("running");
  expect(controls.command).toBeUndefined();
  await act(async () => { stream.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "control", id: null, data: snapshot }) + "\n")); });
  await until(() => controls.snapshot?.state === "paused");
  await act(async () => { renderer!.update(<Probe active={false} />); });
  await until(() => cancelled === 1);
});

test("订阅被拒绝时明确显示原因且不能发送控制，重新激活后取得新的后端快照", async () => {
  let stream: ReadableStreamDefaultController<Uint8Array> | undefined;
  let authorized = false;
  let controls!: ReturnType<typeof useExecutionControls>;
  let posts = 0;
  installGatewayFetch(({ path, method }) => {
    if (method === "POST") posts++;
    expect(path).toBe("/api/v1/jobs/control/events");
    // 503 由共享传输层重连；这里验证不重试的拒绝被交付给执行控制。
    if (!authorized) return apiErrorResponse(403, "当前无权观察执行");
    return new Response(new ReadableStream<Uint8Array>({ start(controller) {
      stream = controller;
    } }), { headers: { "Content-Type": "application/x-ndjson" } });
  });
  function Probe({ active }: { active: boolean }) {
    controls = useExecutionControls({ apiPort: 49962, workspaceId: TEST_GATEWAY_WORKSPACE_KEY,
      sessionId: snapshot.session_id, threadId: snapshot.thread_id, active });
    return null;
  }
  await act(async () => { renderer = create(<Probe active />); });
  await until(() => controls.subscription?.message.includes("当前无权观察执行"));
  expect(controls.snapshot).toBeNull();
  await act(async () => { await controls.control("resume"); });
  expect(posts).toBe(0);
  await act(async () => { renderer!.update(<Probe active={false} />); });
  expect(controls.subscription).toBeUndefined();
  authorized = true;
  await act(async () => { renderer!.update(<Probe active />); });
  await until(() => stream !== undefined);
  expect(controls.snapshot).toBeNull();
  expect(controls.subscription).toBeUndefined();
  await act(async () => { stream!.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "control", id: null, data: snapshot }) + "\n")); });
  await until(() => controls.snapshot?.can_resume === true);
  expect(controls.subscription).toBeUndefined();
});
