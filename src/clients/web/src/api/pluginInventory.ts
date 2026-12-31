import { sharedRealtimeSnapshot } from './stream/realtime.js';
import { gatewayRequestKey } from './workspaceIdentity.js';
import { defineRealtimeEvent } from '../../../../shared/realtime.js';
import { validatePluginInventoryResultDTO } from '../../../../shared/sseRuntimeValidators.js';
import { PluginInventoryResultDTO, type PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';

const observe = sharedRealtimeSnapshot<PluginInventoryResultDTO>();

/** 安装 owner 发布完整库存，重连沿同一订阅取得最新快照。 */
export function watchPluginInventory(target: PluginTarget, signal: AbortSignal,
  onSnapshot: (inventory: PluginInventoryResultDTO) => void, disconnected?: () => void): Promise<void> {
  return observe(0, target, gatewayRequestKey(target), signal, onSnapshot, {
    path: '/api/gateway/service-plugins/inventory/events', method: 'POST', body: JSON.stringify(target),
  }, accept => ({
    snapshot: defineRealtimeEvent(data => {
      if (!validatePluginInventoryResultDTO(data)) throw new Error('插件库存事件不符合公开合同：' + JSON.stringify(validatePluginInventoryResultDTO.errors));
      return PluginInventoryResultDTO.fromJSON(data);
    }, accept),
  }), disconnected);
}
