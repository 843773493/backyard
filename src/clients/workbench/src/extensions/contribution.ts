import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { createManagementTargetLifecycle, onDidChangeExtensionManagementTarget, resolveManagementTarget, selectManagementTarget } from '../workspace/managementTarget.js';
import { manageServicePluginSources, ServicePluginPackagesView } from './packages/servicePluginManagement.js';

registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.plugins.manageSources', title: { value: t('plugins.manageSources'), original: actionTitles['plugins.manageSources'] }, f1: true }); }
  run(accessor: ServicesAccessor, target?: PluginTarget, section?: 'sources' | 'sharing'): Promise<void> {
    return manageServicePluginSources(accessor, target, section);
  }
});

let opening: AbortController | undefined;
CommandsRegistry.registerCommand('backyard.plugins.openGateway', async (accessor, target: PluginTarget, source?: AbortSignal) => {
  if (source?.aborted) return;
  const views = accessor.get(IViewsService);
  const quick = accessor.get(IQuickInputService);
  opening?.abort();
  const request = opening = new AbortController();
  const signal = source ? AbortSignal.any([source, request.signal]) : request.signal;
  const lifetime = createManagementTargetLifecycle(t('workbench.managementTarget.accessChanged'), undefined, undefined, signal);
  let selecting = false;
  const changed = onDidChangeExtensionManagementTarget(() => { if (!selecting) request.abort(); });
  try {
    const selected = await resolveManagementTarget(quick, 'extensions', target, lifetime);
    if (!selected) return;
    const view = await ServicePluginPackagesView.revealGateway(views, lifetime.signal);
    lifetime.check();
    if (!view) throw new Error(t('plugins.managementViewUnavailable'));
    selecting = true;
    selectManagementTarget('extensions', selected);
    selecting = false;
    await view.openScope(selected, 'gateway', lifetime.signal);
  } catch (error) {
    if (!signal.aborted) throw error;
  } finally {
    changed.dispose();
    lifetime.dispose();
    if (opening === request) opening = undefined;
  }
});
