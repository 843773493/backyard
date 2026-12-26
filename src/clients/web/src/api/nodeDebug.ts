import { consumeRealtimeSubscription } from "./stream/realtime";
import { sharedObservation } from "./stream/sharedObservation";
import type { NodeDebugThreadSummaryDTO } from "@backyard/protocol/json/workspace/v2/public";
import { workspaceHeader } from "./http";
import { defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { validateNodeDebugThreadSummaryDTO } from "../../../../shared/sseRuntimeValidators.js";

type SummaryListener = (summary: NodeDebugThreadSummaryDTO | undefined) => void;
const observeSummary = sharedObservation<SummaryListener, { latest?: NodeDebugThreadSummaryDTO }>(
  () => ({}), (state, receive) => receive(state.latest),
);

/** 首帧为完整摘要。断线立即撤销附加资格，重连后由新首帧恢复。 */
export function observeNodeDebugSummary(port: number, workspaceId: string, sessionId: string, threadId: string,
  signal: AbortSignal, receive: SummaryListener): Promise<void> {
  const key = JSON.stringify([port, workspaceId, sessionId, threadId]);
  return observeSummary(key, receive, signal, (sourceSignal, state, notify) => {
    const publish: SummaryListener = next => {
      state.latest = next;
      notify(listener => listener(next));
    };
    return consumeRealtimeSubscription(port, () => ({
      path: `/api/v1/debug/node/summary-events?${new URLSearchParams({ session_id: sessionId, thread_id: threadId })}`,
      headers: workspaceHeader(workspaceId),
    }), {
      signal: sourceSignal, onDisconnected: () => publish(undefined),
      events: { state: defineRealtimeEvent(data => {
        if (!validateNodeDebugThreadSummaryDTO(data)) throw new RealtimeProtocolError('调试状态事件格式无效');
        const snapshot = data as NodeDebugThreadSummaryDTO;
        if (snapshot.session_id !== sessionId || snapshot.thread_id !== threadId) throw new RealtimeProtocolError('调试状态事件归属不一致');
        return snapshot;
      }, publish) },
    });
  });
}
