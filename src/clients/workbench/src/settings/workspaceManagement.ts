import { t } from '../../../shared/core/i18n/index.js';
import { isDefinitiveHttpRejection } from '../../../web/src/api/http.js';
import { registerClientAction } from '../../../web/src/api/clientActions.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { createManagementTargetLifecycle, listManagementTargets, managementTargetDisplayName } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { ConfigurationSourceOwner, settingsSourceScope, sourceBaseline } from './sources/sourceOwner.js';

export function registerWorkspaceManagement(quick: IQuickInputService, dialogs: IDialogService, commands: ICommandService) {
  return registerClientAction('workspace_management', async (request, context): Promise<Record<string, unknown>> => {
    const { action } = request;
    const { headers } = context;
    const gateway_id = headers.get('X-Backyard-Target-Gateway-Id');
    const workspace_id = headers.get('X-Backyard-Workspace-Id');
    const gateway_connection_id = headers.get('X-Backyard-Gateway-Connection-Id') ?? undefined;
    if (!gateway_id || !workspace_id || Object.keys(request).length !== 1) return { state: 'invalid' };
    const kind = action === 'sync_providers' ? 'providers' : action === 'sync_model_plans' ? 'model_plans'
      : action === 'sync_agents' ? 'agents' : undefined;
    if (!kind && action !== 'create_workspace' && action !== 'gateway_connections' && action !== 'gateway_settings')
      return { state: 'invalid' };
    const origin = { gateway_id, workspace_id, gateway_connection_id };
    const message = t('configuration.sync.changed');
    const sourceLife = createManagementTargetLifecycle(message, undefined, origin, context.signal);
    const cancelled = { state: 'cancelled' };
    try {
      sourceLife.check();
      if (action === 'create_workspace' || action === 'gateway_connections') {
        const creating = action === 'create_workspace';
        if (!(await dialogs.confirm({ message: t(creating ? 'navigation.workspace.add' : 'gateway.control.connections'),
          detail: sourceLife.entryGatewayId, token: sourceLife.token })).confirmed) return cancelled;
        await context.begin();
        sourceLife.check();
        if (creating) await commands.executeCommand('backyard.sessions.addWorkspace');
        else await commands.executeCommand('backyard.gateway.connections', sourceLife.entryGatewayId);
        return { state: 'opened' };
      }
      const targets = await listManagementTargets(sourceLife.signal);
      const choice = await quick.pick(targets.map(target => ({
        label: managementTargetDisplayName(target), description: target.gateway_id,
        detail: target.gateway_connection_id, target,
      })), { title: t('workbench.settings.pickTarget'), matchOnDescription: true }, sourceLife.token);
      if (!choice) return cancelled;
      const { target } = choice;
      const lifetime = createManagementTargetLifecycle(message, sourceLife.entryGatewayId, target, sourceLife.signal);
      const { signal, token, check } = lifetime;
      try {
        check();
        if (!kind) {
          await context.begin();
          check();
          await commands.executeCommand('backyard.settings.openTarget', target, { source_scope: 'gateway' },
            { settingsCategory: 'runtime' });
          return { state: 'opened' };
        }
        const directory = await workspaceContext.readDirectory(signal);
        const destination = await quick.pick(directory.items.filter(item => item.gateway_id === target.gateway_id)
          .map(item => ({ label: item.name, description: item.workspace_id, detail: item.status })),
        { title: t('workbench.settings.pickTarget'), prompt: target.gateway_connection_id ?? target.gateway_id }, token);
        if (!destination) return cancelled;
        const owner = new ConfigurationSourceOwner({ ...target, workspace_id: destination.description });
        const source = new ConfigurationSourceOwner(origin);
        const [from, to] = await Promise.all([source.list(signal), owner.list(signal)]);
        const root = from.sources.find(item => item.layer === 'workspace' && item.presence === 'present');
        if (!root?.source_key) throw new Error(t('configuration.sync.noSource'));
        const available = to.sources.filter(item => item.source_key && item.layer !== 'inline' && item.layer !== 'runtime_override'
          && (target.gateway_id !== gateway_id || item.uri !== root.uri));
        if (!available.length) throw new Error(t('configuration.sync.noSource'));
        const selected = await quick.pick(available.map(item => ({
          label: t(settingsSourceScope(owner.target, item) === 'workspace' ? 'workbench.settings.workspaceSettings' : 'settings.category.backend'),
          description: item.source_key!, detail: item.uri ?? undefined, scope: settingsSourceScope(owner.target, item),
        })), { title: t('settings.editor.chooseFormalSource') }, token);
        if (!selected) return cancelled;
        const key = selected.description;
        const document = await owner.read(key, undefined, signal);
        if (!document.writable || !('workspace_id' in document)) throw new Error(t('configuration.sync.noSource'));
        const catalog = await source.readDefinitionSync(root.source_key, kind, [], signal);
        const items = Object.entries(catalog.labels).map(([id, label]) => ({ label, description: id,
          detail: kind === 'providers' && !id.includes('/') ? t('configuration.sync.allProviderModels') : undefined }));
        if (!items.length) throw new Error(t('configuration.sync.empty'));
        const selectedItems = await quick.pick(items, { canPickMany: true, matchOnDescription: true,
          title: t('configuration.sync.pickDefinitions'), placeHolder: t('configuration.sync.configOnly') }, token);
        if (!selectedItems?.length) return cancelled;
        const ids = selectedItems.map(item => item.description);
        const exported = await source.readDefinitionSync(root.source_key, kind, ids, signal);
        if (!exported.definitions || !Object.keys(exported.definitions).length) throw new Error(t('configuration.sync.empty'));
        const detail = [
          t('configuration.sync.from', [gateway_id, gateway_connection_id, workspace_id, root.source_key].filter(Boolean).join(' · ')),
          t('configuration.sync.to', [target.gateway_id, target.gateway_connection_id, destination.description, key].filter(Boolean).join(' · ')),
          t(selected.scope === 'backend' ? 'configuration.sync.shared' : 'configuration.sync.workspace'),
          t('configuration.sync.configOnly'), kind + ' · ' + ids.join(', '),
        ];
        if (!(await dialogs.confirm({ message: t('configuration.sync.sendPreview'), detail: detail.join('\n\n'), token })).confirmed)
          return cancelled;
        check();
        const intent = owner.intent(key, document.jsonc, sourceBaseline(document));
        const preview = await owner.previewDefinitionSync(intent, kind, exported.definitions, signal);
        if (preview.additions.length) detail.push(t('configuration.sync.additions', preview.additions.join(', ')));
        if (preview.updates.length) detail.push(t('configuration.sync.updates', preview.updates.join(', ')));
        if (preview.credentials_missing.length) detail.push(t('configuration.sync.missingCredentials', preview.credentials_missing.join(', ')));
        if (!(await dialogs.confirm({ message: t('configuration.sync.confirm'), detail: detail.join('\n\n'),
          primaryButton: t('configuration.entities.save'), token })).confirmed) return cancelled;
        check();
        await context.begin();
        check();
        const operation_id = intent.idempotency_key;
        // 提交断线只能按原目标和幂等键对账，绝不重放写入。
        let saved;
        try {
          saved = await owner.save({ ...intent, jsonc: preview.jsonc }, signal);
        } catch (error) {
          if (isDefinitiveHttpRejection(error)) return { state: error.status === 409 ? 'conflict' : 'rejected', operation_id };
          check();
          saved = await owner.read(key, operation_id, signal);
        }
        if (!saved.edit || !('workspace_id' in saved)) return { state: 'unknown', operation_id };
        return { state: saved.edit.state, operation_id, saved: saved.edit.source_saved, imported: saved.edit.layer_imported,
          restart_required: saved.status?.restart_required, scope: selected.scope, fanout: saved.fanout?.result,
          credentials_missing: preview.credentials_missing.length };
      } finally { lifetime.dispose(); }
    } finally { sourceLife.dispose(); }
  });
}
