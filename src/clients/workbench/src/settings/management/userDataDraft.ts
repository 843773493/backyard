import type { GatewayManagementTargetDTO } from '@backyard/protocol/json/gateway/v2/public';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionValue } from '../../../../web/src/components/settings/configurationDefinition.js';

export const categories = ['memory', 'skills', 'instructions'] as const;

export function readUserData(overrides: unknown, inherited: unknown, effective: unknown) {
  if (definitionValue(overrides, ['source']) !== undefined) throw new Error(t('settings.userData.obsoleteSource'));
  const field = (...path: string[]) => {
    const value = definitionValue(overrides, path);
    const parent = definitionValue(inherited, path);
    // 显式父链可跳过内置层。此时默认值只取配置服务的投影。
    return { value: value === undefined ? parent ?? definitionValue(effective, path) : value,
      overridden: value !== undefined && parent !== undefined };
  };
  // 来源整体替换。手写 JSONC 省略连接时，不能补入父来源的连接。
  const selection = field('shared_source');
  const gateway_id = definitionValue(selection.value, ['gateway_id']);
  const connection_id = definitionValue(selection.value, ['connection_id']) ?? null;
  if (gateway_id !== null && typeof gateway_id !== 'string' || connection_id !== null && (typeof connection_id !== 'string' || !gateway_id)) {
    throw new Error(t('settings.userData.invalidDraft'));
  }
  const switches = categories.map(category => {
    const { value, overridden } = field(category, 'enabled');
    if (typeof value !== 'boolean') throw new Error(t('settings.userData.invalidDraft'));
    return { category, enabled: value, overridden };
  });
  return { selection: { gateway_id, connection_id }, overridden: selection.overridden, switches };
}

type Remote = Pick<GatewayManagementTargetDTO, 'name' | 'gateway_connection_id' | 'gateway_id'>;

export function remoteLabel(item: Remote, remotes: readonly Remote[]): string {
  const matches = remotes.filter(other => other.name === item.name);
  if (matches.length === 1 && item.name !== t('settings.userData.local')) return item.name;
  // 窄菜单会截断名称尾部，优先展示能区分同名连接的短标识。
  const suffix = (remote: Remote) => (remote.gateway_connection_id ?? remote.gateway_id).slice(-8);
  const short = suffix(item);
  const collision = matches.some(other => other !== item && suffix(other) === short);
  return (collision ? (matches.indexOf(item) + 1) + ' · ' : '') + short + ' · ' + item.name;
}
