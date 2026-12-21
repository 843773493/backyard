import { consumeRealtimeSubscription } from './stream/realtime.js';
import {  defineRealtimeEvent } from "../../../../shared/realtime.js";
import { validatePluginRuntimeStatusDTO } from '../../../../shared/sseRuntimeValidators.js';
import { PluginRuntimeStatusDTO, type PluginTarget } from '../types/protocol_generated/backyard/gateway/v2/service_plugin.js';

/** 观察目标 Gateway 的完整运行状态快照；订阅取消即释放该逻辑订阅。 */
export async function watchPluginRuntimeStatus(target: PluginTarget, signal: AbortSignal,
  onSnapshot: (snapshot: PluginRuntimeStatusDTO) => void): Promise<void> {
  await consumeRealtimeSubscription(0, () => ({ path: '/api/gateway/service-plugins/status/events',
    method: 'POST', body: JSON.stringify(target),
  }), { signal, events: {
    snapshot: defineRealtimeEvent((data, frame) => {
      const value = data;
      if (!validatePluginRuntimeStatusDTO(value)) {
        throw new Error('插件运行状态事件不符合公开合同：' + JSON.stringify(validatePluginRuntimeStatusDTO.errors));
      }
      return PluginRuntimeStatusDTO.fromJSON(value);
    }, snapshot => {
      if (snapshot.plugins.some(slot => slot.gateway_id !== target.gateway_id)) {
        throw new Error('插件运行状态事件包含其它 Gateway 的实例');
      }
      onSnapshot(snapshot);
    }),
  } });
  if (!signal.aborted) throw new Error('插件运行状态连接已结束，请重新打开管理视图');
}
