import "fake-indexeddb/auto";
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useState } from "react";
import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import { createSessionTurnTimeline, type SessionTurnTimeline } from "../../state/session/turnTimeline";
import type { AppState } from "../../types/frontend";
import { INITIAL_APP_STATE } from "../app/appStateSeed";
import { cloneMaps } from "../../state/appStateMaps";
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment,
  TEST_GATEWAY_WORKSPACE_KEY as workspace } from "../../tests/fixtures/session/gatewayEnvironment";
import { pendingSnapshotReader, useSessionExecutionSnapshot } from "./useSessionExecutionSnapshot";

useRealtimeSocket();
let renderer: ReactTestRenderer | undefined;
let state = INITIAL_APP_STATE;
let confirmPending: ReturnType<typeof pendingSnapshotReader>;
const key = JSON.stringify([workspace, "session", "child"]);
const readState = () => state;
const refreshTurnInputs = async () => undefined;
function Probe({ active = true, timeline, onRefresh = refreshTurnInputs }: { active?: boolean; timeline?: SessionTurnTimeline; onRefresh?: (turnId: string) => Promise<void> }) {
  const [view, setState] = useState<AppState>(() => ({ ...cloneMaps(INITIAL_APP_STATE), turnTimelinesByThreadScope: new Map(timeline ? [[key, timeline]] : []), currentSessionWorkspaceId: workspace,
    currentSession: { session_id: "session", thread_id: "main", workspace_id: "workspace-one", resource_identity: "session:one", uri: "backyard://workspace/workspace-one/resources/session/session-one", scope: "workspace", title: "会话",
      archived_at: undefined,
      created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z" } }));
  state = view;
  const [read] = useState(() => pendingSnapshotReader(8111, workspace, "session", "child", key, new AbortController().signal, setState));
  confirmPending = read;
  useSessionExecutionSnapshot({ active, apiPort: 8111, currentSessionId: "session", currentThreadId: "child",
    currentThreadScopeKey: key, currentWorkspaceId: workspace, setState, readState, refreshTurnInputs: onRefresh });
  return null;
}
afterEach(() => { act(() => renderer?.unmount()); renderer = undefined; restoreGatewayTestEnvironment(); });
async function until(check: () => boolean): Promise<void> {
  for (let i = 0; i < 100; i++) {
    if (check()) return;
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 1)); });
  }
  throw new Error("执行摘要未收到权威状态");
}

test("执行观察失败后，成功读回队列不解除原来源错误", async () => {
  const snapshot = { session_id: "session", thread_id: "child", active_job_id: "job-child", requests: [], snapshot_version: 1 };
  const requests: string[] = [];
  installGatewayFetch(({ path }) => {
    requests.push(path);
    if (path.endsWith("/control/events")) return new Response("denied", { status: 403 });
    return apiSuccessResponse(snapshot);
  });
  await act(async () => { renderer = create(<Probe />); await new Promise(resolve => setTimeout(resolve, 30)); });
  const before = state.threadSyncIssues.execution;
  expect(before).toBeTruthy();
  await act(async () => { await confirmPending(); });
  expect(state.threadSyncIssues.execution).toBe(before);
  expect(state.activeJobIdsByThreadScope.get(key)).toBe("job-child");
  expect(requests).toEqual(["/api/v1/jobs/control/events", "/api/v1/sessions/session/pending-requests"]);
  expect(state.threadSyncIssues?.execution?.message).toBeTruthy();
  expect(state.threadSyncIssues?.execution?.retry).toBeUndefined();
});

test("执行摘要消费实时队列；显式确认才补读，停用仅释放订阅", async () => {
  const snapshot = { session_id: "session", thread_id: "child", active_job_id: "job-child", requests: [], snapshot_version: 1 };
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  let cancelled = 0;
  const requests: string[] = [];
  installGatewayFetch(({ path }) => {
    requests.push(path);
    if (path === "/api/v1/jobs/control/events") return new Response(new ReadableStream<Uint8Array>({
      start(value) { stream = value; value.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "pending", id: null, data: snapshot }) + "\n")); },
      cancel() { cancelled++; },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
    expect(path).toBe("/api/v1/sessions/session/pending-requests");
    return apiSuccessResponse(snapshot);
  });
  await act(async () => { renderer = create(<Probe />); });
  await until(() => state.activeJobIdsByThreadScope.get(key) === "job-child");
  expect(requests).toEqual(["/api/v1/jobs/control/events"]);
  await act(async () => { stream.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "pending", id: null, data: { ...snapshot, active_job_id: null, snapshot_version: 2 } }) + "\n")); });
  await until(() => !state.activeJobIdsByThreadScope.has(key));
  expect(requests).toHaveLength(1);
  snapshot.snapshot_version = 3;
  await act(async () => { await confirmPending(); });
  expect(requests).toEqual(["/api/v1/jobs/control/events", "/api/v1/sessions/session/pending-requests"]);
  await act(async () => { renderer!.update(<Probe active={false} />); });
  await until(() => cancelled === 1);
  await act(async () => { renderer!.update(<Probe />); });
  await until(() => state.activeJobIdsByThreadScope.get(key) === "job-child");
  expect(requests.filter(path => path.endsWith('/control/events'))).toHaveLength(2);
});


test("待采用输入离开权威快照后刷新原 Turn，乱序快照不复活待发行", async () => {
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  const refreshes: string[] = [];
  const publish = (event: string, data: unknown) => stream.enqueue(new TextEncoder().encode(
    JSON.stringify({ type: "event", event, id: null, data }) + "\n"));
  installGatewayFetch(({ path }) => {
    expect(path).toBe("/api/v1/jobs/control/events");
    return new Response(new ReadableStream<Uint8Array>({ start(value) { stream = value; } }),
      { headers: { "Content-Type": "application/x-ndjson" } });
  });
  const onRefresh = async (turnId: string) => { refreshes.push(turnId); };
  await act(async () => { renderer = create(<Probe onRefresh={onRefresh} />); });
  const running = { session_id: "session", thread_id: "child", execution_id: "execution",
    job_id: "job", turn_id: "turn", state: "running", advancement_paused: false, can_resume: false };
  const pending = { session_id: "session", thread_id: "child", active_job_id: "job", thread_revision: 5,
    snapshot_version: 5, requests: [{
      message_id: "msg_s1", operation_id: "op_s1", session_id: "session", thread_id: "child",
      content: "等待合法边界", status: "queued", position: 0, enqueue_sequence: 1, snapshot_version: 5,
      agent_id: "default", queue_dispatch_policy: "after_execution", pending_steering: true,
      created_at: "2026-11-26T00:00:00Z", updated_at: "2026-11-26T00:00:00Z",
      message_created_at: "2026-11-26T00:00:00Z", attachments: [], message_metadata: { updated_at: "2026-11-26T00:00:00Z" },
      job_id: null, turn_id: null, execution_binding: null, gateway_id: null, request_id: null,
    }] };
  await act(async () => { publish("control", running); publish("pending", pending); });
  await until(() => state.pendingConversations.get(key)?.some(row => row.pendingSteering) === true);
  expect(refreshes).toEqual(["turn"]);
  const applied = { ...pending, requests: [], snapshot_version: 6, thread_revision: 6 };
  await act(async () => { publish("pending", applied); publish("pending", pending); publish("pending", applied); });
  await until(() => refreshes.length === 2);
  expect(state.pendingConversations.get(key)?.some(row => row.pendingSteering)).toBeFalsy();
  expect(state.threadSyncIssues.execution).toBeUndefined();
  expect(refreshes).toEqual(["turn", "turn"]);
});
