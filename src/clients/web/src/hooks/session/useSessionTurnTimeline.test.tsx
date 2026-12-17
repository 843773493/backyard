import { expect, mock, test } from "bun:test";
import React from "react";
import { act, create } from "react-test-renderer";
import { createSessionTurnTimeline } from "../../state/session/turnTimeline";
import { createMessageStreamState } from "../../state/messageStream/state";
import type { AppState } from "../../types/frontend";
import { useSessionJobTurnLoader } from "./useSessionTurnTimeline";
import type { useSessionTurnHistory } from "../sessionTurnHistory/useSessionTurnHistory";

test("已有根 Turn 后，本 Thread 和其它 Thread 派发都不再触发历史补读", async () => {
  const scope = "workspace::session", turnId = "turn-active", threadId = "thread-main";
  const timeline = { ...createSessionTurnTimeline(scope, 1), threadId, phase: "ready" as const,
    turnsById: { [turnId]: { turn_id: turnId, revision: 1 } } };
  const main = { ...createMessageStreamState("session", turnId, "stream-main", scope, threadId),
    currentModelCallId: "call-first" };
  const sibling = { ...createMessageStreamState("session", turnId, "stream-child", scope, "thread-child"),
    currentModelCallId: "call-child" };
  let state = {
    activeJobIdsByThreadScope: new Map(),
    pendingConversations: new Map(),
    turnTimelinesByThreadScope: new Map([[scope, timeline]]),
    // sibling 故意排在前面，不能把同 Session 的其它 Thread 当成当前调用。
    messageStreamsByTurnStream: new Map([["child", sibling], ["main", main]]),
  } as unknown as AppState;
  const latest = { current: state };
  const load = mock(async (..._args: Parameters<ReturnType<typeof useSessionTurnHistory>["loadTurnDetails"]>) => {});
  const setState = mock(() => {});
  let settle!: ReturnType<typeof useSessionJobTurnLoader>;
  function Harness({ snapshot }: { snapshot: AppState }) {
    settle = useSessionJobTurnLoader({ state: snapshot, latestStateRef: latest, sessionCacheKey: scope,
      loadTurnDetails: load, setState });
    return null;
  }
  let renderer!: ReturnType<typeof create>;
  try {
    await act(async () => { renderer = create(<Harness snapshot={state} />); });
    expect(load).not.toHaveBeenCalled();
    state = { ...state, messageStreamsByTurnStream: new Map([
      ["child", { ...sibling, currentModelCallId: "call-child-new" }], ["main", main],
    ]) };
    await act(async () => { renderer.update(<Harness snapshot={state} />); });
    expect(load).not.toHaveBeenCalled();
    state = { ...state, messageStreamsByTurnStream: new Map([
      ["child", sibling], ["main", { ...main, currentModelCallId: "call-second" }],
    ]) };
    await act(async () => { renderer.update(<Harness snapshot={state} />); });
    expect(load).not.toHaveBeenCalled();
    expect(timeline.turnsById[turnId].revision).toBe(1);
    await settle("job-missed-while-offline");
    expect(load).not.toHaveBeenCalled();
    expect(setState).not.toHaveBeenCalled();
  } finally {
    act(() => renderer.unmount());
  }
});
