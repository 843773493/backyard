import { consumeRealtimeSubscription } from './stream/realtime.js';
import { defineRealtimeEvent } from '../../../../shared/realtime.js';
import { validatePluginInventoryResultDTO } from '../../../../shared/sseRuntimeValidators.js';
import { PluginInventoryResultDTO, type PluginTarget } from '../types/protocol_generated/backyard/gateway/v2/service_plugin.js';

/** 安装 owner 发布完整库存，重连沿同一订阅取得最新快照。 */
export async function watchPluginInventory(target: PluginTarget, signal: AbortSignal,
  onSnapshot: (inventory: PluginInventoryResultDTO) => void): Promise<void> {
  await consumeRealtimeSubscription(0, () => ({ path: '/api/gateway/service-plugins/inventory/events',
    method: 'POST', body: JSON.stringify(target),
  }), { signal, events: {
    snapshot: defineRealtimeEvent(data => {
      if (!validatePluginInventoryResultDTO(data)) throw new Error('插件库存事件不符合公开合同：' + JSON.stringify(validatePluginInventoryResultDTO.errors));
      return PluginInventoryResultDTO.fromJSON(data);
    }, onSnapshot),
  } });
  if (!signal.aborted) throw new Error('插件库存连接已结束，请重新连接');
}
