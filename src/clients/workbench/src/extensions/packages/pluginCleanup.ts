import { t } from '../../../../shared/core/i18n/index.js';
import type { PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { gateway } from '../../workspace/agentApi.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { pluginGatewayLabel } from './pluginInstallation.js';

type Installation = { package_id: string; package_version: string; installation_id: string };
type Entry = Installation & { state: 'eligible' | 'removed' | 'retained'; reasons: string[]; bytes: number };
const reasonKeys: Record<string, string> = {
  current: 'plugins.cleanupCurrent', rollback: 'plugins.cleanupRollback',
  'unknown-origin': 'plugins.cleanupUnknownOrigin', 'current-missing': 'plugins.cleanupCurrentMissing',
};
const size = (bytes: number) => new Intl.NumberFormat(undefined, {
  style: 'unit', unit: 'megabyte', unitDisplay: 'short', maximumFractionDigits: 2,
}).format(bytes / 1_000_000);
export async function cleanupBundledPlugins(target: PluginTarget, dialogs: IDialogService, check: () => void,
  signal: AbortSignal): Promise<void> {
  const workspaces = new Map(workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id)
    .map(item => [item.workspace_id, item.name]));
  const describe = (entry: Entry) => `${entry.package_id}@${entry.package_version} · ${entry.state === 'retained'
    ? entry.reasons.map(reason => {
      if (reasonKeys[reason]) return t(reasonKeys[reason]);
      const [kind, id, plugin] = reason.split(':');
      if (kind === 'workspace-configuration') return t('plugins.cleanupWorkspace', workspaces.get(id) ?? id, plugin);
      if (kind === 'workspace-default') return t('plugins.cleanupDefaults', id);
      if (kind === 'configuration') return t('plugins.cleanupGatewayBinding', id);
      return reason;
    }).join(' · ') : size(entry.bytes)}`;
  const request = (confirmed?: Installation[]) => gateway.request<{ entries: Entry[] }>('/api/gateway/service-plugins/cleanup-bundled',
    { method: 'POST', target, body: JSON.stringify({ ...target, confirmed }), signal });
  check();
  const { entries } = await request();
  check();
  const eligible = entries.filter(entry => entry.state === 'eligible');
  const retained = entries.filter(entry => entry.state === 'retained');
  const label = pluginGatewayLabel(target);
  const detail = [...eligible.map(describe), ...retained.map(entry => t('plugins.cleanupKeep', describe(entry)))].join('\n');
  if (!eligible.length) {
    await dialogs.info(t('plugins.cleanupNothing', label), detail);
    return;
  }
  const { confirmed } = await dialogs.confirm({
    type: 'warning', message: t('plugins.cleanupConfirm', label, eligible.length, size(eligible.reduce((total, item) => total + item.bytes, 0))),
    detail, primaryButton: t('plugins.cleanupBundled'),
  });
  if (!confirmed) return;
  check();
  const result = await request(eligible.map(({ package_id, package_version, installation_id }) => ({ package_id, package_version, installation_id })));
  const removed = result.entries.filter(entry => entry.state === 'removed');
  const skipped = result.entries.filter(entry => entry.state === 'retained');
  await dialogs.info(t('plugins.cleanupResult', removed.length, size(removed.reduce((total, item) => total + item.bytes, 0))),
    [...removed.map(describe), ...skipped.map(entry => t('plugins.cleanupKeep', describe(entry)))].join('\n'));
}
