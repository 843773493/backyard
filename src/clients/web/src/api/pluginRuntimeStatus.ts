import { sharedRealtimeSnapshot } from './stream/realtime.js';
import { gatewayRequestKey } from './workspaceIdentity.js';
import { defineRealtimeEvent } from '../../../../shared/realtime.js';
import { validatePluginRuntimeStatusDTO } from '../../../../shared/sseRuntimeValidators.js';
import { PluginRuntimeStatusDTO, type PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';

const observe = sharedRealtimeSnapshot<PluginRuntimeStatusDTO>();

export function watchPluginRuntimeStatus(target: PluginTarget, signal: AbortSignal,
  onSnapshot: (snapshot: PluginRuntimeStatusDTO) => void): Promise<void> {
  return observe(0, target, gatewayRequestKey(target), signal, onSnapshot, {
    path: '/api/gateway/service-plugins/status/events', method: 'POST', body: JSON.stringify(target),
  }, accept => ({
    snapshot: defineRealtimeEvent(value => {
      if (!validatePluginRuntimeStatusDTO(value)) {
        throw new Error('插件运行状态事件不符合公开合同：' + JSON.stringify(validatePluginRuntimeStatusDTO.errors));
      }
      const snapshot = PluginRuntimeStatusDTO.fromJSON(value);
      if (snapshot.plugins.some(slot => slot.gateway_id !== target.gateway_id)) {
        throw new Error('插件运行状态事件包含其它 Gateway 的实例');
      }
      return snapshot;
    }, accept),
  }));
}
