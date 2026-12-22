import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget, type GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import { forceRestartManagedBackend, listGatewayWorkspaces, safeRestartManagedBackend,
  loadManagedWorkspace, unloadManagedWorkspace } from '../../../web/src/gatewayApi.js';
import { pauseWorkspaceObservations } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { errorDiagnostic } from '../../../web/src/utils/errorMessage.js';
import { t } from '../../../shared/core/i18n/index.js';
import messages from '../../../shared/core/i18n/messages/en.json';
import { createManagementTargetLifecycle } from './managementTarget.js';
import { workspaceContext } from './workspaceContext.js';

export const managedBackendCommands = {
  loadWorkspace: { id: 'backyard.workspace.start', label: 'gateway.workspace.loadAction' },
  unloadWorkspace: { id: 'backyard.workspace.stop', label: 'gateway.workspace.unloadAction' },
  safeRestart: { id: 'backyard.workspace.safeRestart', label: 'gateway.workspace.safeRestartAction' },
  forceRestart: { id: 'backyard.workspace.forceRestart', label: 'gateway.workspace.forceRestartAction' },
} as const;
type ManagedBackendAction = keyof typeof managedBackendCommands;

async function runManagedBackendAction(accessor: ServicesAccessor, action: ManagedBackendAction, requestTarget?: GatewayWorkspaceRequestTarget): Promise<void> {
  const dialogs = accessor.get(IDialogService), log = accessor.get(ILogService);
  if (!requestTarget) throw new Error(t('workbench.workspaceAction.backendTargetRequired'));
  const frozenTarget = { ...requestTarget };
  const lifetime = createManagementTargetLifecycle(t('workbench.workspaceAction.identityChanged'));
  const command = managedBackendCommands[action];
  const execute = {
    loadWorkspace: loadManagedWorkspace, unloadWorkspace: unloadManagedWorkspace,
    safeRestart: safeRestartManagedBackend, forceRestart: forceRestartManagedBackend,
  }[action];
  try {
    const directory = await listGatewayWorkspaces(0, { signal: lifetime.signal });
    lifetime.check();
    const target = requireGatewayWorkspaceRequestTarget(directory.items, gatewayWorkspaceOwner(frozenTarget));
    if (!target.managed) throw new Error(t('gateway.workspace.notManagedTarget'));
    const backendGeneration = target.backend_generation;
    const backendWorkspaceIds = backendGeneration ? target.affected_workspace_ids : [target.workspace_id];
    if (!backendWorkspaceIds.includes(target.workspace_id)) throw new Error(t('gateway.workspace.backendMemberContractMissing'));
    const unloadsWorkspace = action === 'unloadWorkspace';
    const loadsBackendWorkspaces = action === 'loadWorkspace' && backendWorkspaceIds.length > 1;
    const affectedWorkspaceIds = unloadsWorkspace ? [target.workspace_id] : backendWorkspaceIds;
    if (action !== 'loadWorkspace' || loadsBackendWorkspaces) {
      const label = t(loadsBackendWorkspaces ? 'gateway.runtime.startBackend' : command.label);
      const affectedWorkspaceLabels = affectedWorkspaceIds.map(id => {
        const workspace = directory.items.find(item => item.gateway_id === target.gateway_id && item.workspace_id === id);
        if (!workspace) throw new Error(t('gateway.workspace.backendMemberNotRegistered', id));
        return t('gateway.workspace.backendMemberBullet', workspace.name, id);
      });
      const detail = t(unloadsWorkspace ? 'gateway.workspace.unloadWorkspaceDetail'
        : action === 'forceRestart' ? 'gateway.workspace.forceRestartDetail'
        : action === 'safeRestart' ? 'gateway.workspace.safeRestartDetail' : 'gateway.workspace.startBackendDetail');
      const confirmation = await dialogs.confirm({
        type: unloadsWorkspace || action === 'forceRestart' ? 'warning' : 'info',
        message: t('gateway.workspace.confirmActionTitle', label),
        detail: t('gateway.workspace.confirmActionMessage', affectedWorkspaceLabels.join('\n'), detail),
        primaryButton: label, token: lifetime.token,
      });
      lifetime.check();
      if (!confirmation.confirmed) return;
    }
    await workspaceContext.runDirectoryTask(async () => {
      lifetime.check();
      const selection = workspaceContext.selectionVersion();
      const resume = pauseWorkspaceObservations(affectedWorkspaceIds.map(workspace_id => gatewayWorkspaceKey({ gateway_id: target.gateway_id, workspace_id })));
      try {
        const request = !unloadsWorkspace && backendGeneration
          ? { expected_backend_generation: backendGeneration, expected_workspace_ids: backendWorkspaceIds }
          : undefined;
        const result = await execute(0, frozenTarget, request).catch(async (error: unknown) => {
          if (!lifetime.signal.aborted) {
            try {
              const readback = await listGatewayWorkspaces(0, { signal: lifetime.signal });
              lifetime.check();
              workspaceContext.applyDirectory(readback, selection);
            } catch (cause) {
              if (!lifetime.signal.aborted) log.error(errorDiagnostic(cause));
            }
          }
          throw error;
        });
        // 已提交的真实结果照常收口，但不能在撤权后把旧目录交给新身份。
        if (!lifetime.signal.aborted) workspaceContext.applyDirectory(result.workspaces, selection);
        if (result.status === 'blocked') {
          const details = result.blockers.map(blocker => unloadsWorkspace
            ? t('gateway.workspace.runtimeBlockerWithKind', blocker.workspace_id, blocker.kind, blocker.resource_id)
            : t('gateway.workspace.runtimeBlocker', blocker.workspace_id, blocker.detail ?? blocker.resource_id))
            .join(t('gateway.workspace.blockerSeparator'));
          throw new Error(unloadsWorkspace
            ? details ? t('gateway.workspace.workspaceHasActiveTasksWithDetails', result.blockers.length, details)
              : t('gateway.workspace.workspaceHasActiveTasks', result.blockers.length)
            : details || t('gateway.workspace.backendRestartBlocked'));
        }
      } finally { resume(); }
    });
  } finally { lifetime.dispose(); }
}

export function registerManagedBackendCommands(): void {
  for (const action of Object.keys(managedBackendCommands) as ManagedBackendAction[]) registerAction2(class extends Action2 {
    constructor() {
      const { id, label } = managedBackendCommands[action];
      super({ id, title: { value: t(label), original: messages[label] }, f1: false });
    }
    run(accessor: ServicesAccessor, target?: GatewayWorkspaceRequestTarget): Promise<void> { return runManagedBackendAction(accessor, action, target); }
  });
}
