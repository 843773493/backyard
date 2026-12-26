import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { listManagementTargets, selectManagementTarget } from '../workspace/managementTarget.js';
import { manageServicePluginSources, type ServicePluginPackagesView } from './packages/servicePluginManagement.js';

registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.plugins.manageSources', title: { value: t('plugins.manageSources'), original: actionTitles['plugins.manageSources'] }, f1: true }); }
  run(accessor: ServicesAccessor, target?: PluginTarget, section?: 'sources' | 'sharing'): Promise<void> {
    return manageServicePluginSources(accessor, target, section);
  }
});

CommandsRegistry.registerCommand('backyard.plugins.openGateway', async (accessor, target: PluginTarget) => {
  const views = accessor.get(IViewsService);
  const selected = (await listManagementTargets()).find(item => item.gateway_id === target.gateway_id
    && item.gateway_connection_id === target.gateway_connection_id);
  if (!selected) throw new Error(t('plugins.managementTargetChanged'));
  selectManagementTarget('extensions', selected);
  const view = await views.openView<ServicePluginPackagesView>('backyard.views.extensionPackages', true);
  if (!view) throw new Error(t('plugins.managementViewUnavailable'));
  await view.openScope(target, 'gateway');
});
