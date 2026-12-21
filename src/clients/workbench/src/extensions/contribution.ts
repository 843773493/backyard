import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { PluginTarget } from '../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';
import { manageServicePluginSources } from './packages/servicePluginManagement.js';

registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.plugins.manageSources', title: { value: t('plugins.manageSources'), original: actionTitles['plugins.manageSources'] }, f1: true }); }
  run(accessor: ServicesAccessor, target?: PluginTarget): Promise<void> { return manageServicePluginSources(accessor, target); }
});
