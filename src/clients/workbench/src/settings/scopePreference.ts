import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { gatewayRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { managementGateway, type ManagementTarget } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import type { SettingsScope } from './categories.js';

type Route = Pick<ManagementTarget, 'gateway_id' | 'gateway_connection_id'>;
type Selection = { scope: SettingsScope; workspaceId?: string };

function key(target?: Route) {
  return 'backyard.settings.selection:' + JSON.stringify([workspaceContext.getSnapshot().gatewayId, target && gatewayRequestKey(target)]);
}

export function preferredSettingsTarget(storage: IStorageService): ManagementTarget {
  const route = storage.getObject<Route>(key(), StorageScope.PROFILE);
  return managementGateway('settings', undefined, route);
}

export function preferredScope(storage: IStorageService, target: Route, entities = false): Selection | undefined {
  const selection = storage.getObject<Selection>(key(target), StorageScope.PROFILE);
  if (!selection || entities && selection.scope === 'gateway') return;
  if (selection.scope === 'workspace' && !workspaceContext.getSnapshot().workspaces.some(item =>
    item.gateway_id === target.gateway_id && item.workspace_id === selection.workspaceId)) return;
  return selection;
}

/** 只记录用户明确选取的展示范围，精确来源跳转和草稿恢复都不改写偏好。 */
export function rememberScope(storage: IStorageService, target: Route, scope: SettingsScope, workspaceId?: string) {
  const { gateway_id, gateway_connection_id } = target;
  storage.store(key(), { gateway_id, gateway_connection_id }, StorageScope.PROFILE, StorageTarget.MACHINE);
  storage.store(key(target), { scope, workspaceId: scope === 'workspace' ? workspaceId : undefined }, StorageScope.PROFILE, StorageTarget.MACHINE);
}
