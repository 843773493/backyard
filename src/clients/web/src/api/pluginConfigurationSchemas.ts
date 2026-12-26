import { sharedRealtimeSnapshot } from './stream/realtime.js';
import { gatewayRequestKey, workspaceRequestKey } from './workspaceIdentity.js';
import { defineRealtimeEvent } from '../../../../shared/realtime.js';
import { validatePluginConfigurationSchemasDTO } from '../../../../shared/sseRuntimeValidators.js';
import { PluginConfigurationSchemasDTO, type PluginConfigurationSchemasRequest } from '@backyard/protocol/json/gateway/v2/service_plugin';

const observe = sharedRealtimeSnapshot<PluginConfigurationSchemasDTO>();

/** 只观察目标安装声明，完整快照由原安装 owner 提供，不启动插件。 */
export function watchPluginConfigurationSchemas(target: PluginConfigurationSchemasRequest, signal: AbortSignal,
  onSnapshot: (snapshot: PluginConfigurationSchemasDTO) => void): Promise<void> {
  const key = target.workspace_id ? workspaceRequestKey({ ...target, workspace_id: target.workspace_id })
    : 'gateway:' + gatewayRequestKey(target);
  return observe(0, target, key, signal, onSnapshot, {
    path: '/api/gateway/service-plugins/configuration-schemas/events', method: 'POST', body: JSON.stringify(target),
  }, accept => ({
    snapshot: defineRealtimeEvent(value => {
      if (!validatePluginConfigurationSchemasDTO(value)) throw new Error('配置声明事件不符合公开合同：' + JSON.stringify(validatePluginConfigurationSchemasDTO.errors));
      const snapshot = PluginConfigurationSchemasDTO.fromJSON(value);
      if (snapshot.gateway_id !== target.gateway_id || snapshot.workspace_id !== target.workspace_id) {
        throw new Error('配置声明事件不属于原目标');
      }
      return snapshot;
    }, accept),
  }));
}
