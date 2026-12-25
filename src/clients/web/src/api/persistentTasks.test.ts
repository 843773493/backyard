import { afterEach, beforeEach, expect, spyOn, test } from "bun:test";
import * as realtime from "./stream/realtime";
import { watchPersistentTasks } from "./persistentTasks";
import { installGatewayTestWindow } from "../tests/fixtures/session/gatewayBrowserGlobals";
import { restoreGatewayTestEnvironment } from "../tests/fixtures/session/gatewayEnvironment";

const target = { gateway_id: "gateway-one", workspace_id: "workspace-one" };
const slot = { session_id: "session", thread_id: "main", goal: null, control_revision: 3, sync_version: 7 };
const snapshot = { items: [], active_runs: [], runtime: { state: "running", recovering_tasks: 0 }, session_goal: slot };
const restores: Array<() => void> = [];
async function stream(value: unknown, options: Parameters<typeof realtime.consumeRealtimeSubscription>[2]) {
  const handler = options.events.snapshot;
  if (handler && typeof handler !== "function") { const frame = { event: "snapshot", type: "event" as const, data: value, id: null };
    await handler.handle(handler.decode(frame.data, frame), frame); }
}
beforeEach(() => { installGatewayTestWindow(8111); });
afterEach(() => { restores.splice(0).forEach(restore => restore()); restoreGatewayTestEnvironment(); });

test("同一 owner 的完整槽位只交给共享订阅入口恢复，不补 Goal GET", async () => {
  const request = spyOn(realtime, "consumeRealtimeSubscription")
    .mockImplementation(async (_port, _request, options) => stream(snapshot, options));
  restores.push(() => request.mockRestore());
  const controller = new AbortController();
  const received: unknown[] = [];
  await watchPersistentTasks(8111, target, controller.signal, value => { received.push(value.session_goal); controller.abort(); }, () => {}, "session");
  expect(received).toEqual([slot]);
  expect(request).toHaveBeenCalledTimes(1);
  const subscription = request.mock.calls[0]![1]();
  const url = new URL(subscription.path, "http://localhost");
  expect(url.pathname).toBe("/api/v1/persistent-tasks/events");
  expect(Object.fromEntries(url.searchParams)).toEqual({ current: "true", session_id: "session" });
  expect(new Headers(subscription.headers).get("X-Backyard-Target-Gateway-Id")).toBe("gateway-one");
});

test("共享入口交付的传输错误直接上抛，不在业务层重开第二份预算", async () => {
  const request = spyOn(realtime, "consumeRealtimeSubscription")
    .mockRejectedValue(new TypeError("网络断开"));
  restores.push(() => request.mockRestore());
  await expect(watchPersistentTasks(8111, target, new AbortController().signal, () => {}, () => {}, "session"))
    .rejects.toThrow("网络断开");
  expect(request).toHaveBeenCalledTimes(1);
});

test("协议缺少Goal槽位明确失败，不用无限重连掩盖", async () => {
  const request = spyOn(realtime, "consumeRealtimeSubscription").mockImplementation(async (_port, _request, options) => stream({ ...snapshot, session_goal: undefined }, options));
  restores.push(() => request.mockRestore());
  await expect(watchPersistentTasks(8111, target, new AbortController().signal, () => {}, () => {}, "session"))
    .rejects.toThrow("缺少 Goal 槽位");
  expect(request).toHaveBeenCalledTimes(1);
});

test("消费者的main归属错误立即暴露，不当作网络故障重试", async () => {
  const request = spyOn(realtime, "consumeRealtimeSubscription").mockImplementation(async (_port, _request, options) => stream(snapshot, options));
  restores.push(() => request.mockRestore());
  await expect(watchPersistentTasks(8111, target, new AbortController().signal, () => { throw new Error("main Thread 不一致"); }, () => {}, "session"))
    .rejects.toThrow("main Thread 不一致");
  expect(request).toHaveBeenCalledTimes(1);
});
