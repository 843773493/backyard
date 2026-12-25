import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IInstantiationService, type ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IListService } from '../../upstream/src/vs/platform/list/browser/listService.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { resolveCommandsContext } from '../../upstream/src/vs/workbench/browser/parts/editor/editorCommandsContext.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { controlWorkspaceResource, createWorkspaceTerminal, getWorkspaceResource, listWorkspaceResources, setTerminalAppearance, type ResourceAction, type ResourceThreadRef, type WorkspaceResourceDTO } from '../../../web/src/api/workspaceResources.js';
import { terminalActions } from '../../../web/src/components/panels/bottomPanel/terminalActions.js';
import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey, requireGatewayWorkspaceRequestTarget, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { resourceActionLabels, resourceActionMessageKeys, settleWorkspaceResourceOperation, workspaceResourceName, type WorkspaceResourceActionSource } from '../../../web/src/hooks/workspace/resourceActions.js';
import { gateway } from '../workspace/agentApi.js';
import { captureSearchOwner, type SearchInvocationOptions } from '../search/target.js';
import type { ResourcePick } from '../search/quickAccess/quickAccessPicks.js';
import { ThreadInput } from '../sessions/threadInput.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { TerminalEditorInput, TerminalEditorPane, inputTerminalName, pickTerminalIcon, terminalScheme, terminalUri, workspaceTerminalViewId } from './terminalEditor.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import type { WorkspacePanel } from '../panels/workspacePanel.js';

export const resourceActionCommand = (action: ResourceAction) => `backyard.resource.${action}`;
export const resourceFocusCommand = 'backyard.resource.focus';
export interface RuntimeResourceCommandTarget {
  owner: WorkspaceRouteOwner;
  resource: WorkspaceResourceDTO | Pick<WorkspaceResourceDTO, 'resource_id' | 'owner_revision'>;
  thread?: ResourceThreadRef;
  source?: WorkspaceResourceActionSource;
}

