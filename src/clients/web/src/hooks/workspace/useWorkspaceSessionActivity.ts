import { sharedObservation } from "../../api/stream/sharedObservation";
import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey, workspaceRequestKey } from "../../api/workspaceIdentity";
import { useEffect } from "react";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "./workspaceObservationLifecycle";
import {
  SessionActivityCursorGoneError,
  streamSessionActivity,
  type ActiveThreadActivity,
} from "../../api/session/sessionActivity";
import type { Session, SessionActivity } from "../../types/backend";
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

type ActivityListener = {
  event: (event: SessionActivity & { session?: Session | null }) => void;
  activeThread?: (thread: ActiveThreadActivity) => void;
  reset: () => void;
  status: (message: string) => void;
};
const observeActivity = sharedObservation<ActivityListener, Map<string, ActiveThreadActivity>>(
  () => new Map(), (active, listener) => {
    for (const thread of active.values()) listener.activeThread?.(thread);
  },
);

/** 同一入口路由的会话目录、未读和运行投影共用原活动游标。 */
export function observeWorkspaceSessionActivity(
  port: number, target: GatewayWorkspaceRequestTarget, listener: ActivityListener,
): () => void {
  const key = JSON.stringify([port, workspaceRequestKey(target)]);
  const controller = new AbortController();
  const unregister = registerWorkspaceObservation(gatewayWorkspaceKey(target), controller);
  void observeActivity(key, listener, controller.signal, async (signal, active, notify) => {
    let failures = 0;
    while (!signal.aborted) {
      try {
        await streamSessionActivity(port, target, {
          signal,
          onReady: (_, running) => {
            active.clear();
            if (failures) notify(consumer => consumer.reset());
            for (const thread of running) {
              active.set(thread.thread_id, thread);
              notify(consumer => consumer.activeThread?.(thread));
            }
          },
          onEvent: event => {
            failures = 0;
            if (event.thread_id && event.job_id) {
              if (event.status === "running") active.set(event.thread_id, {
                session_id: event.session_id, thread_id: event.thread_id, job_id: event.job_id,
              });
              else if (active.get(event.thread_id)?.job_id === event.job_id) active.delete(event.thread_id);
            }
            notify(consumer => consumer.event(event));
          },
          onDisconnected: error => notify(consumer => consumer.status(`会话活动流断开，正在由共享订阅恢复: ${errorMessage(error)}`)),
        });
        if (!signal.aborted) throw new Error("会话活动流在服务端终止前意外结束");
        return;
      } catch (cause) {
        if (signal.aborted) return;
        if (!(cause instanceof SessionActivityCursorGoneError)) throw cause;
        // 仅游标过期才重取完整基线。普通断线由原传输入口按游标继续。
        active.clear();
        if (failures >= SESSION_STREAM_MAX_RECONNECT_ATTEMPTS) {
          throw new Error(`会话活动游标连续 ${SESSION_STREAM_MAX_RECONNECT_ATTEMPTS} 次失效，已停止自动恢复`, { cause });
        }
        await waitForReconnect(signal, sessionStreamReconnectDelay(failures++));
      }
    }
  }, { port, target }).catch(cause => {
    if (!controller.signal.aborted) listener.status(`会话活动流已停止: ${errorMessage(cause)}`);
  }).finally(unregister);
  return () => controller.abort();
}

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

    const release = observeWorkspaceSessionActivity(apiPort, target, {
      reset() {
        if (recovering) return;
        // 先接上新水位，补读期间到达的元数据随后合并。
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
      event(event) {
        const session = event.session;
        if (!session || session.session_id !== event.session_id || session.workspace_id !== workspaceUuid) return;
        if (recovering) recovering.set(session.session_id, session);
        else apply(new Map([[session.session_id, session]]));
      },
      status: message => setState(previous => ({ ...previous, status: message })),
    });
    return () => {
      release();
      controller.abort();
    };
  }, [apiPort, gatewayId, workspaceUuid, connectionId, observationState, setState]);
}
