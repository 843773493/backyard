import { RealtimeConnectionExhaustedError } from "../../api/stream/realtime";
import {
  useCallback,
  useEffect,
  useRef,
} from "react";
import {
  SessionStreamIdleTimeoutError,
  streamSessionEvents,
  TraceCursorGoneError,
} from "../../api/stream/sessionTraceStream";
import { HttpRequestError } from "../../api/http";
import { SseProtocolError } from "../../sse/sseClient";
import { REALTIME_IDLE_TIMEOUT_MS } from "../../../../../shared/realtime.js";
import { isJobTerminalTraceType, tracePayloadString } from "../../state/traceEvents";
import type { SessionStreamEvent } from "../../types/backend";
import {
  SESSION_STREAM_MAX_RECONNECT_ATTEMPTS,
} from "./sessionEventStreamPolicy";
import {
  flushSessionStreamEventBatch,
} from "./batchUpdates";
import type { SetAppState } from "../contentViewLoaderTypes";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "../workspace/workspaceObservationLifecycle";
import { errorMessage } from "../../utils/errorMessage";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";

export function useSessionEventStream({
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  observationWorkspaceId = workspaceId,
  workspaceRequestTarget,
  sessionCacheKey,
  timelineReady,
  initialEventCursor,
  refreshTurnHistory,
  loadTerminalJobTurn,
  refreshExecution,
  setState,
}: {
  apiPort: number | null;
  sessionId: string | null;
  threadId?: string;
  workspaceId: string | null;
  observationWorkspaceId?: string | null;
  workspaceRequestTarget: GatewayWorkspaceRequestTarget | null;
  sessionCacheKey: string | null;
  timelineReady: boolean;
  initialEventCursor: string | null;
  refreshTurnHistory: () => void;
  loadTerminalJobTurn: (jobId: string) => Promise<void>;
  refreshExecution?: (executionId: string) => Promise<void>;
  setState: SetAppState;
}) {
  const observationState = useWorkspaceObservationState(observationWorkspaceId);
  const streamAbortRef = useRef<AbortController | null>(null);
  const lastEventCursorRef = useRef<string | null>(null);
  const routeRevisionRef = useRef<string | null>(null);
  // 游标失效恢复的有界计数。410 恢复必须触发 Turn bootstrap 重载，而重载会把
  // 本 effect 重建：计数若只放局部变量，每次重建都会归零，上限永远不可达，
  // 「上游持续 410」就会退化成无上限的流重建风暴。计数按会话作用域保存在
  // ref 里，只在切换会话或连接真正建立（收到任意活动，含心跳注释）时归零。
  // 绝不能因为 bootstrap 交回了一个「新」游标就归零：若服务端持续轮换游标
  // 而每个游标都立即失效，那种归零会把上限重新变成不可达。
  const cursorGoneRecoveryRef = useRef<{ scopeKey: string; count: number }>({
    scopeKey: "",
    count: 0,
  });

  const abortCurrentStream = useCallback(() => {
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
  }, []);

  useEffect(() => {
    if (apiPort === null || !sessionId || !timelineReady || observationState.paused) {
      abortCurrentStream();
      return;
    }

    abortCurrentStream();
    const controller = new AbortController();
    const unregisterObservation = registerWorkspaceObservation(observationWorkspaceId, controller);
    streamAbortRef.current = controller;
    const targetWorkspaceId = workspaceId;
    const targetSessionCacheKey = sessionCacheKey ?? sessionId;
    lastEventCursorRef.current = initialEventCursor;
    routeRevisionRef.current = null;
    // 游标失效恢复的作用域键：会话不变则沿用既有计数，切换会话才归零。
    const recoveryScopeKey = `${targetSessionCacheKey}::${sessionId}`;
    if (cursorGoneRecoveryRef.current.scopeKey !== recoveryScopeKey) {
      cursorGoneRecoveryRef.current = { scopeKey: recoveryScopeKey, count: 0 };
    }
    const pendingStreamEvents: SessionStreamEvent[] = [];
    const executionByJob = new Map<string, string>();
    const dirtyExecutions = new Set<string>();
    let readingExecutions = false;
    let flushTimerId: number | null = null;

    const flushExecutions = async () => {
      if (!refreshExecution || readingExecutions) return;
      readingExecutions = true;
      try {
        while (dirtyExecutions.size && !controller.signal.aborted) {
          const executions = [...dirtyExecutions];
          dirtyExecutions.clear();
          for (const id of executions) {
            if (controller.signal.aborted) return;
            try {
              await refreshExecution(id);
            } catch (error) {
              if (!controller.signal.aborted) {
                setState(previous => ({...previous, status: `加载后台执行失败: ${errorMessage(error)}`}));
              }
            }
          }
        }
      } finally {
        readingExecutions = false;
      }
    };

    const flushStreamEvents = () => {
      if (flushTimerId !== null) {
        window.clearTimeout(flushTimerId);
        flushTimerId = null;
      }
      const events = pendingStreamEvents.splice(0);
      if (events.length === 0 || controller.signal.aborted) {
        return;
      }
      flushSessionStreamEventBatch(events, {
        apiPort,
        sessionId,
        threadId,
        workspaceId: targetWorkspaceId,
        sessionCacheKey: targetSessionCacheKey,
        setState,
        signal: controller.signal,
      });
      void flushExecutions();
    };

    const enqueueStreamEvent = (event: SessionStreamEvent, cursor: string) => {
      lastEventCursorRef.current = cursor;
      pendingStreamEvents.push(event);
      if (refreshExecution && event.type === "status_change"
        && tracePayloadString(event, "reason") === "internal_execution_history_changed") {
        const executionId = tracePayloadString(event, "execution_id");
        if (executionId) {
          executionByJob.set(event.job_id, executionId);
          dirtyExecutions.add(executionId);
        }
      }
      if (isJobTerminalTraceType(event.type)) {
        const executionId = executionByJob.get(event.job_id);
        if (executionId) {
          executionByJob.delete(event.job_id);
          dirtyExecutions.add(executionId);
        }
        flushStreamEvents();
        if (executionId) return;
        void loadTerminalJobTurn(event.job_id).catch((error: unknown) => {
          if (controller.signal.aborted) return;
          const message = errorMessage(error);
          setState((latest) => ({
            ...latest,
            status: `加载已完成 Turn 失败: ${message}`,
          }));
        });
        return;
      }
      if (flushTimerId === null) {
        flushTimerId = window.setTimeout(flushStreamEvents, 32);
      }
    };

    const connect = async () => {
      try {
        await streamSessionEvents(apiPort, sessionId, {
          workspaceId: targetWorkspaceId,
          threadId,
          afterCursor: lastEventCursorRef.current,
          signal: controller.signal,
          onEvent: enqueueStreamEvent,
          onActivity: () => {
            // 连接取得活动后，下一次领域游标失效可以重新走完整的有界补读。
            // 传输重试预算由共享入口的稳定窗口独立管理，不在这里重置。
            cursorGoneRecoveryRef.current.count = 0;
          },
          onDisconnected: (error) => {
            if (controller.signal.aborted) return;
            const timeout = error instanceof Error
              && error.cause instanceof SessionStreamIdleTimeoutError;
            setState((previous) => ({
              ...previous,
              status: `${timeout ? "事件流心跳超时" : "事件流断开"}，正在由共享订阅恢复: ${errorMessage(error)}`,
            }));
          },
          onConnected: (routeRevision) => {
            const previousRevision = routeRevisionRef.current;
            routeRevisionRef.current = routeRevision;
            if (
              previousRevision
              && routeRevision
              && previousRevision !== routeRevision
            ) {
              setState((previous) => ({
                ...previous,
                status: "工作区后端已换代，正在恢复实时事件流",
              }));
            }
          },
          idleTimeoutMs: REALTIME_IDLE_TIMEOUT_MS,
        });
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof RealtimeConnectionExhaustedError) {
          setState(previous => ({ ...previous, status: error.message }));
          return;
        }
        if (error instanceof TraceCursorGoneError) {
          // 410 恢复不能像普通重连那样只靠局部计数：它会触发 Turn bootstrap
          // 重载并用 refreshTurnHistory 重建本 effect，局部计数每次都会被清零。
          // 因此这里累加 ref 计数并给出可见终态，杜绝「上游持续 410」的无上限风暴。
          cursorGoneRecoveryRef.current.count += 1;
          if (
            cursorGoneRecoveryRef.current.count
            >= SESSION_STREAM_MAX_RECONNECT_ATTEMPTS
          ) {
            setState((prev) => ({
              ...prev,
              status: `事件流连续 ${SESSION_STREAM_MAX_RECONNECT_ATTEMPTS} 次游标失效，已停止自动恢复；请手动刷新或切换会话后重试`,
            }));
            return;
          }
          setState((prev) => ({
            ...prev,
            status: "事件游标已失效，正在重新加载有界 Turn bootstrap",
          }));
          refreshTurnHistory();
          return;
        }
        const message = errorMessage(error);
        setState((previous) => ({
          ...previous,
          status: `${error instanceof SseProtocolError
            || (error instanceof HttpRequestError && error.status >= 400 && error.status < 500)
            ? "事件流未确认"
            : "事件流已停止"}: ${message}`,
          sessionExecutionSyncError: message,
        }));
      }
    };

    const connectTimerId = window.setTimeout(() => {
      void connect();
    }, 120);

    return () => {
      unregisterObservation();
      window.clearTimeout(connectTimerId);
      if (flushTimerId !== null) {
        window.clearTimeout(flushTimerId);
      }
      controller.abort();
    };
  }, [
    abortCurrentStream,
    apiPort,
    initialEventCursor,
    loadTerminalJobTurn,
    refreshExecution,
    refreshTurnHistory,
    sessionCacheKey,
    sessionId,
    threadId,
    setState,
    timelineReady,
    observationState,
    observationWorkspaceId,
    workspaceId,
    workspaceRequestTarget,
  ]);

  return { abortCurrentStream };
}
