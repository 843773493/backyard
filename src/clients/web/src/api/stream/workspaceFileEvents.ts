import type { WorkspaceFileStreamBatch } from "../../types/backend";
import { defineRealtimeEvent } from "../../../../../shared/realtime.js";
import { REALTIME_IDLE_TIMEOUT_MS } from "./realtimeIdleTimeout";
import {
  validateSseError,
  validateWorkspaceFileChangeBatch,
} from "../../sse/sseRuntimeSchemas";
import { workspaceHeader } from "../http";
import { consumeRealtimeSubscription } from "./realtime";

export async function streamWorkspaceFileEvents(
  port: number,
  paths: readonly string[],
  options?: {
    workspaceId?: string | null;
    onBatch?: (batch: WorkspaceFileStreamBatch) => void;
    onReady?: (roots: readonly string[]) => void;
    signal?: AbortSignal;
  },
): Promise<void> {
  await consumeRealtimeSubscription(port, () => ({ path: '/api/v1/workspace/files/events', method: 'POST', headers: workspaceHeader(options?.workspaceId), body: JSON.stringify({ paths }) }), {
    signal: options?.signal,
    idleTimeoutMs: REALTIME_IDLE_TIMEOUT_MS,
    idleTimeoutError: (timeoutMs) => new Error(
      `文件监听流超过 ${timeoutMs}ms 未收到任何数据`,
    ),
    events: {
      ready: defineRealtimeEvent(validateWorkspaceFileChangeBatch, batch => options?.onReady?.(batch.invalidated_roots)),
      changes: defineRealtimeEvent(validateWorkspaceFileChangeBatch, batch => options?.onBatch?.(batch)),
      error: defineRealtimeEvent(validateSseError, error => { throw new Error(error.message); }),
    },
  });
}
