import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget, type WorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { listGatewayWorkspaces } from '../../../web/src/gatewayApi.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import type { GatewayRuntimeGroupRequest } from '../../../web/src/types/backend.js';
import type { SessionNavigation } from '../sessions/navigation/sessionNavigation.js';
import { captureSearchOwner } from './target.js';
import { t } from '../../../shared/core/i18n/index.js';
import messages from '../../../shared/core/i18n/messages/en.json';

export const workspaceActionCommands = {
  activate: 'boxteam.workspace.activate', reconnect: 'boxteam.workspace.reconnect', start: 'boxteam.workspace.start',
  details: 'boxteam.workspace.details', manageBackend: 'boxteam.workspace.manageBackend',
  stop: 'boxteam.workspace.stop', safeRestart: 'boxteam.workspace.safeRestart', forceRestart: 'boxteam.workspace.forceRestart',
} as const;
export type WorkspaceAction = keyof typeof workspaceActionCommands;
export type WorkspaceActionHandlers = Record<Exclude<WorkspaceAction, 'manageBackend'>, (workspaceKey: string, request?: GatewayRuntimeGroupRequest) => Promise<void>>;

/** 命令只把冻结目标交给原导航 owner；确认、队列与权威回读仍由原 hooks 负责。 */
async function runWorkspaceAction(accessor: ServicesAccessor, action: WorkspaceAction, explicit?: WorkspaceOwner, request?: GatewayRuntimeGroupRequest): Promise<void> {
  // ServiceAccessor 只在同步命令入口有效，异步阶段仅使用已取得的服务句柄。
  const editors = accessor.get(IEditorService), quickInput = accessor.get(IQuickInputService), views = accessor.get(IViewsService);
  const commands = accessor.get(ICommandService);
  const lifecycleAction = action === 'start' || action === 'stop' || action === 'safeRestart' || action === 'forceRestart';
  if (!explicit && (lifecycleAction || action === 'manageBackend')) throw new Error(t('workbench.workspaceAction.backendTargetRequired'));
  const initial = workspaceContext.getSnapshot();
  if (!initial.gatewayId) throw new Error(t('workbench.workspaceAction.gatewayPending'));
  let invalidated = false;
  const release = onGatewayTokenInvalidated(0, () => { invalidated = true; });
  const releaseContext = workspaceContext.subscribe(() => {
    if (workspaceContext.getSnapshot().gatewayId !== initial.gatewayId) invalidated = true;
  });
  const assertAccess = () => {
    if (invalidated) throw new Error(t('workbench.workspaceAction.identityChanged'));
  };
  try {
    let owner = explicit;
    if (!owner) {
      if (initial.loading || initial.error) throw new Error(initial.error ?? t('workbench.workspaceAction.registrationPending'));
      const resource = EditorResourceAccessor.getCanonicalUri(editors.activeEditor, { supportSideBySide: SideBySideEditor.PRIMARY });
      if (resource?.scheme.startsWith('boxteam-') || initial.activeId !== null) owner = captureSearchOwner(editors);
      else {
        // 无明确发起目标时只让用户选择，不猜同名或最近使用的工作区。
        const selected = await quickInput.pick(initial.workspaces.map(workspace => ({
          label: workspace.name, description: `${workspace.gateway_id} · ${workspace.status}`, detail: workspace.workspace_id,
          owner: gatewayWorkspaceOwner(workspace),
        })), { title: t('workbench.workspaceAction.pickTitle'), placeHolder: t('workbench.workspaceAction.pickHint') });
        if (!selected) return;
        assertAccess();
        owner = selected.owner;
      }
    }
    // 在任何 await 前复制稳定 owner，调用方随后改变活动工作区或参数对象都不能改投。
    const targetOwner = { ...owner };
    const latest = await listGatewayWorkspaces(0, { checkHealth: false });
    assertAccess();
    const target = requireGatewayWorkspaceRequestTarget(latest.items, targetOwner);
    if ((lifecycleAction || action === 'manageBackend') && !target.managed) throw new Error(t('workbench.workspaceAction.notManaged'));
    if (action === 'reconnect' && target.connection_kind !== 'remote_gateway') throw new Error(t('workbench.workspaceAction.notRemote'));
    if (action === 'manageBackend') {
      await commands.executeCommand('boxteam.gateway.runtime', target.gateway_id, target.workspace_id);
      return;
    }
    const view = await views.openView<SessionNavigation>('boxteam.sessions', false);
    assertAccess();
    if (!view) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    await view.runWorkspaceAction(action, gatewayWorkspaceKey(targetOwner), assertAccess, request);
  } finally { release(); releaseContext(); }
}

for (const [action, titleKey, f1] of [
  ['activate', 'workbench.workspaceAction.activate', true],
  ['reconnect', 'workbench.workspaceAction.reconnect', true],
  ['details', 'workbench.workspaceAction.details', true],
  ['manageBackend', 'navigation.workspace.manageBackend', false],
  ['start', 'gateway.workspace.startAction', false],
  ['stop', 'gateway.workspace.stopAction', false],
  ['safeRestart', 'gateway.workspace.safeRestartAction', false],
  ['forceRestart', 'gateway.workspace.forceRestartAction', false],
] as const) registerAction2(class extends Action2 {
  constructor() { super({ id: workspaceActionCommands[action], title: { value: t(titleKey), original: messages[titleKey] }, f1 }); }
  run(accessor: ServicesAccessor, owner?: WorkspaceOwner, request?: GatewayRuntimeGroupRequest): Promise<void> { return runWorkspaceAction(accessor, action, owner, request); }
});