/** 保留原 owner 的能力和 revision；Thread 关联与资源寿命分别执行，不相互替代。 */
async function runResourceAction(accessor: ServicesAccessor, action: ResourceAction,
  supplied?: RuntimeResourceCommandTarget): Promise<WorkspaceResourceDTO | undefined> {
  const editors = accessor.get(IEditorService), quick = accessor.get(IQuickInputService);
  const dialogs = accessor.get(IDialogService), notifications = accessor.get(INotificationService);
  const initial = workspaceContext.getSnapshot(), origin = editors.activeEditor;
  const explicit = supplied ? { ...supplied, owner: { ...supplied.owner }, resource: structuredClone(supplied.resource),
    thread: supplied.thread ? { ...supplied.thread } : undefined } : undefined;
  const originThread = origin instanceof ThreadInput ? { owner: { ...origin.owner },
    thread: { session_id: origin.owner.sessionId, thread_id: origin.owner.threadId } } : undefined;
  if (!initial.gatewayId) throw new Error(t('workbench.resource.gatewayNotLoaded'));
  let invalidated = false;
  const release = onGatewayTokenInvalidated(0, () => { invalidated = true; });
  const releaseGateway = workspaceContext.subscribe(() => {
    if (workspaceContext.getSnapshot().gatewayId !== initial.gatewayId) invalidated = true;
  });
  const assertAccess = () => {
    if (invalidated) throw new Error(t('workbench.resource.accessChanged'));
  };
  let pending: ReturnType<INotificationService['status']> | undefined;
  try {
    let owner = explicit?.owner;
    if (!owner) {
      if (origin || initial.activeId) owner = { ...captureSearchOwner(editors) };
      else owner = (await quick.pick(initial.workspaces.map(item => ({ label: item.name,
        description: `${item.gateway_id} · ${item.workspace_id}`, owner: { gatewayId: item.gateway_id, workspaceId: item.workspace_id } })),
        { title: t('workbench.resource.chooseWorkspace'), placeHolder: t('workbench.resource.chooseWorkspaceHint') }))?.owner;
    }
    if (!owner) return;
    assertAccess();
    const workspaceKey = workspaceRequestKey(explicit?.source?.route ?? owner);
    // 已挂载组件持有精确 owner 与 scope 句柄，不为原按钮重复查询控制面。
    if (!explicit?.source) {
      const routes = await gateway.workspaces(false);
      assertAccess();
      const target = requireGatewayWorkspaceRequestTarget(routes.items, owner);
      if (!owner.gatewayConnectionId && !target.starting && target.status !== 'ready') throw new Error(t('workbench.resource.workspaceUnavailable', target.status));
    }
    const resource = explicit?.resource ? 'workspace_id' in explicit.resource ? explicit.resource
      : await getWorkspaceResource(0, workspaceKey, explicit.resource.resource_id) : (await quick.pick(
      (await Promise.all(['terminal', 'browser'].map(kind => listWorkspaceResources(0, workspaceKey, kind as 'terminal' | 'browser'))))
        .flatMap(list => list.items).filter(item => item.available_actions.includes(action)).map(item => ({
          label: workspaceResourceName(item), description: `${item.kind} · ${item.status}`,
          detail: item.resource_id, resource: item,
        })), { title: resourceActionLabels[action], placeHolder: `${owner.gatewayId} · ${owner.workspaceId}` }))?.resource;
    if (!resource) return;
    assertAccess();
    if (explicit && resource.owner_revision !== explicit.resource.owner_revision) throw new Error(t('workbench.resource.revisionChanged'));
    if (resource.workspace_id !== owner.workspaceId) throw new Error(t('workbench.resource.ownerMismatch'));
    if (resource.kind !== 'terminal' && resource.kind !== 'browser') throw new Error(t('workbench.resource.unsupportedKind'));
    if (!resource.available_actions.includes(action)) throw new Error(t('workbench.resource.actionUnavailable', resourceActionLabels[action]));
    if (action === 'stop' && explicit?.thread && !resource.thread_associations.some(ref => ref.session_id === explicit.thread!.session_id && ref.thread_id === explicit.thread!.thread_id)) {
      throw new Error(t('workbench.resource.threadNotAssociated'));
    }
    let thread = action === 'attach' || action === 'detach' ? explicit?.thread : undefined;
    if (action === 'attach' && !thread && originThread?.owner.gatewayId === owner.gatewayId && originThread.owner.workspaceId === owner.workspaceId) thread = originThread.thread;
    if (action === 'attach' && !thread) {
      const providerOptions: SearchInvocationOptions = { searchOwners: [owner], searchRoute: workspaceRequestTargetFromKey(workspaceKey), resourceSelection: 'thread' };
      const selected = await quick.quickAccess.pick('thread ', { preserveValue: true, enabledProviderPrefixes: ['thread '],
        placeholder: t('workbench.resource.chooseAttachThread'), providerOptions });
      assertAccess();
      if (!selected?.length) return;
      const selectedResource = (selected[0] as ResourcePick).resource;
      if (!selectedResource || selectedResource.scheme !== 'backyard-thread') throw new Error(t('workbench.resource.ownerMismatch'));
      const selectedOwner = ThreadInput.fromResource(selectedResource).owner;
      if (selectedOwner.gatewayId !== owner.gatewayId || selectedOwner.workspaceId !== owner.workspaceId) throw new Error(t('workbench.resource.ownerMismatch'));
      thread = { session_id: selectedOwner.sessionId, thread_id: selectedOwner.threadId };
    }
    if (action === 'detach' && !thread) {
      const associations = [...new Map(resource.thread_associations.map(ref => [`${ref.session_id}/${ref.thread_id}`, ref])).values()];
      if (!associations.length) throw new Error(t('workbench.resource.threadNotAssociated'));
      thread = (await quick.pick(associations.map(ref => ({ label: ref.thread_id, description: ref.session_id, thread: ref })),
        { title: t('workbench.resource.chooseDetachThread') }))?.thread;
      if (!thread) return;
    }
    if (action === 'detach' && !resource.thread_associations.some(ref => ref.session_id === thread!.session_id && ref.thread_id === thread!.thread_id)) {
      throw new Error(t('workbench.resource.threadNotAssociated'));
    }
    if (action === 'attach' && resource.retention_scope === 'thread'
      && (resource.source_thread?.session_id !== thread!.session_id || resource.source_thread.thread_id !== thread!.thread_id)) {
      throw new Error(t('workbench.resource.temporaryThreadOnly'));
    }
    if (action === 'delete' && !explicit?.source) {
      const confirmed = await dialogs.confirm({ type: 'warning', message: t(resource.kind === 'terminal' ? 'workbench.resource.deleteTerminal' : 'workbench.resource.deleteBrowser'),
        detail: workspaceResourceName(resource), primaryButton: t('resources.deleteResource') });
      if (!confirmed.confirmed) return;
    }
    assertAccess();
    pending = notifications.status(t('workbench.resource.actionPending', resourceActionLabels[action], resource.resource_id));
    let result: WorkspaceResourceDTO;
    if (explicit?.source) {
      const source = explicit.source;
      if (gatewayWorkspaceKey(source.route ?? owner) !== gatewayWorkspaceKey(owner)
        || source.workspaceKey !== gatewayWorkspaceKey(owner) || source.resource.resource_id !== resource.resource_id
        || source.resource.owner_revision !== resource.owner_revision) throw new Error(t('workbench.resource.sourceMismatch'));
      result = await source.run(action, thread);
    } else {
      const settled = await settleWorkspaceResourceOperation(0, workspaceKey, resource.kind, () => {
        assertAccess(); return controlWorkspaceResource(0, workspaceKey, resource, action, thread);
      }, () => !invalidated);
      if (!settled.succeeded) throw new Error(settled.error, { cause: settled.cause });
      result = settled.resource;
    }
    assertAccess();
    notifications.info(t('workbench.resource.actionConfirmed', resourceActionLabels[action], result.resource_id));
    return result;
  } finally { pending?.close(); release(); releaseGateway(); }
}

