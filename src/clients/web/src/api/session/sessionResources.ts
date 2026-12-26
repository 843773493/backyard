import type {
  APIResponse,
  SessionResourceAction,
  SessionResourceControlResult,
  SessionResourceKind,
  SessionResourceList,
} from "../../types/backend";
import { defineRealtimeEvent } from "../../../../../shared/realtime.js";
import { validateResourceChanges } from "../../../../../shared/sseRuntime.js";
import { workspaceRequestTargetFromKey } from "../workspaceIdentity";
import { consumeRealtimeSubscription } from "../stream/realtime";
import { sharedObservation } from "../stream/sharedObservation";
import { requestJson, unwrapApiData, workspaceHeader } from "../http";

async function readResources(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  resourceIds?: ReadonlySet<string>,
  signal?: AbortSignal,
): Promise<SessionResourceList> {
  const query = new URLSearchParams();
  for (const id of resourceIds ?? []) query.append("resource_id", id);
  const data = await requestJson<APIResponse<SessionResourceList>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/resources${query.size ? `?${query}` : ""}`,
    { headers: workspaceHeader(workspaceId), signal },
  );
  return unwrapApiData(data);
}

export async function controlSessionResource(
  port: number,
  sessionId: string,
  kind: SessionResourceKind,
  resourceId: string,
  action: SessionResourceAction,
  workspaceId?: string | null,
): Promise<SessionResourceControlResult> {
  const data = await requestJson<APIResponse<SessionResourceControlResult>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/resources/${encodeURIComponent(kind)}/${encodeURIComponent(resourceId)}/control`,
    {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ action }),
    },
  );
  const result = unwrapApiData(data);
  // 不能在之后的局部通知中用控制前的其它项拼出整份快照。
  const state = observe.activeState(resourceKey(port, workspaceId, sessionId));
  if (state?.current) state.current = state.baseline = undefined;
  return result;
}

function resourceKey(port: number, workspace: string | null | undefined, sessionId: string) {
  return JSON.stringify([port, workspace, sessionId]);
}

export function getSessionResources(port: number, sessionId: string, workspace?: string | null) {
  const state = observe.activeState(resourceKey(port, workspace, sessionId));
  const read = readResources(port, sessionId, workspace);
  if (state?.reload) void remember(state, read);
  return read;
}

type ResourceRead = Promise<SessionResourceList>;
type ResourceListener = (read: ResourceRead, connection: AbortSignal) => void;
type ResourceObservation = {
  current?: ResourceRead;
  baseline?: SessionResourceList;
  connection?: AbortSignal;
  reload?: () => void;
};

async function remember(state: ResourceObservation, read: ResourceRead) {
  state.current = read;
  state.baseline = undefined;
  try {
    const result = await read;
    if (state.current === read) state.baseline = result;
  } catch {
    // 各视图沿原读取入口报告失败，下一次补全基线。
  }
}

const observe = sharedObservation<ResourceListener, ResourceObservation>(
  () => ({}), (state, receive) => {
    if (!state.connection || state.connection.aborted) return;
    if (state.current) receive(state.current, state.connection);
    else state.reload?.();
  },
);

/** 仅在同路由仍有视图观察期间复用会话清单。Thread 关联在视图内筛选。 */
export function observeSessionResources(port: number, workspace: string, sessionId: string, signal: AbortSignal,
  receive: ResourceListener): Promise<void> {
  const key = resourceKey(port, workspace, sessionId);
  const target = workspaceRequestTargetFromKey(workspace);
  return observe(key, receive, signal, (lifetime, state, notify) => {
    let pending: Set<string> | null | undefined;
    let reader: AbortSignal | undefined;
    const changed = async (ids: string[] | null) => {
      if (!ids) pending = null;
      else if (pending !== null) {
        pending ??= new Set();
        for (const id of ids) pending.add(id);
        if (pending.size > 128) pending = null;
      }
      const connection = state.connection;
      if (!connection || reader === connection) return;
      reader = connection;
      while (pending !== undefined && !connection.aborted) {
        const previous = state.baseline;
        const selection = previous && pending?.size ? pending : undefined;
        pending = undefined;
        const read = readResources(port, sessionId, workspace, selection, connection).then(result => {
          connection.throwIfAborted();
          if (!selection || !previous) return result;
          const items = previous.items.filter(item => item.kind === "background_task" || !selection.has(item.resource_id));
          return { ...result, items: items.concat(result.items).sort((a, b) => b.created_at.localeCompare(a.created_at)) };
        });
        // 在读取开始时登记，使控制回执可立即作废更早的读取。
        const updated = remember(state, read);
        notify(listener => listener(read, connection));
        await updated;
      }
      if (reader === connection) reader = undefined;
    };
    return consumeRealtimeSubscription(port, () => ({
      path: `/api/v1/sessions/${encodeURIComponent(sessionId)}/resources/events`, headers: workspaceHeader(target),
    }), {
      signal: lifetime,
      onDisconnected: () => { state.current = state.connection = state.reload = state.baseline = pending = undefined; },
      events: { resources_changed: defineRealtimeEvent(data => validateResourceChanges(data), (ids, _, connection) => {
        state.connection = connection;
        state.reload ??= () => { void changed(null); };
        void changed(ids);
      }) },
    });
  }, { port, target });
}
