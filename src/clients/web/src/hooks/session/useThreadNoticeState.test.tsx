import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import {
  apiErrorResponse, apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment,
  TEST_GATEWAY_WORKSPACE_KEY,
} from "../../tests/fixtures/session/gatewayEnvironment";
import { useThreadNoticeState } from "./useThreadNoticeState";

useRealtimeSocket();
let renderer: ReactTestRenderer | undefined;
afterEach(() => {
  act(() => renderer?.unmount());
  renderer = undefined;
  restoreGatewayTestEnvironment();
});

test("较新的确认快照不吞掉迟到的部分拒绝", async () => {
  const target = { port: 8127, workspaceKey: TEST_GATEWAY_WORKSPACE_KEY, sessionId: "session", threadId: "thread" };
  const accepted = "activity:stream:accepted", rejected = "activity:stream:rejected";
  const ids = [accepted, rejected];
  const receipt = (revision: number, acknowledged_ids: string[], rejected_ids: string[] = []) => ({
    session_id: target.sessionId, thread_id: target.threadId, covered_ids: ids,
    revision, acknowledged_ids, rejected_ids,
  });
  let current!: ReturnType<typeof useThreadNoticeState>;
  function Probe() {
    current = useThreadNoticeState(target, ids, true);
    return null;
  }
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  const emit = (data: ReturnType<typeof receipt>) => stream.enqueue(new TextEncoder().encode(
    JSON.stringify({ type: "event", event: "notice_state", id: null, data }) + "\n",
  ));
  const write = Promise.withResolvers<Response>();
  const writeReceived = Promise.withResolvers<void>();
  const methods: string[] = [];
  installGatewayFetch(({ path, method, init }) => {
    methods.push(method + " " + path.split("/").at(-1));
    expect(JSON.parse(String(init?.body)).notice_ids).toEqual(ids);
    if (path.endsWith("/events")) return new Response(new ReadableStream<Uint8Array>({
      start(controller) { stream = controller; emit(receipt(1, [])); },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
    if (method === "PUT") {
      writeReceived.resolve();
      return write.promise;
    }
    return apiSuccessResponse(receipt(11, [accepted]));
  });
  await act(async () => { renderer = create(<Probe />); });
  expect(current.ready.size).toBe(2);
  let settling!: Promise<void>;
  await act(async () => { settling = current.dismiss(ids, () => true); await writeReceived.promise; });
  expect(current.acknowledged).toEqual(new Set(ids));
  await act(async () => { emit(receipt(11, [accepted])); });
  await act(async () => {
    write.resolve(apiSuccessResponse(receipt(2, [accepted], [rejected])));
    await settling;
  });
  expect(current.acknowledged).toEqual(new Set([accepted]));
  expect(current.error).toBeTruthy();
  expect(methods).toEqual(["POST events", "PUT acknowledged"]);
});

test("首批结果未知时按原身份核实，失去准入后的次批保持未发送", async () => {
  const target = { port: 8128, workspaceKey: TEST_GATEWAY_WORKSPACE_KEY, sessionId: "session", threadId: "thread" };
  const activity = "activity:stream:A", execution = "execution:B";
  const streams = new Map<string, ReadableStreamDefaultController<Uint8Array>>();
  const publish = (id: string, confirmed: boolean) => streams.get(id)!.enqueue(new TextEncoder().encode(
    JSON.stringify({ type: "event", event: "notice_state", id: null, data: {
      session_id: target.sessionId, thread_id: target.threadId, covered_ids: [id],
      revision: confirmed ? 9 : 1, acknowledged_ids: confirmed ? [id] : [], rejected_ids: [],
    } }) + "\n",
  ));
  let activities!: ReturnType<typeof useThreadNoticeState>;
  let executions!: ReturnType<typeof useThreadNoticeState>;
  function Probe({ firstId = activity }: { firstId?: string }) {
    activities = useThreadNoticeState(target, [firstId], true);
    executions = useThreadNoticeState(target, [execution], true);
    return null;
  }
  const response = Promise.withResolvers<Response>();
  const dispatched = Promise.withResolvers<void>();
  const requests: string[] = [];
  installGatewayFetch(({ path, method, init }) => {
    const [id] = JSON.parse(String(init?.body)).notice_ids;
    if (path.endsWith("/events")) return new Response(new ReadableStream<Uint8Array>({
      start(controller) { streams.set(id, controller); publish(id, false); },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
    requests.push(`${method} ${id}`);
    if (method === "PUT") {
      dispatched.resolve();
      return response.promise;
    }
    return apiErrorResponse(403, "读权限已撤销");
  });
  await act(async () => { renderer = create(<Probe />); });
  expect(activities.ready).toEqual(new Set([activity]));
  expect(executions.ready).toEqual(new Set([execution]));
  let writable = true;
  const canWrite = () => writable;
  let settling!: Promise<void>;
  await act(async () => {
    // 使用菜单打开时冻结的两个动作。第一批回执处理完才检查第二批的准入。
    const second = executions.dismiss;
    settling = activities.dismiss([activity], canWrite).then(() => second([execution], canWrite));
    await dispatched.promise;
  });
  writable = false;
  await act(async () => { renderer!.update(<Probe firstId="activity:stream:other-page" />); });
  await act(async () => { response.resolve(apiErrorResponse(503, "回执丢失")); await settling; });
  expect(requests).toEqual([`PUT ${activity}`, `POST ${activity}`]);
  expect(activities.acknowledged).toEqual(new Set([activity]));
  expect(activities.error).toContain("读权限已撤销");
  expect(executions.acknowledged.size).toBe(0);
  expect(executions.error).toBeTruthy();
  await act(async () => { activities.retry(canWrite); });
  expect(activities.error).toContain("读权限已撤销");
  expect(requests).toEqual([`PUT ${activity}`, `POST ${activity}`, `POST ${activity}`]);
  writable = true;
  await act(async () => { renderer!.update(<Probe />); });
  await act(async () => { publish(activity, true); });
  expect(activities.acknowledged).toEqual(new Set([activity]));
  expect(activities.error).toBeUndefined();
  expect(executions.acknowledged.size).toBe(0);
  expect(requests).toEqual([`PUT ${activity}`, `POST ${activity}`, `POST ${activity}`]);
});

test("补读早于提交时由有效订阅结清，错误覆盖和旧帧不改变原提醒", async () => {
  const target = { port: 8129, workspaceKey: TEST_GATEWAY_WORKSPACE_KEY, sessionId: "session", threadId: "thread" };
  const id = "activity:stream:target";
  const otherId = "activity:stream:outside";
  const snapshot = (revision: number, acknowledged: boolean, covered = id) => ({
    session_id: target.sessionId, thread_id: target.threadId, covered_ids: [covered],
    revision, acknowledged_ids: acknowledged ? [covered] : [], rejected_ids: [],
  });
  let current!: ReturnType<typeof useThreadNoticeState>;
  function Probe() {
    current = useThreadNoticeState(target, [id], true);
    return null;
  }
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  const emit = (data: ReturnType<typeof snapshot>) => stream.enqueue(new TextEncoder().encode(
    JSON.stringify({ type: "event", event: "notice_state", id: null, data }) + "\n",
  ));
  const requests: string[] = [];
  let reads = 0;
  installGatewayFetch(({ path, method, init }) => {
    expect(JSON.parse(String(init?.body)).notice_ids).toEqual([id]);
    if (path.endsWith("/events")) return new Response(new ReadableStream<Uint8Array>({
      start(controller) { stream = controller; emit(snapshot(1, false)); },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
    requests.push(method);
    if (method === "PUT") return apiErrorResponse(503, "回执丢失");
    return apiSuccessResponse(++reads === 1 ? snapshot(2, false) : snapshot(8, true, otherId));
  });
  await act(async () => { renderer = create(<Probe />); });
  expect(current.ready).toEqual(new Set([id]));
  await act(async () => { await current.dismiss([id], () => true); });
  expect(current.acknowledged).toEqual(new Set([id]));
  expect(current.error).toBeTruthy();
  await act(async () => { current.retry(() => false); });
  expect(current.error).toContain("提示确认范围不一致");
  expect(current.acknowledged).toEqual(new Set([id]));
  await act(async () => { emit(snapshot(9, true)); });
  expect(current.error).toBeUndefined();
  await act(async () => { emit(snapshot(4, false)); });
  expect(current.acknowledged).toEqual(new Set([id]));
  expect(requests).toEqual(["PUT", "POST", "POST"]);
});
