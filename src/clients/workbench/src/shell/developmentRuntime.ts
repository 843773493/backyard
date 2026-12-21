import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IProgressService, ProgressLocation } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { getGatewayHealth, restartDevelopmentRuntime } from '../../../web/src/gatewayApi.js';
import { t } from '../../../shared/core/i18n/index.js';

registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.gateway.restartDevelopment', title: { value: t('gateway.control.restartLocal'), original: 'Restart Local Development Environment' }, f1: true }); }
  async run(accessor: ServicesAccessor): Promise<void> {
    const dialogs = accessor.get(IDialogService), progress = accessor.get(IProgressService);
    const accepted = await dialogs.confirm({ type: 'warning', message: t('gateway.control.restartTitle'), detail: t('gateway.control.restartDetail'), primaryButton: t('gateway.control.restartConfirm') });
    if (!accepted.confirmed) return;
    const health = await getGatewayHealth(0);
    if (!health.development_restart_available) throw new Error(t('gateway.control.restartUnavailable'));
    await progress.withProgress({ location: ProgressLocation.Notification, title: t('gateway.control.restarting') }, async () => {
      const previous = await restartDevelopmentRuntime(0), deadline = Date.now() + 120_000;
      while (Date.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 500));
        let next;
        try { next = await getGatewayHealth(0); }
        catch { continue; } // 重启期间连接中断是预期状态；期限结束仍明确失败。
        if (next.process_id !== previous.previous_process_id) { window.location.reload(); return; }
      }
      throw new Error(t('gateway.control.restartTimedOut', 120));
    });
  }
});
