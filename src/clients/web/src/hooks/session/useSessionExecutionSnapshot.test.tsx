import "fake-indexeddb/auto";
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useState } from "react";
import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import { createSessionTurnTimeline, type SessionTurnTimeline } from "../../state/session/turnTimeline";
import type { TurnDetail } from "../../types/backend";
import type { ExecutionSteerReceiptDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import type { AppState } from "../../types/frontend";
import { INITIAL_APP_STATE } from "../app/appStateSeed";
import { cloneMaps } from "../../state/appStateMaps";
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment,
  TEST_GATEWAY_WORKSPACE_KEY as workspace } from "../../tests/fixtures/session/gatewayEnvironment";
import { useSessionExecutionSnapshot } from "./useSessionExecutionSnapshot";

useRealtimeSocket();
let renderer: ReactTestRenderer | undefined;
let state = INITIAL_APP_STATE;
let controller: ReturnType<typeof useSessionExecutionSnapshot>;
const key = JSON.stringify([workspace, "session", "child"]);
const readState = () => state;
const refreshTurnInputs = async () => undefined;
function Probe({ active = true, timeline, onRefresh = refreshTurnInputs }: { active?: boolean; timeline?: SessionTurnTimeline; onRefresh?: (turnId: string) => Promise<void> }) {
  const [view, setState] = useState<AppState>(() => ({ ...cloneMaps(INITIAL_APP_STATE), turnTimelinesByThreadScope: new Map(timeline ? [[key, timeline]] : []), currentSessionWorkspaceId: workspace,
    currentSession: { session_id: "session", thread_id: "main", workspace_id: "workspace-one", resource_identity: "session:one", uri: "backyard://workspace/workspace-one/resources/session/session-one", scope: "workspace", title: "会话",
      archived_at: undefined,
      created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z" } }));
  state = view;
  controller = useSessionExecutionSnapshot({ active, apiPort: 8111, currentSessionId: "session", currentThreadId: "child",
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
  await act(async () => { await controller.confirmExecutionSnapshot(); });
  expect(requests).toEqual(["/api/v1/jobs/control/events", "/api/v1/sessions/session/pending-requests"]);
  await act(async () => { renderer!.update(<Probe active={false} />); });
  await until(() => cancelled === 1);
  await act(async () => { renderer!.update(<Probe />); });
  await until(() => state.activeJobIdsByThreadScope.get(key) === "job-child");
  expect(requests.filter(path => path.endsWith('/control/events'))).toHaveLength(2);
});


test("未曾观察 pending 的输入仍触发有界发现；单条回执乱序不回退其它操作", async () => {
  const receipt = (operation: string, status: string, revision: number): ExecutionSteerReceiptDTO => ({
    session_id: "session", thread_id: "child", execution_id: "execution", job_id: "job", turn_id: "turn",
    operation_id: operation, message_id: operation, item_id: `item-${operation}`, status, revision,
    created_at: "2026-11-26T00:00:00Z",
  });
  const first = receipt("S1", "applied", 8), second = receipt("S2", "pending", 9);
  const turn: TurnDetail = { turn_id: "turn", job_id: "job", session_id: "session", ordinal: 1, revision: 1,
    status: "running", source_view_id: "view", source_view_revision: 1, root_logical_item_ordinal: 1,
    items_view: "full", created_at: first.created_at, updated_at: first.created_at,
    user_messages: [first, second].map(steer => ({ message_id: steer.message_id, content: steer.operation_id,
      attachments: [], created_at: steer.created_at, steer })), final_response: "已展开正文" };
  const timeline = { ...createSessionTurnTimeline(key), threadId: "child", turnsById: { turn }, orderedTurnIds: ["turn"] };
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
  await act(async () => { renderer = create(<Probe timeline={timeline} onRefresh={onRefresh} />); });
  await act(async () => {
    publish("steer", { ...second, status: "applied", revision: 10 });
    publish("steer", { ...first, status: "pending", revision: 7 });
    publish("steer", second);
  });
  expect(state.turnTimelinesByThreadScope.get(key)?.turnsById.turn.user_messages?.map(input => input.steer?.status))
    .toEqual(["applied", "applied"]);
  const running = { session_id: "session", thread_id: "child", execution_id: "execution",
    job_id: "job", turn_id: "turn", state: "running", advancement_paused: false, can_resume: false,
    can_steer: true, pending_steers: [], steer_revision: 11 };
  await act(async () => publish("control", running));
  await until(() => refreshes.includes("turn"));
  await act(async () => publish("steer", receipt("S3", "applied", running.steer_revision)));
  expect(refreshes).toEqual(["turn"]);
  expect(state.sessionExecutionSyncError).toBeNull();
  expect(state.turnTimelinesByThreadScope.get(key)?.turnsById.turn).toMatchObject({ final_response: "已展开正文" });
  expect(state.pendingConversations.get(key)?.[0]).toMatchObject({ turnId: "turn", executionId: "execution" });
  await act(async () => publish("control", { ...running, steer_revision: 12 }));
  await until(() => refreshes.length === 2);
  await act(async () => {
    publish("control", { session_id: "session", thread_id: "child", state: "idle",
      job_id: null, execution_id: null, turn_id: null, advancement_paused: false, can_resume: false,
      can_steer: false, steer_unavailable_reason: "idle", pending_steers: [], steer_revision: 13 });
    publish("pending", { session_id: "session", thread_id: "child",
      active_job_id: null, requests: [], snapshot_version: 13 });
  });
  await until(() => state.pendingQueueVersions.get(key)?.get("child") === 13);
  expect(state.sessionExecutionSyncError).toBeNull();
  expect(state.activeJobIdsByThreadScope.has(key)).toBe(false);
  expect(refreshes).toEqual(["turn", "turn"]);
});
