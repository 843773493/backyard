import { Action2, MenuId, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { managementGateway, type ManagementTarget } from '../../workspace/managementTarget.js';
import { t } from '../../../../shared/core/i18n/index.js';
import messages from '../../../../shared/core/i18n/messages/en.json';

for (const [page, title] of [['connections', 'gateway.control.connections'], ['credentials', 'gateway.control.connectionsAndCredentials']] as const) registerAction2(class extends Action2 {
  constructor() { super({ id: 'boxteam.gateway.' + page, title: { value: t(title), original: messages[title] }, f1: true,
    menu: page === 'credentials' ? [{ id: MenuId.AccountsContext, group: '2_boxteam', order: 1 }] : undefined }); }
  async run(accessor: ServicesAccessor, explicit?: ManagementTarget | string): Promise<void> {
    const commands = accessor.get(ICommandService);
    const { gatewayId } = await workspaceContext.ensureReady();
    const requestedId = typeof explicit === 'string' ? explicit : explicit?.gateway_id;
    // 连接目录和入站设备始终属于入口 Gateway。
    if (requestedId && requestedId !== gatewayId) throw new Error(t('workbench.workspaceAction.identityChanged'));
    await commands.executeCommand('boxteam.settings.openTarget', managementGateway('settings', gatewayId!),
      { source_scope: 'gateway' }, { settingsCategory: 'connections', managementPage: page });
  }
});