registerAction2(class extends Action2 {
  constructor() { super({ id: resourceFocusCommand, title: { value: t('workbench.resource.focus'), original: actionTitles['workbench.resource.focus'] }, f1: false }); }
  async run(accessor: ServicesAccessor, supplied: RuntimeResourceCommandTarget & { resource: WorkspaceResourceDTO }): Promise<void> {
    const views = accessor.get(IViewsService);
    const owner = { ...supplied.owner }, resource = structuredClone(supplied.resource);
    const initialGateway = workspaceContext.getSnapshot().gatewayId;
    let invalidated = false;
    const release = onGatewayTokenInvalidated(0, () => { invalidated = true; });
    const releaseGateway = workspaceContext.subscribe(() => {
      if (workspaceContext.getSnapshot().gatewayId !== initialGateway) invalidated = true;
    });
    const assertAccess = () => {
      if (invalidated) throw new Error(t('workbench.resource.accessChanged'));
    };
    try {
      if (!initialGateway) throw new Error(t('workbench.resource.gatewayNotLoaded'));
      if (resource.workspace_id !== owner.workspaceId) throw new Error(t('workbench.resource.ownerMismatch'));
      if (resource.kind !== 'terminal' && resource.kind !== 'browser') throw new Error(t('workbench.resource.unsupportedFocusKind'));
      if (resource.status === 'deleted') throw new Error(t('workbench.resource.deleted'));
      if (resource.kind === 'terminal') {
        const editors = accessor.get(IEditorService);
        const uri = terminalUri({ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId }, resource.resource_id);
        const existing = editors.findEditors(uri).find(({ editor }) => editor instanceof TerminalEditorInput);
        if (existing?.editor instanceof TerminalEditorInput) {
          assertAccess();
          if (owner.gatewayConnectionId !== undefined) existing.editor.setConnection(owner.gatewayConnectionId);
          await editors.openEditor(existing.editor, { pinned: true }, existing.groupId);
          return;
        }
      }
      const view = await views.openView<WorkspacePanel>(resource.kind === 'terminal' ? workspaceTerminalViewId : 'backyard.browser.view', true);
      assertAccess();
      if (!view) throw new Error(t('workbench.resource.panelUnavailable'));
      view.revealResource(owner, resource.resource_id, resource.kind === 'terminal' && resource.retention_scope === 'thread');
    } finally { release(); releaseGateway(); }
  }
});

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.terminal.newInActiveWorkspace', title: { value: t('bottom.terminal.create'), original: 'New Interactive Terminal' } });
  }

  async run(accessor: ServicesAccessor): Promise<void> {
    const editors = accessor.get(IEditorService);
    const commands = accessor.get(ICommandService);
    const origin = editors.activeEditor;
    const snapshot = workspaceContext.getSnapshot();
    if (snapshot.loading || !snapshot.gatewayId) await workspaceContext.ensureReady();
    const owner = captureSearchOwner(editors, origin ?? null);
    const thread = origin instanceof ThreadInput ? { session_id: origin.owner.sessionId, thread_id: origin.owner.threadId } : null;
    const lifetime = createManagementTargetLifecycle(t('workbench.resource.accessChanged'));
    try {
      const resource = await createWorkspaceTerminal(0, workspaceRequestKey(owner), thread, 'workspace');
      lifetime.check();
      await commands.executeCommand(resourceFocusCommand, { owner, resource });
    } finally { lifetime.dispose(); }
  }
});

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.terminal.editorActions', title: { value: t('bottom.terminal.editorActions'), original: 'Terminal Actions…' },
      menu: { id: MenuId.EditorTitleContext, group: '2_backyard_terminal', when: ContextKeyExpr.equals('resourceScheme', terminalScheme) } });
  }

  async run(accessor: ServicesAccessor, ...args: unknown[]): Promise<void> {
    const editors = accessor.get(IEditorService), groups = accessor.get(IEditorGroupsService);
    const quick = accessor.get(IQuickInputService), commands = accessor.get(ICommandService);
    const instantiation = accessor.get(IInstantiationService);
    const { groupedEditors: [selected] } = resolveCommandsContext(args, editors, groups, accessor.get(IListService));
    const editor = selected?.editors[0];
    if (!(editor instanceof TerminalEditorInput)) return;
    const group = selected.group;
    const route = editor.route;
    const owner = { gatewayId: route.gateway_id, workspaceId: route.workspace_id, gatewayConnectionId: route.gateway_connection_id };
    const activePane = () => group.activeEditor === editor && group.activeEditorPane instanceof TerminalEditorPane
      ? group.activeEditorPane : undefined;
    const lifetime = createManagementTargetLifecycle(t('workbench.resource.accessChanged'));
    const check = () => {
      lifetime.check();
      if (editor.route !== route || !group.contains(editor)) throw new Error(t('workbench.resource.accessChanged'));
    };
    const write = async (operation: () => Promise<WorkspaceResourceDTO>) => {
      check();
      if (editor.actionPending) throw new Error(t('resources.errors.operationInProgress'));
      editor.actionPending = true;
      try {
        const result = await operation();
        if (!lifetime.signal.aborted) editor.updateLabel(result);
        return result;
      } catch (cause) {
        if (!lifetime.signal.aborted && editor.route === route) activePane()?.refresh();
        throw cause;
      } finally { editor.actionPending = false; }
    };
    try {
      const entry = await editor.read(lifetime.signal);
      check();
      const pane = activePane();
      const actions = terminalActions(entry, {
        viewer: pane?.viewer.current ?? null,
        runFrame: (id, action) => {
          check();
          const viewer = activePane()?.viewer.current;
          if (!viewer?.ready) throw new Error(t('bottom.terminal.attach.unavailable'));
          viewer.run(id, action);
        },
        refresh: () => { check(); activePane()?.refresh(); },
        busy: editor.actionPending,
        runResource: async action => {
          const source: WorkspaceResourceActionSource = { route, workspaceKey: gatewayWorkspaceKey(route), resource: entry,
            run: (action, thread) => write(() => controlWorkspaceResource(0, route, entry, action, thread)) };
          const result = await commands.executeCommand<WorkspaceResourceDTO | undefined>(resourceActionCommand(action), { owner, resource: entry, source });
          if (result?.status === 'deleted') {
            editor.setDisconnected(false);
            if (group.contains(editor)) await group.closeEditor(editor);
          }
        },
        changeAppearance: async change => { await write(() => setTerminalAppearance(0, route, entry, change)); },
        inputName: name => inputTerminalName(quick, name),
        pickIcon: () => pickTerminalIcon(instantiation),
      });
      const pick = await quick.pick(actions.filter(action => !action.disabled && (action.id !== 'refresh' || pane))
        .map(action => ({ label: action.label, detail: action.tooltip, action })), { title: t('bottom.terminal.editorActions') });
      if (pick) { check(); await pick.action.run(); }
    } finally { lifetime.dispose(); }
  }
});

for (const action of Object.keys(resourceActionLabels) as ResourceAction[]) registerAction2(class extends Action2 {
  constructor() { super({ id: resourceActionCommand(action), title: { value: resourceActionLabels[action], original: actionTitles[resourceActionMessageKeys[action]] }, f1: true }); }
  run(accessor: ServicesAccessor, target?: RuntimeResourceCommandTarget) { return runResourceAction(accessor, action, target); }
});
