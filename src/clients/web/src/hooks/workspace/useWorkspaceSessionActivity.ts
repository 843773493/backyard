import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { useEffect } from "react";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "./workspaceObservationLifecycle";
import {
  SessionActivityCursorGoneError,
  streamSessionActivity,
} from "../../api/session/sessionActivity";
import type { Session } from "../../types/backend";
import type { SetAppState } from "../contentViewLoaderTypes";
import { refreshWorkspaceSessionList } from "../sessionEventStream/sessionRefresh";
import {
  SESSION_STREAM_MAX_RECONNECT_ATTEMPTS,
  sessionStreamReconnectDelay,
} from "../sessionEventStream/sessionEventStreamPolicy";
import { waitForReconnect } from "../sessionEventStream/waitForReconnect";
import { errorMessage } from "../../utils/errorMessage";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import { compareSessionMetadata } from "../../state/session/sessions";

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
  const gatewayId = workspaceTarget?.gateway_id;
  const workspaceUuid = workspaceTarget?.workspace_id;
  const connectionId = workspaceTarget?.gateway_connection_id;

  useEffect(() => {
    if (apiPort === null || !gatewayId || !workspaceUuid || observationState.paused) return;
    const target = { gateway_id: gatewayId, workspace_id: workspaceUuid, gateway_connection_id: connectionId };
    const workspaceId = gatewayWorkspaceKey(target);
    const controller = new AbortController();
    const unregisterObservation = registerWorkspaceObservation(workspaceId, controller);
    let cursor: number | undefined;
    let cursorRecoveryAttempt = 0;
    let recovering: Map<string, Session> | undefined;
    const apply = (updates: ReadonlyMap<string, Session>) => {
      if (!updates.size || controller.signal.aborted) return;
      setState(previous => {
        if (controller.signal.aborted) return previous;
        const update = (session: Session) => {
          const next = updates.get(session.session_id);
          return next && compareSessionMetadata(next, session) > 0 ? next : session;
        };
        const items = previous.sessionsByWorkspace.get(workspaceId) ?? [];
        const sessions = items.map(update).filter(session => !session.archived_at);
        const currentSession = previous.currentSession && previous.currentSessionWorkspaceId === workspaceId
          ? update(previous.currentSession) : previous.currentSession;
        if (currentSession === previous.currentSession && sessions.length === items.length
          && sessions.every((session, index) => session === items[index])) return previous;
        return { ...previous, currentSession, sessionsByWorkspace: new Map(previous.sessionsByWorkspace).set(workspaceId, sessions),
          sessions: previous.activeGatewayWorkspaceId === workspaceId ? sessions : previous.sessions };
      });
    };

    const connect = async () => {
      while (!controller.signal.aborted) {
        try {
          await streamSessionActivity(apiPort, target, {
            after: cursor,
            signal: controller.signal,
            onReady: (head) => {
              cursor = head;
              if (!cursorRecoveryAttempt || recovering) return;
              // 先接上新水位，再补快照，补读期间到达的更新在快照之后合并。
              const updates = recovering = new Map();
              void refreshWorkspaceSessionList(apiPort, target, setState, { force: true, signal: controller.signal })
                .then(() => { if (recovering === updates) apply(updates); })
                .catch((error: unknown) => {
                  if (controller.signal.aborted || recovering !== updates) return;
                  apply(updates);
                  setState(previous => ({ ...previous, status: `活动游标失效且权威补读失败: ${errorMessage(error)}` }));
                })
                .finally(() => { if (recovering === updates) recovering = undefined; });
            },
            onEvent: (event, nextCursor) => {
              if (cursor !== undefined && nextCursor <= cursor) return;
              cursor = nextCursor;
              cursorRecoveryAttempt = 0;
              const session = event.session;
              if (!session || session.session_id !== event.session_id || session.workspace_id !== workspaceUuid) return;
              if (recovering) recovering.set(session.session_id, session);
              else apply(new Map([[session.session_id, session]]));
            },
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
          cursor = undefined;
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
    };
  }, [apiPort, gatewayId, workspaceUuid, connectionId, observationState, setState]);
}
