import { watchConfigChanges, type ConfigChange } from "./configSources";
import { getApiBaseUrl, HttpRequestError } from "./http";
import { sharedObservation } from "./stream/sharedObservation";
import { listAgents, listModelPlans } from "./workspace";
import { workspaceRequestKey, workspaceRequestTargetFromKey, type GatewayWorkspaceRequestTarget, type WorkspaceRequestSelection } from "./workspaceIdentity";
import type { Agent, ModelPlans } from "../types/backend";

type Snapshot<T> = { value?: T; error?: unknown; loading: boolean };
type Directory<T> = {
  snapshot: Snapshot<T>;
  refresh?: (invalidate?: boolean) => Promise<void>;
  revision: number;
  publish?: (snapshot: Snapshot<T>) => void;
};
const directoryKey = (port: number, target: GatewayWorkspaceRequestTarget) =>
  JSON.stringify([getApiBaseUrl(port), workspaceRequestKey(target)]);

/** 仅订阅期间持有目录。React 可以在提交前创建多个句柄，或直接放弃这次渲染。 */
function workspaceDirectory<T>(
  load: (port: number, target: GatewayWorkspaceRequestTarget, signal: AbortSignal) => Promise<T>,
  affects: (change: ConfigChange) => boolean,
  version?: (value: T) => number,
) {
  const empty: Snapshot<T> = { loading: true };
  const observe = sharedObservation<() => void, Directory<T>>(
    () => ({ snapshot: empty, revision: 0 }), () => {},
  );
  function forWorkspace(port: number, selection: WorkspaceRequestSelection) {
    const target = typeof selection === "string" ? workspaceRequestTargetFromKey(selection) : { ...selection };
    const key = directoryKey(port, target);
    const current = () => observe.activeState(key);
    let terminal: Snapshot<T> | undefined;

    function subscribe(listener: () => void) {
      const subscription = new AbortController();
      terminal = undefined;
      const receive = () => {
        try { listener(); }
        catch (error) { subscription.abort(); queueMicrotask(() => { throw error; }); }
      };
      void observe(key, receive, subscription.signal, async (signal, state, notify) => {
        let ready = false;
        let required = 0;
        let reading: Promise<void> | undefined;
        const publish = state.publish = (snapshot: Snapshot<T>) => {
          if (signal.aborted) return;
          state.snapshot = snapshot;
          notify(receive => receive());
        };
        const refresh = state.refresh = (invalidate = false): Promise<void> => {
          if (invalidate) state.revision++;
          if (!ready || reading || signal.aborted) return reading ?? Promise.resolve();
          const revision = state.revision;
          reading = load(port, target, signal).then(value => {
            if (revision !== state.revision) return;
            if (version && version(value) < required) throw new Error("模型方案目录早于已生效配置");
            if (version) required = version(value);
            publish({ value, loading: false });
          }).catch(error => {
            if (revision === state.revision) publish({ error, loading: false });
          }).finally(() => {
            reading = undefined;
            if (revision !== state.revision && state.snapshot.loading) void refresh();
          });
          if (!state.snapshot.loading) publish({ value: state.snapshot.value, loading: true });
          return reading;
        };
        try {
          await watchConfigChanges(target, signal, event => {
            ready = true;
            if (event && !affects(event)) return;
            if (version && event?.active_revision != null) {
              if (event.active_revision <= required) return;
              required = event.active_revision;
            }
            void refresh(true);
          }, () => { ready = false; state.revision++; publish(empty); });
        } catch (error) {
          // 只有配置管理被拒绝时，仍由各目录自己的读取入口判定权限。
          if (!(error instanceof HttpRequestError && error.status === 403)) throw error;
          ready = true;
          void refresh(true);
          if (!signal.aborted) await new Promise<void>(resolve => signal.addEventListener("abort", () => resolve(), { once: true }));
        }
      }, { port, target }).catch(error => {
        if (subscription.signal.aborted) return;
        terminal = { error, loading: false };
        receive();
      });
      return () => subscription.abort();
    }

    async function mutate(action: () => Promise<T>) {
      const state = current();
      const revision = state?.revision;
      try {
        const value = await action();
        if (state && current() === state && revision === state.revision) {
          state.revision++;
          state.publish?.({ value, loading: false });
        }
      } catch (error) {
        if (state && current() === state) await state.refresh?.(true);
        throw error;
      }
    }
    return { subscribe, getSnapshot: () => terminal ?? current()?.snapshot ?? empty,
      refresh: async () => current()?.refresh?.(), mutate };
  }
  return { forWorkspace, peekLoaded(port: number, target: GatewayWorkspaceRequestTarget) {
    const snapshot = observe.activeState(directoryKey(port, target))?.snapshot;
    return snapshot && !snapshot.loading ? snapshot.value : undefined;
  } };
}

export const AgentDirectory = workspaceDirectory<Agent[]>(listAgents, event =>
  event.source === "session-defaults" || (event.result === "applied" &&
    (!event.applied_paths.length || event.applied_paths.some(path => /^\/(agents|default_agent|llm)(\/|$)/.test(path)))));

export const ModelPlanDirectory = workspaceDirectory<ModelPlans>(
  (port, target, signal) => listModelPlans(port, target, false, signal),
  event => event.source !== "session-defaults" && event.result === "applied" && (event.applied_paths.length
    ? event.applied_paths.some(path => /^\/llm(?:$|\/(?:model_plans|providers)(?:\/|$))/.test(path)) : event.active_revision != null),
  plans => plans.active_revision,
);
