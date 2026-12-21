import { consumeRealtimeSubscription } from '../../../../web/src/api/stream/realtime.js';
import { defineRealtimeEvent } from '../../../../../shared/realtime.js';
import type { PluginTarget } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';

interface Source {
  target: PluginTarget;
  workspaceId?: string;
  packageId: string;
  pluginId: string;
  serviceId: string;
  observationId: string;
  query?: Readonly<Record<string, string>>;
}

type Snapshot =
  | { state: 'waiting' }
  | { state: 'ready'; value: unknown }
  | { state: 'error'; error: unknown };
type Listener = (snapshot: Snapshot) => void;
interface Observation {
  snapshot: Snapshot;
  listeners: Set<Listener>;
  stop: AbortController;
}

const observations = new Map<string, Observation>();

/** 同一页面内的同一来源和授权范围共用一个逻辑订阅。 */
export function observePluginService(source: Source, listener: Listener): () => void {
  const path = '/api/gateway/service-plugins/' + [source.packageId, source.pluginId, 'services', source.serviceId,
    'observations', source.observationId, 'events'].map(encodeURIComponent).join('/');
  const parameters = new URLSearchParams(source.query);
  if (source.workspaceId) parameters.set('workspace_id', source.workspaceId);
  parameters.sort();
  const requestPath = parameters.size ? path + '?' + parameters : path;
  const key = JSON.stringify([source.target.gateway_id, source.target.gateway_connection_id, requestPath]);
  let observation = observations.get(key);
  if (!observation) {
    const state: Observation = { snapshot: { state: 'waiting' }, listeners: new Set(), stop: new AbortController() };
    observations.set(key, state);
    observation = state;
    const headers: Record<string, string> = { 'X-Backyard-Target-Gateway-Id': source.target.gateway_id };
    if (source.target.gateway_connection_id) headers['X-Backyard-Gateway-Connection-Id'] = source.target.gateway_connection_id;
    if (source.workspaceId) headers['X-Backyard-Workspace-Id'] = source.workspaceId;
    const publish = (snapshot: Snapshot) => {
      if (state.stop.signal.aborted) return;
      state.snapshot = snapshot;
      for (const notify of state.listeners) notify(snapshot);
    };
    const value = defineRealtimeEvent(data => data, value => publish({ state: 'ready', value }));
    void consumeRealtimeSubscription(0, () => ({ path: requestPath, headers }), {
      signal: state.stop.signal,
      onDisconnected: () => publish({ state: 'waiting' }),
      events: { snapshot: value, changed: value },
    }).catch(error => publish({ state: 'error', error }));
  }
  const current = observation;
  current.listeners.add(listener);
  listener(current.snapshot);
  return () => {
    if (current.listeners.delete(listener) && !current.listeners.size) {
      observations.delete(key);
      current.stop.abort();
    }
  };
}
