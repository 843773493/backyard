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
const observers = new Map<string, { listeners: Set<ActivityListener>; close: () => void; active: Map<string, ActiveThreadActivity> }>();

/** 同一入口路由的会话目录、未读和运行投影共用原活动游标。 */
export function observeWorkspaceSessionActivity(
  port: number, target: GatewayWorkspaceRequestTarget, listener: ActivityListener,
): () => void {
  const key = JSON.stringify([port, workspaceRequestKey(target)]);
  const existing = observers.get(key);
  const add = (observation: NonNullable<typeof existing>) => {
    observation.listeners.add(listener);
    for (const thread of observation.active.values()) listener.activeThread?.(thread);
    return () => {
      observation.listeners.delete(listener);
      if (!observation.listeners.size) observation.close();
    };
  };
  if (existing) return add(existing);
  const listeners = new Set<ActivityListener>();
  const controller = new AbortController();
  const unregister = registerWorkspaceObservation(gatewayWorkspaceKey(target), controller);
  const close = () => controller.abort();
  controller.signal.addEventListener("abort", () => {
    if (observers.get(key)?.listeners === listeners) observers.delete(key);
    unregister();
  }, { once: true });
  const active = new Map<string, ActiveThreadActivity>();
  const observation = { listeners, close, active };
  if (!controller.signal.aborted) observers.set(key, observation);
  let cursor: number | undefined;
  let failures = 0;
  const publishStatus = (message: string) => {
    if (!controller.signal.aborted) for (const consumer of listeners) consumer.status(message);
  };
  const connect = async () => {
    while (!controller.signal.aborted) {
      try {
        await streamSessionActivity(port, target, {
          after: cursor, signal: controller.signal,
          onReady: (head, running) => {
            cursor = head;
            active.clear();
            if (failures && !controller.signal.aborted) for (const consumer of listeners) consumer.reset();
            if (controller.signal.aborted) return;
            for (const thread of running) {
              active.set(thread.thread_id, thread);
              for (const consumer of listeners) consumer.activeThread?.(thread);
            }
          },
          onEvent: (event, nextCursor) => {
            if (controller.signal.aborted || cursor !== undefined && nextCursor <= cursor) return;
            cursor = nextCursor;
            failures = 0;
            if (event.thread_id && event.job_id) {
              if (event.status === "running") active.set(event.thread_id, {
                session_id: event.session_id, thread_id: event.thread_id, job_id: event.job_id,
              });
              else if (active.get(event.thread_id)?.job_id === event.job_id) active.delete(event.thread_id);
            }
            for (const consumer of listeners) consumer.event(event);
          },
          onDisconnected: error => publishStatus(`会话活动流断开，正在由共享订阅恢复: ${errorMessage(error)}`),
        });
        publishStatus("会话活动流在服务端终止前意外结束");
        return;
      } catch (cause) {
        if (controller.signal.aborted) return;
        if (!(cause instanceof SessionActivityCursorGoneError)) {
          publishStatus(`会话活动流已停止: ${errorMessage(cause)}`);
          return;
        }
        if (failures >= SESSION_STREAM_MAX_RECONNECT_ATTEMPTS) {
          publishStatus(`会话活动游标连续 ${SESSION_STREAM_MAX_RECONNECT_ATTEMPTS} 次失效，已停止自动恢复`);
          return;
        }
        cursor = undefined;
        await waitForReconnect(controller.signal, sessionStreamReconnectDelay(failures++));
      }
    }
  };

  const release = add(observation);
  void connect();
  return release;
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
