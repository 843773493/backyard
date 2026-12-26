import type { PluginShareCatalogDTO, PluginShareItem, PluginShareTemplateDTO, PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { t } from '../../../../shared/core/i18n/index.js';
import { requestGatewayContent } from '../../../../web/src/api/http.js';
import { triggerDownload } from '../../../upstream/src/vs/base/browser/dom.js';
import type { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import type { IProgressService } from '../../../upstream/src/vs/platform/progress/common/progress.js';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { choosePluginWorkspace } from '../../settings/sources/pluginConfiguration.js';
import { gateway } from '../../workspace/agentApi.js';
import { createManagementTargetLifecycle, listManagementTargets, managementGateway } from '../../workspace/managementTarget.js';
import { installPluginAcquisition, pluginGatewayLabel } from './pluginInstallation.js';
import { previewPluginTemplates } from './pluginTemplates.js';

const api = '/api/gateway/service-plugins/';
type Services = { quickInput: IQuickInputService; notifications: INotificationService; commands: ICommandService; progress: IProgressService };

export async function browseSharedPlugins(services: Services, entryId: string) {
  const { quickInput, notifications, progress } = services;
  const target = { gateway_id: entryId };
  const routes = await listManagementTargets();
  const from = await quickInput.pick(routes.filter(route => route.gateway_connection_id || route.gateway_id === entryId)
    .map(route => ({ label: route.gateway_id === entryId ? t('plugins.share.exportLocal') : route.name,
      detail: pluginGatewayLabel(route), route })), { title: t('plugins.share.browse') });
  if (!from) return;
  const source: PluginTarget = { gateway_id: from.route.gateway_id, gateway_connection_id: from.route.gateway_connection_id };
  const local = source.gateway_id === entryId;
  const lifecycle = createManagementTargetLifecycle(t('plugins.operationTargetChanged'), entryId, source);
  const { signal, token } = lifecycle;
  const check = () => {
    lifecycle.check();
    if (managementGateway('extensions').gateway_id !== entryId) throw new Error(t('plugins.operationTargetChanged'));
  };
  try {
    let cursor: number | undefined;
    let item: PluginShareItem | undefined;
    while (!item) {
      check();
      const page: PluginShareCatalogDTO = await gateway.request(api + 'shared-catalog', {
        method: 'POST', target: source, body: JSON.stringify({ ...source, cursor }), signal,
      });
      check();
      if (page.gateway_id !== source.gateway_id || page.recipient_gateway_id !== entryId) throw new Error(t('plugins.catalogOwnerMismatch'));
      const items = page.items.map(row => ({ label: row.package_id + '@' + row.package_version,
        description: row.template_id ? row.plugin_id + '/' + row.template_id
          : row.target ? row.target.os + '/' + row.target.architecture + ' · ' + row.target.system_baseline : t('plugins.declarativePackage'),
        detail: (row.compatible === false ? t('plugins.share.incompatible') + ' · ' : '') + row.digest, item: row }));
      if (!items.length && page.next_cursor == null) { notifications.info(t('plugins.noMatchingPackages')); return; }
      const selected = await quickInput.pick([...items, ...(page.next_cursor == null ? [] :
        [{ label: t('plugins.nextPage'), description: '', detail: '', item: undefined }])], { title: pluginGatewayLabel(source) }, token);
      if (!selected) return;
      item = selected.item;
      cursor = page.next_cursor;
    }
    check();
    const shared = { ...source, item };
    const label = item.package_id + '@' + item.package_version;
    const direction = pluginGatewayLabel(source) + ' → ' + pluginGatewayLabel(target);
    if (item.template_id) {
      const read = async () => {
        check();
        const result = await gateway.request<PluginShareTemplateDTO>(api + 'shared-template', {
          method: 'POST', target: source, body: JSON.stringify(shared), signal,
        });
        check();
        if (result.gateway_id !== source.gateway_id || result.recipient_gateway_id !== entryId
          || result.item?.digest !== shared.item.digest || result.template?.id !== shared.item.template_id || !result.template?.shareable) {
          throw new Error(t('plugins.templates.changed'));
        }
        return result;
      };
      const result = await read();
      if (local) {
        triggerDownload(new TextEncoder().encode(JSON.stringify(result, null, 2)), label + '-' + item.template_id + '.json');
        return;
      }
      const workspace = await choosePluginWorkspace(target, quickInput, token);
      if (workspace) await previewPluginTemplates(services, workspace, [result.template!], async () => {
        if (JSON.stringify(await read()) !== JSON.stringify(result)) throw new Error(t('plugins.templates.changed'));
      });
      return;
    }
    if (!local && !item.compatible) throw new Error(t('plugins.share.incompatible'));
    const confirm = await quickInput.pick([{ label: t('plugins.cancel'), accept: false },
      { label: t(local ? 'plugins.share.exportLocal' : 'plugins.share.install'), accept: true, description: label,
        detail: item.digest + ' · ' + (item.target ? item.target.os + '/' + item.target.architecture : t('plugins.declarativePackage')) }],
    { title: direction }, token);
    if (!confirm?.accept) return;
    check();
    if (local) {
      const bytes = await requestGatewayContent(0, api + 'shared-archive', { method: 'POST', target: source,
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(shared), signal }, response => response.arrayBuffer());
      check();
      triggerDownload(new Uint8Array(bytes), label + '.zip');
    } else {
      await installPluginAcquisition(target, { path: '', development_directory: false, artifact: undefined, shared }, progress, notifications, check);
    }
  } finally { lifecycle.dispose(); }
}
