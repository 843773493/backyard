import { t } from '../../../shared/core/i18n/index.js';
import { registerClientAction } from '../../../web/src/api/clientActions.js';
import { inspectActiveConfigOptions } from '../../../web/src/api/configSources.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import { chooseCredential } from './secrets.js';

export function registerModelCredential(quick: IQuickInputService, storage: IStorageService, dialogs: IDialogService) {
  return registerClientAction('model.credential', async (payload, context) => {
    const { gateway_id, workspace_id, provider_id, endpoint, oauth } = payload;
    const { signal, headers } = context;
    if (typeof gateway_id !== 'string' || gateway_id !== headers.get('X-Backyard-Target-Gateway-Id')
      || typeof workspace_id !== 'string' || workspace_id !== headers.get('X-Backyard-Workspace-Id')
      || typeof provider_id !== 'string' || typeof endpoint !== 'string' || typeof oauth !== 'boolean') {
      throw new Error(t('settings.source.receiptOwnerMismatch'));
    }
    const target = { gateway_id, workspace_id, gateway_connection_id: headers.get('X-Backyard-Gateway-Connection-Id') ?? undefined };
    const lifetime = createManagementTargetLifecycle(t('workbench.settings.reopenSource'), undefined, target, signal);
    try {
      const active = await inspectActiveConfigOptions(target, { provider_id }, lifetime.signal);
      lifetime.check();
      const options = active.provider_options?.options;
      if (!options || active.active_revision !== payload.active_revision || active.active_digest !== payload.active_digest
        || options.endpoint !== endpoint || !!options.auth !== oauth) throw new Error(t('settings.secrets.draftChanged'));
      const detail = [gateway_id, workspace_id, provider_id, endpoint].join('\n');
      if (oauth) {
        await dialogs.info(t('settings.secrets.codexLogin'), detail);
        return { state: 'login_required' };
      }
      let started = false;
      const beforeWrite = async () => {
        lifetime.check();
        if (!started) await context.begin();
        started = true;
        lifetime.check();
      };
      const reference = await chooseCredential(target, quick, lifetime, storage,
        { purpose: 'model', provider_id, target: endpoint }, { vaultOnly: true, beforeWrite });
      lifetime.check();
      if (!reference) return { state: 'cancelled' };
      const choice = await dialogs.confirm({ message: t('settings.secrets.saveProviderReference'), detail: detail + '\n' + reference });
      if (!choice.confirmed) return { state: started ? 'unverified' : 'cancelled' };
      await beforeWrite();
      return { state: 'selected', reference };
    } finally { lifetime.dispose(); }
  });
}
