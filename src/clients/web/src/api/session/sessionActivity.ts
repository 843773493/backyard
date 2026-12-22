import type {
  APIResponse,
  CursorPage,
  Session,
  SessionActivity,
} from "../../types/backend";
import { defineRealtimeEvent, REALTIME_IDLE_TIMEOUT_MS } from "../../../../../shared/realtime.js";
import {
  HttpRequestError,
  gatewayWorkspaceRequestHeaders,
  requestJson,
  unwrapApiData,
} from "../http";
import type { GatewayWorkspaceRequestTarget } from "../workspaceIdentity";
import { consumeRealtimeSubscription } from "../stream/realtime";

export class SessionActivityCursorGoneError extends Error {
  readonly status = 410;

  constructor(readonly cursor: number) {
    super(`Workspace 会话活动游标已失效: ${cursor}`);
    this.name = "SessionActivityCursorGoneError";
  }
}

export async function listSessionActivity(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  options: { after?: number; limit?: number } = {},
): Promise<CursorPage<SessionActivity>> {
  const params = new URLSearchParams({
    after: String(options.after ?? 0),
    limit: String(options.limit ?? 200),
  });
  try {
    return unwrapApiData(
      await requestJson<APIResponse<CursorPage<SessionActivity>>>(
        port,
        `/api/v1/session-catalog/events?${params.toString()}`,
        { headers: gatewayWorkspaceRequestHeaders(workspaceTarget) },
      ),
    );
  } catch (error: unknown) {
    if (error instanceof HttpRequestError && error.status === 410) {
      throw new SessionActivityCursorGoneError(options.after ?? 0);
    }
    throw error;
  }
}

export async function streamSessionActivity(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  options: {
    after?: number;
    signal?: AbortSignal;
    onReady?: (cursor: number) => void;
    onEvent?: (event: SessionActivity & { session?: Session | null }, cursor: number) => void;
    onActivity?: () => void;
    onDisconnected?: (error: unknown) => void;
  } = {},
): Promise<void> {
  let after = options.after;
  try {
    await consumeRealtimeSubscription(port, () => ({ path: `/api/v1/session-catalog/events/stream${after === undefined ? "" : `?after=${after}`}`, headers: gatewayWorkspaceRequestHeaders(workspaceTarget) }), {
      signal: options.signal,
      idleTimeoutMs: REALTIME_IDLE_TIMEOUT_MS,
      onActivity: options.onActivity,
      onDisconnected: options.onDisconnected,
      events: {
        ready: defineRealtimeEvent(data => {
          const cursor = (data as { cursor?: number } | null)?.cursor;
          if (cursor === undefined || !Number.isSafeInteger(cursor) || cursor < 0) {
            throw new Error("Workspace 会话活动流缺少有效的起始游标");
          }
          return cursor;
        }, cursor => {
          after = cursor;
          options.onReady?.(cursor);
        }),
        session_activity: defineRealtimeEvent(
          (data, frame) => {
            if (!frame.id) throw new Error("Workspace 会话活动流缺少 id 行");
            const cursor = Number(frame.id);
            if (!Number.isSafeInteger(cursor) || cursor < 1) {
              throw new Error(`Workspace 会话活动游标无效: ${frame.id}`);
            }
            return {
              cursor,
              event: data as SessionActivity & { session?: Session | null },
            };
          },
          ({ cursor, event }) => {
            if (after !== undefined && cursor <= after) return;
            options.onEvent?.(event, cursor);
            after = cursor;
          },
        ),
        cursor_gone: defineRealtimeEvent(
          (data, frame) => data,
          () => {
            throw new SessionActivityCursorGoneError(after ?? 0);
          },
        ),
      },
    });
  } catch (error) {
    if (error instanceof HttpRequestError && error.status === 410) {
      throw new SessionActivityCursorGoneError(after ?? 0);
    }
    throw error;
  }
}
