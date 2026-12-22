import { consumeRealtimeSubscription } from "./stream/realtime";
import type { NodeDebugThreadSummaryDTO } from "../types/protocol_generated/backyard/workspace/v2/public";
import { workspaceHeader } from "./http";
import { defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { validateNodeDebugThreadSummaryDTO } from "../../../../shared/sseRuntimeValidators.js";

/** 调试状态沿统一 WS 推送，专用 DAP 字节协议继续独立。 */
export async function observeNodeDebugSummary(port: number, workspaceId: string | null, sessionId: string, threadId: string,
  signal: AbortSignal, onState: (state: NodeDebugThreadSummaryDTO) => void, onDisconnected: () => void): Promise<void> {
  await consumeRealtimeSubscription(port, () => ({
    path: `/api/v1/debug/node/summary-events?${new URLSearchParams({ session_id: sessionId, thread_id: threadId })}`,
    headers: workspaceHeader(workspaceId),
  }), { signal, onDisconnected, events: { state: defineRealtimeEvent(data => {
    const state = data;
    if (!validateNodeDebugThreadSummaryDTO(state)) throw new RealtimeProtocolError('调试状态事件格式无效');
    const snapshot = state as NodeDebugThreadSummaryDTO;
    if (snapshot.session_id !== sessionId || snapshot.thread_id !== threadId) throw new RealtimeProtocolError('调试状态事件归属不一致');
    return snapshot;
  }, onState) } });
}
