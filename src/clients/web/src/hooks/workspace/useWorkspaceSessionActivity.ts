import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { useEffect } from "react";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "./workspaceObservationLifecycle";
import {
  listSessionActivity,
  SessionActivityCursorGoneError,
  streamSessionActivity,
} from "../../api/session/sessionActivity";
import type { SessionActivity } from "../../types/backend";
import type { SetAppState } from "../contentViewLoaderTypes";
import { refreshWorkspaceSessionList } from "../sessionEventStream/sessionRefresh";
import {
  SESSION_STREAM_MAX_RECONNECT_ATTEMPTS,
  sessionStreamReconnectDelay,
} from "../sessionEventStream/sessionEventStreamPolicy";
import { waitForReconnect } from "../sessionEventStream/waitForReconnect";
import { errorMessage } from "../../utils/errorMessage";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";

export function useWorkspaceSessionActivity({
  apiPort,
  workspaceTarget,
  setState,
}: {
  apiPort: number | null;
  workspaceTarget: GatewayWorkspaceRequestTarget | null;
  setState: SetAppState;
}): void {
  const observationState = useWorkspaceObservationState(nullableGatewayWorkspaceKey(workspaceTarget));

  useEffect(() => {
    if (apiPort === null || !workspaceTarget || observationState.paused) return;
    const workspaceId = gatewayWorkspaceKey(workspaceTarget);
    const controller = new AbortController();
    const unregisterObservation = registerWorkspaceObservation(workspaceId, controller);
    let cursor = 0;
    let cursorRecoveryAttempt = 0;
    let refreshPending = false;
    let refreshTimer: number | null = null;

    const scheduleSessionRefresh = () => {
      refreshPending = true;
      if (refreshTimer !== null) return;
      refreshTimer = window.setTimeout(() => {
        refreshTimer = null;
        if (!refreshPending || controller.signal.aborted) return;
        refreshPending = false;
        void refreshWorkspaceSessionList(apiPort, workspaceTarget, setState).catch(
          (error: unknown) => {
            // 卸载/中止后不得再写状态：定时器回调只在仍存活时才会走到这里，
            // 但刷新请求本身可能在卸载之后才失败。
            if (controller.signal.aborted) return;
            const message = errorMessage(error);
            setState((previous) => ({
              ...previous,
              status: `刷新会话摘要失败: ${message}`,
            }));
          },
        );
      }, 120);
    };

    const receive = (_event: SessionActivity, nextCursor: number) => {
      if (nextCursor <= cursor) return;
      cursor = nextCursor;
      cursorRecoveryAttempt = 0;
      scheduleSessionRefresh();
    };

    const readActivityCursor = async () => {
      const page = await listSessionActivity(apiPort, workspaceTarget, {
        limit: 1000,
      });
      const lastEvent = page.items[page.items.length - 1];
      return Number(page.next_cursor ?? lastEvent?.event_seq ?? 0);
    };

    const connect = async () => {
      try {
        cursor = await readActivityCursor();
        if (controller.signal.aborted) return;
      } catch (error: unknown) {
        if (!controller.signal.aborted) {
          setState((previous) => ({
            ...previous,
            status: `初始化会话活动游标失败: ${errorMessage(error)}`,
          }));
        }
        return;
      }

      while (!controller.signal.aborted) {
        try {
          await streamSessionActivity(apiPort, workspaceTarget, {
            after: cursor,
            signal: controller.signal,
            onEvent: receive,
            onDisconnected: (error) => {
              if (controller.signal.aborted) return;
              setState((previous) => ({
                ...previous,
                status: `会话活动流断开，正在由共享订阅恢复: ${errorMessage(error)}`,
              }));
            },
          });
          if (!controller.signal.aborted) {
            setState((previous) => ({
              ...previous,
              status: "会话活动流在服务端终止前意外结束",
            }));
          }
          return;
        } catch (error: unknown) {
          if (controller.signal.aborted) return;
          if (!(error instanceof SessionActivityCursorGoneError)) {
            setState((previous) => ({
              ...previous,
              status: `会话活动流已停止: ${errorMessage(error)}`,
            }));
            return;
          }
          if (cursorRecoveryAttempt >= SESSION_STREAM_MAX_RECONNECT_ATTEMPTS) {
            setState((previous) => ({
              ...previous,
              status: `会话活动游标连续 ${SESSION_STREAM_MAX_RECONNECT_ATTEMPTS} 次失效，已停止自动恢复: ${errorMessage(error)}`,
            }));
            return;
          }
          try {
            await refreshWorkspaceSessionList(apiPort, workspaceTarget, setState);
            cursor = await readActivityCursor();
          } catch (refreshError: unknown) {
            if (controller.signal.aborted) return;
            setState((previous) => ({
              ...previous,
              status: `活动游标失效且权威补读失败: ${errorMessage(refreshError)}`,
            }));
            return;
          }
          await waitForReconnect(
            controller.signal,
            sessionStreamReconnectDelay(cursorRecoveryAttempt),
          );
          if (controller.signal.aborted) return;
          cursorRecoveryAttempt += 1;
        }
      }
    };

    void connect();
    return () => {
      unregisterObservation();
      controller.abort();
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
    };
  }, [apiPort, workspaceTarget, observationState, setState]);
}
