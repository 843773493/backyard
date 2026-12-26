import { sharedObservation } from '../../../../web/src/api/stream/sharedObservation.js';
import { gatewayRequestKey } from '../../../../web/src/api/workspaceIdentity.js';
import { consumeRealtimeSubscription } from '../../../../web/src/api/stream/realtime.js';
import { defineRealtimeEvent } from '../../../../../shared/realtime.js';
import type { PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';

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
const observe = sharedObservation<Listener, { snapshot: Snapshot }>(
  () => ({ snapshot: { state: 'waiting' } }), (state, receive) => receive(state.snapshot),
);

/** 同一页面内的同一来源和授权范围共用一个逻辑订阅。 */
export function observePluginService(source: Source, listener: Listener): () => void {
  const path = '/api/gateway/service-plugins/' + [source.packageId, source.pluginId, 'services', source.serviceId,
    'observations', source.observationId, 'events'].map(encodeURIComponent).join('/');
  const parameters = new URLSearchParams(source.query);
  if (source.workspaceId) parameters.set('workspace_id', source.workspaceId);
  parameters.sort();
  const requestPath = parameters.size ? path + '?' + parameters : path;
  const key = JSON.stringify([gatewayRequestKey(source.target), requestPath]);
  const view = new AbortController();
  void observe(key, listener, view.signal, (signal, state, notify) => {
    const headers: Record<string, string> = { 'X-Backyard-Target-Gateway-Id': source.target.gateway_id };
    if (source.target.gateway_connection_id) headers['X-Backyard-Gateway-Connection-Id'] = source.target.gateway_connection_id;
    if (source.workspaceId) headers['X-Backyard-Workspace-Id'] = source.workspaceId;
    const publish = (snapshot: Snapshot) => {
      state.snapshot = snapshot;
      notify(receive => receive(snapshot));
    };
    const value = defineRealtimeEvent(data => data, value => publish({ state: 'ready', value }));
    publish({ state: 'waiting' });
    return consumeRealtimeSubscription(0, () => ({ path: requestPath, headers }), {
      signal, target: source.target,
      onDisconnected: () => publish({ state: 'waiting' }),
      events: { snapshot: value, changed: value },
    });
  }, { port: 0, target: source.target }).catch(error => { if (!view.signal.aborted) listener({ state: 'error', error }); });
  return () => view.abort();
}
