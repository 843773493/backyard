import { defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { sharedObservation } from "./stream/sharedObservation";
import { consumeRealtimeSubscription } from "./stream/realtime";
import type { ProviderUsageDTO } from '@backyard/protocol/json/gateway/v2/provider_usage';
import type { ProviderUsageDetailsDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { APIResponse } from '../types/backend';
import { gatewayWorkspaceRequestHeaders, requestJson, unwrapApiData } from './http';
import { gatewayRequestKey, type GatewayRequestTarget, type GatewayWorkspaceRequestTarget } from './workspaceIdentity';

export interface UsageFilter {
  start_day: string;
  end_day: string;
  workspace_id?: string;
  provider_source?: string;
  provider_id?: string;
  model?: string;
  purpose?: string;
  credential_ref?: string;
  credential_version?: string;
}

function usageQuery(filter: UsageFilter) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filter)) {
    // 空引用表示未区分的凭据，省略才是全部。
    if (value !== undefined) query.set(key, value);
  }
  return query;
}

export async function readProviderUsage(target: GatewayRequestTarget, filter: UsageFilter, preview: boolean, signal: AbortSignal) {
  const query = usageQuery(filter);
  if (preview) query.set('preview', 'true');
  if (target.gateway_connection_id) query.set('gateway_connection_id', target.gateway_connection_id);
  const data = unwrapApiData(await requestJson<APIResponse<ProviderUsageDTO>>(0, '/api/gateway/provider-usage?' + query, {
    headers: { 'X-Backyard-Target-Gateway-Id': target.gateway_id }, target, cache: 'no-store', signal,
  }));
  if (data.gateway_id !== target.gateway_id) throw new Error('使用统计回执不属于原 Gateway');
  return data;
}

export async function readUsageDetails(target: GatewayWorkspaceRequestTarget, filter: UsageFilter, signal: AbortSignal, cursor?: string) {
  if (filter.workspace_id !== target.workspace_id) throw new Error('请求明细与选定工作区不一致');
  const query = usageQuery(filter);
  query.delete('workspace_id');
  if (cursor) query.set('cursor', cursor);
  return unwrapApiData(await requestJson<APIResponse<ProviderUsageDetailsDTO>>(0, '/api/v1/provider-usage/details?' + query, {
    headers: gatewayWorkspaceRequestHeaders(target), cache: 'no-store', signal,
  }));
}

type UsageListener = (revision?: string) => void;
const observe = sharedObservation<UsageListener, { revision?: string }>(
  () => ({}), (state, listener) => listener(state.revision),
);

/** 首帧和重连帧给出已提交的修订，多个同路由视图只需一条观察。 */
export function watchProviderUsage(target: GatewayRequestTarget, signal: AbortSignal, listener: UsageListener) {
  const key = gatewayRequestKey(target);
  const query = new URLSearchParams();
  if (target.gateway_connection_id) query.set('gateway_connection_id', target.gateway_connection_id);
  return observe(key, listener, signal, (sourceSignal, state, notify) => {
    const publish = (revision?: string) => {
      state.revision = revision;
      notify(receive => receive(revision));
    };
    return consumeRealtimeSubscription(0, () => ({
      path: '/api/gateway/provider-usage/events' + (query.size ? '?' + query : ''),
      headers: { 'X-Backyard-Target-Gateway-Id': target.gateway_id },
    }), {
      target, signal: sourceSignal, onDisconnected: () => publish(),
      events: { provider_usage_changed: defineRealtimeEvent(data => {
        if (!data || typeof data !== 'object' || !('gateway_id' in data) || data.gateway_id !== target.gateway_id ||
            !('revision' in data) || typeof data.revision !== 'string' || !data.revision) throw new RealtimeProtocolError('使用统计修订无效');
        return data.revision;
      }, publish) },
    });
  });
}
