import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { gatewayWorkspaceKey, requireGatewayWorkspaceRequestTarget, type WorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { forceRestartManagedGatewayWorkspaceBackend, listGatewayWorkspaces, safeRestartManagedGatewayWorkspaceBackend,
  startManagedGatewayWorkspaceBackend, stopManagedGatewayWorkspaceBackend } from '../../../web/src/gatewayApi.js';
import { pauseWorkspaceObservations } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { errorDiagnostic } from '../../../web/src/utils/errorMessage.js';
import { t } from '../../../shared/core/i18n/index.js';
import messages from '../../../shared/core/i18n/messages/en.json';
import { createManagementTargetLifecycle } from './managementTarget.js';
import { workspaceContext } from './workspaceContext.js';

export const managedBackendCommands = {
  start: { id: 'boxteam.workspace.start', label: 'gateway.workspace.startAction' },
  stop: { id: 'boxteam.workspace.stop', label: 'gateway.workspace.stopAction' },
  safeRestart: { id: 'boxteam.workspace.safeRestart', label: 'gateway.workspace.safeRestartAction' },
  forceRestart: { id: 'boxteam.workspace.forceRestart', label: 'gateway.workspace.forceRestartAction' },
} as const;
type ManagedBackendAction = keyof typeof managedBackendCommands;

async function runManagedBackendAction(accessor: ServicesAccessor, action: ManagedBackendAction, owner?: WorkspaceOwner): Promise<void> {
  const dialogs = accessor.get(IDialogService), log = accessor.get(ILogService);
  if (!owner) throw new Error(t('workbench.workspaceAction.backendTargetRequired'));
  const targetOwner = { ...owner };
  const lifetime = createManagementTargetLifecycle(t('workbench.workspaceAction.identityChanged'));
  const command = managedBackendCommands[action];
  const execute = {
    start: startManagedGatewayWorkspaceBackend, stop: stopManagedGatewayWorkspaceBackend,
    safeRestart: safeRestartManagedGatewayWorkspaceBackend, forceRestart: forceRestartManagedGatewayWorkspaceBackend,
  }[action];
  try {
    const directory = await listGatewayWorkspaces(0, { signal: lifetime.signal });
    lifetime.check();
    const target = requireGatewayWorkspaceRequestTarget(directory.items, targetOwner);
    if (!target.managed) throw new Error(t('gateway.workspace.notManagedTarget'));
    const generation = target.backend_generation;
    const members = generation ? target.affected_workspace_ids : [target.workspace_id];
    if (!members.includes(target.workspace_id)) throw new Error(t('gateway.workspace.backendMemberContractMissing'));
    const stop = action === 'stop';
    const affected = stop ? [target.workspace_id] : members;
    const label = t(command.label);
    if (action !== 'start' || members.length > 1) {
      const names = affected.map(id => {
        const member = directory.items.find(item => item.gateway_id === target.gateway_id && item.workspace_id === id);
        if (!member) throw new Error(t('gateway.workspace.backendMemberNotRegistered', id));
        return t('gateway.workspace.backendMemberBullet', member.name, id);
      });
      const detail = t(stop ? 'gateway.workspace.stopBackendDetail'
        : action === 'forceRestart' ? 'gateway.workspace.forceRestartDetail' : 'gateway.workspace.startBackendDetail');
      const confirmation = await dialogs.confirm({
        type: stop || action === 'forceRestart' ? 'warning' : 'info',
        message: stop ? t('gateway.workspace.stopWorkspaceTitle') : t('gateway.workspace.confirmActionTitle', label),
        detail: stop ? `${names[0]}\n\n${detail}` : t('gateway.workspace.confirmActionMessage', label, names.join('\n'), detail),
        primaryButton: label, token: lifetime.token,
      });
      lifetime.check();
      if (!confirmation.confirmed) return;
    }
    await workspaceContext.runDirectoryTask(async () => {
      lifetime.check();
      const selection = workspaceContext.selectionVersion();
      const resume = pauseWorkspaceObservations(affected.map(workspace_id => gatewayWorkspaceKey({ gateway_id: target.gateway_id, workspace_id })));
      try {
        const request = !stop && generation ? { expected_backend_generation: generation, expected_workspace_ids: members } : undefined;
        const result = await execute(0, gatewayWorkspaceKey(target), request).catch(async (error: unknown) => {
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
          const details = result.blockers.map(blocker => stop
            ? t('gateway.workspace.runtimeBlockerWithKind', blocker.workspace_id, blocker.kind, blocker.resource_id)
            : t('gateway.workspace.runtimeBlocker', blocker.workspace_id, blocker.detail ?? blocker.resource_id))
            .join(t('gateway.workspace.blockerSeparator'));
          throw new Error(stop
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
    run(accessor: ServicesAccessor, owner?: WorkspaceOwner): Promise<void> { return runManagedBackendAction(accessor, action, owner); }
  });
}
