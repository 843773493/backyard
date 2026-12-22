import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { t, formatNumber } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { listGatewayWorkspaces } from '../../../web/src/gatewayApi.js';
import { listPersistentTasks, type PersistentTaskDTO, type PersistentTaskConfigurationDTO } from '../../../web/src/api/persistentTasks.js';
import { gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { availableTaskActions, taskActionLabels, taskActionMessageKeys, requestTaskMutation, settleTaskOperation, type PersistentTaskAction, type PersistentTaskActionSource } from '../../../web/src/hooks/persistentTasks/taskActions.js';
import { taskName, taskType, taskLabel } from '../../../web/src/components/workspace/persistentTasks/taskPresentation.js';
import { configurationProblem } from '../../../web/src/components/workspace/persistentTasks/TaskEditor.js';
import { captureSearchOwner } from '../search/target.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { PersistentTasksInput } from './input.js';
import type { PersistentTaskEditorOptions } from './pane.js';

export const taskActionCommand = (action: PersistentTaskAction) => `backyard.persistentTasks.${action}`;
export function persistentTaskActions(task: PersistentTaskDTO): PersistentTaskAction[] {
  return availableTaskActions(task).filter(action => action !== 'edit' || Boolean(task.configuration && !configurationProblem(task.configuration)));
}
export interface AutomationCommandTarget {
  owner: WorkspaceRouteOwner;
  task: PersistentTaskDTO;
  source?: PersistentTaskActionSource;
  configuration?: PersistentTaskConfigurationDTO;
}

/** Action 固定目标，业务写入及回读仅交给原任务结算函数或发起 Hook 的临时句柄。 */
async function runTaskAction(accessor: ServicesAccessor, action: PersistentTaskAction, supplied?: AutomationCommandTarget): Promise<boolean> {
  const editors = accessor.get(IEditorService), quick = accessor.get(IQuickInputService);
  const dialogs = accessor.get(IDialogService), notifications = accessor.get(INotificationService);
  const initial = workspaceContext.getSnapshot(), controller = new AbortController();
  if (!initial.gatewayId) throw new Error(t('workbench.resource.gatewayNotLoaded'));
  let invalidated = false;
  let pending: ReturnType<INotificationService['status']> | undefined;
  const release = onGatewayTokenInvalidated(0, () => { invalidated = true; });
  const releaseContext = workspaceContext.subscribe(() => {
    if (workspaceContext.getSnapshot().gatewayId !== initial.gatewayId) invalidated = true;
  });
  const assertAccess = () => {
    if (invalidated) throw new Error(t('workbench.persistentTasks.accessChanged'));
  };
  // 显式参数在任何 await 前复制，保留所选 revision，不用新列表静默替换。
  const explicit = supplied ? { ...supplied, owner: { ...supplied.owner }, task: structuredClone(supplied.task),
    configuration: supplied.configuration ? structuredClone(supplied.configuration) : undefined } : undefined;
  try {
    let owner = explicit?.owner;
    if (!owner) {
      if (initial.loading || initial.error) throw new Error(initial.error ?? t('workbench.persistentTasks.workspacesNotLoaded'));
      const resource = EditorResourceAccessor.getCanonicalUri(editors.activeEditor, { supportSideBySide: SideBySideEditor.PRIMARY });
      if (resource?.scheme.startsWith('backyard-') || initial.activeId !== null) owner = { ...captureSearchOwner(editors) };
      else {
        const selected = await quick.pick(initial.workspaces.map(item => ({ label: item.name,
          description: `${item.gateway_id} · ${item.workspace_id}`, owner: gatewayWorkspaceOwner(item) })),
          { title: t('workbench.persistentTasks.chooseWorkspace'), placeHolder: t('workbench.persistentTasks.chooseWorkspaceHint') });
        if (!selected) return false;
        assertAccess();
        owner = selected.owner;
      }
    }
    let target = explicit?.source?.target;
    if (!target) {
      const routes = await listGatewayWorkspaces(0, { checkHealth: false });
      assertAccess();
      const workspace = requireGatewayWorkspaceRequestTarget(routes.items, owner);
      if (!workspace.gateway_connection_id && workspace.status !== 'ready') throw new Error(t('workbench.persistentTasks.workspaceUnavailable', workspace.status));
      target = workspace;
    }
    let task = explicit?.task;
    if (!task) {
      const tasks = await listPersistentTasks(0, target, controller.signal);
      assertAccess();
      task = (await quick.pick(
        tasks.items.filter(item => persistentTaskActions(item).includes(action)).map(item => ({
          label: taskName(item), description: t('workbench.persistentTasks.taskDescription', taskType(item), taskLabel(item.lifecycle), formatNumber(item.revision)),
          detail: item.task_id, task: item,
        })), { title: taskActionLabels[action], placeHolder: `${owner.gatewayId} · ${owner.workspaceId}` }))?.task;
    }
    if (!task) return false;
    assertAccess();
    if (task.workspace_id !== owner.workspaceId) throw new Error(t('workbench.persistentTasks.ownerMismatch'));
    if (!persistentTaskActions(task).includes(action === 'update' ? 'edit' : action)) throw new Error(
      ((action === 'edit' || action === 'update') && task.configuration && configurationProblem(task.configuration))
      || t('workbench.persistentTasks.actionUnavailable', taskActionLabels[action]));
    if (action === 'terminate') {
      const result = await dialogs.confirm({ type: 'warning', message: t('workbench.persistentTasks.terminateConfirm'),
        detail: t('workbench.persistentTasks.terminateDetail'), primaryButton: t('tasks.action.terminate') });
      if (!result.confirmed) return false;
      assertAccess();
    }
    if (explicit?.source) {
      const source = explicit.source, sourceOwner = gatewayWorkspaceOwner(source.target);
      if (sourceOwner.gatewayId !== owner.gatewayId || sourceOwner.workspaceId !== owner.workspaceId
        || source.task.task_id !== task.task_id || source.task.revision !== task.revision) throw new Error(t('workbench.persistentTasks.sourceMismatch'));
      if (action !== 'details' && action !== 'history' && action !== 'edit') pending = notifications.status(t('workbench.persistentTasks.actionPending', taskActionLabels[action], taskName(task)));
      return await source.run(action, explicit.configuration);
    }
    if (action === 'details' || action === 'history' || action === 'edit') {
      const options: PersistentTaskEditorOptions = { pinned: true, taskAction: action, task, route: target };
      await editors.openEditor(new PersistentTasksInput({ ...owner }, task), options);
      return true;
    }
    pending = notifications.status(t('workbench.persistentTasks.actionPending', taskActionLabels[action], taskName(task)));
    const result = await settleTaskOperation(0, target, controller.signal,
      () => { assertAccess(); return requestTaskMutation(0, target, task, action, controller.signal, explicit?.configuration); }, () => {});
    assertAccess();
    if (result.error) throw new Error(result.error);
    if (result.succeeded) notifications.info(t('workbench.persistentTasks.actionConfirmed', taskActionLabels[action], taskName(task)));
    return result.succeeded;
  } finally { pending?.close(); release(); releaseContext(); }
}

for (const action of Object.keys(taskActionLabels) as PersistentTaskAction[]) registerAction2(class extends Action2 {
  constructor() { super({ id: taskActionCommand(action), title: { value: taskActionLabels[action], original: actionTitles[taskActionMessageKeys[action]] }, f1: action !== 'update' }); }
  run(accessor: ServicesAccessor, target?: AutomationCommandTarget): Promise<boolean> { return runTaskAction(accessor, action, target); }
});
