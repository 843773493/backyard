import { timeout } from '../../upstream/src/vs/base/common/async.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr, IContextKeyService, RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IProgressService, ProgressLocation } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { isTransientNetworkError, requestJson, unwrapApiData } from '../../../web/src/api/http.js';
import type { APIResponse } from '../../../web/src/types/backend.js';
import { updateBridge } from '../host/code-oss/installedUpdateBridge.js';

const available = new RawContextKey<boolean>('backyardLinuxUpdateAvailable', false);
const active = new RawContextKey<boolean>('backyardLinuxUpdateActive', false);
const endpoint = '/api/gateway/maintenance/installation-update';

interface UpdateReceipt {
  status: 'unsupported' | 'idle' | 'running' | 'current' | 'updated' | 'blocked' | 'failed';
  operation: string | null;
  version: string | null;
}

async function getReceipt(method: 'GET' | 'POST'): Promise<UpdateReceipt> {
  return unwrapApiData(await requestJson<APIResponse<UpdateReceipt>>(0, endpoint, { method }));
}

class InstallationUpdateContribution {
  constructor(@IContextKeyService context: IContextKeyService, @INotificationService notifications: INotificationService) {
    if (updateBridge()) return;
    const enabled = available.bindTo(context);
    void getReceipt('GET').then(result => enabled.set(result.status !== 'unsupported'), error => {
      notifications.error(error);
    });
  }
}

registerWorkbenchContribution2('backyard.installationUpdate', InstallationUpdateContribution, WorkbenchPhase.AfterRestored);

registerAction2(class extends Action2 {
  constructor() {
    super({
      id: 'backyard.installationUpdate.run',
      title: { value: t('installationUpdate.title'), original: 'Update Local Installation…' },
      precondition: ContextKeyExpr.and(available, active.negate()),
      f1: true,
      menu: { id: MenuId.MenubarHelpMenu, group: '5_update', when: available },
    });
  }

  async run(accessor: ServicesAccessor): Promise<void> {
    const context = accessor.get(IContextKeyService);
    const dialogs = accessor.get(IDialogService);
    const notifications = accessor.get(INotificationService);
    const progress = accessor.get(IProgressService);
    if (context.getContextKeyValue(active.key)) return;
    const running = active.bindTo(context);
    running.set(true);
    try {
      const accepted = await dialogs.confirm({
        message: t('installationUpdate.title'), detail: t('installationUpdate.confirmDetail'),
        primaryButton: t('installationUpdate.confirm'),
      });
      if (!accepted.confirmed) return;
      await progress.withProgress({ location: ProgressLocation.Notification, title: t('installationUpdate.working') }, async () => {
        const started = await getReceipt('POST');
        if (!started.operation) throw new Error(t('installationUpdate.unknown'));
        const deadline = Date.now() + 25 * 60_000;
        while (Date.now() < deadline) {
          await timeout(1500);
          let status: UpdateReceipt;
          try { status = await getReceipt('GET'); }
          catch (error) {
            // 旧 Gateway 停止至新代就绪前，同源请求会短暂中断。
            if (isTransientNetworkError(error)) continue;
            throw error;
          }
          if (status.operation !== started.operation || status.status === 'running') continue;
          if (status.status === 'updated') { window.location.reload(); return; }
          if (status.status === 'current') { notifications.info(t('installationUpdate.current', status.version)); return; }
          if (status.status === 'blocked') { notifications.warn(t('installationUpdate.blocked', status.version)); return; }
          throw new Error(t('installationUpdate.failed'));
        }
        throw new Error(t('installationUpdate.unknown'));
      });
    } catch (error) {
      notifications.error(error);
    } finally {
      running.reset();
    }
  }
});
