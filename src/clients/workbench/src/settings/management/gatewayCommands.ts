import { Action2, MenuId, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService, Severity, type INotificationHandle } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { Disposable, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../../upstream/src/vs/workbench/common/contributions.js';
import { onGatewayTokenInvalidated } from '../../../../web/src/api/http.js';
import { updateReverseGatewayAccess, watchGatewayManagementTargets } from '../../../../web/src/gatewayApi.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { managementGateway, type ManagementTarget } from '../../workspace/managementTarget.js';
import { t } from '../../../../shared/core/i18n/index.js';
import messages from '../../../../shared/core/i18n/messages/en.json';

for (const [page, title] of [['connections', 'gateway.control.connections'], ['credentials', 'gateway.control.connectionsAndCredentials']] as const) registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.gateway.' + page, title: { value: t(title), original: messages[title] }, f1: true,
    menu: page === 'credentials' ? [{ id: MenuId.AccountsContext, group: '2_backyard', order: 1 }] : undefined }); }
  async run(accessor: ServicesAccessor, explicit?: ManagementTarget | string, connectionId?: string): Promise<void> {
    const commands = accessor.get(ICommandService);
    const { gatewayId } = await workspaceContext.ensureReady();
    const requestedId = typeof explicit === 'string' ? explicit : explicit?.gateway_id;
    // 连接目录和入站设备始终属于入口 Gateway。
    if (requestedId && requestedId !== gatewayId) throw new Error(t('workbench.workspaceAction.identityChanged'));
    await commands.executeCommand('backyard.settings.openTarget', managementGateway('settings', gatewayId!),
      { source_scope: 'gateway' }, { settingsCategory: 'connections', managementPage: page,
        revealConnection: connectionId ? { id: connectionId } : undefined });
  }
});

class ReverseAccessNotifications extends Disposable {
  constructor(
    @INotificationService notifications: INotificationService,
    @ICommandService commands: ICommandService,
  ) {
    super();
    const controller = new AbortController();
    const prompts = new Map<string, { revision: string; handle: INotificationHandle }>();
    const clear = () => {
      for (const { handle } of prompts.values()) handle.close();
      prompts.clear();
    };
    const release = onGatewayTokenInvalidated(0, clear);
    this._register(toDisposable(() => { controller.abort(); release(); clear(); }));
    const reportFailure = (error: unknown) => { if (!controller.signal.aborted) notifications.error(errorMessage(error)); };
    void watchGatewayManagementTargets(0, directory => {
      const pending = new Map(directory.items.filter(item => item.reverse_access_status === 'pending' && item.enabled !== false)
        .map(item => [item.gateway_connection_id, item.reverse_access_revision]));
      for (const [id, prompt] of prompts) {
        if (pending.get(id) === prompt.revision) continue;
        prompt.handle.close();
        prompts.delete(id);
      }
      for (const item of directory.items) {
        const id = item.gateway_connection_id;
        const revision = pending.get(id);
        if (!id || !revision || prompts.has(id)) continue;
        const decide = (allowed: boolean) => {
          void updateReverseGatewayAccess(0, id, revision, allowed, controller.signal).catch(reportFailure);
        };
        const handle = notifications.prompt(Severity.Warning, t('gateway.reverseAccess.prompt', item.name, item.ssh_config_host ?? item.host ?? item.gateway_id), [
          { label: t('gateway.reverseAccess.allow'), run: () => decide(true) },
          { label: t('gateway.reverseAccess.deny'), run: () => decide(false) },
          { label: t('gateway.reverseAccess.viewConnection'), run: () => {
            void commands.executeCommand('backyard.gateway.connections', directory.local_gateway_id, id).catch(reportFailure);
          } },
        ], { sticky: true });
        prompts.set(id, { revision, handle });
      }
    }, controller.signal).catch(error => { clear(); reportFailure(error); });
  }
}

registerWorkbenchContribution2('backyard.gateway.reverseAccessNotifications', ReverseAccessNotifications, WorkbenchPhase.AfterRestored);
