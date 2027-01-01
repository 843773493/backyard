import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IInstantiationService, type ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { getActiveWindow } from '../../upstream/src/vs/base/browser/dom.js';
import { BrowserEditorInput, BrowserEditorPane } from './browserEditor.js';
import { IListService } from '../../upstream/src/vs/platform/list/browser/listService.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { resolveCommandsContext } from '../../upstream/src/vs/workbench/browser/parts/editor/editorCommandsContext.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { controlWorkspaceResource, createWorkspaceTerminal, getWorkspaceResource, listWorkspaceResources, setTerminalAppearance, type ResourceAction, type WorkspaceResourceDTO } from '../../../web/src/api/workspaceResources.js';
import { terminalActions } from '../../../web/src/components/panels/bottomPanel/terminalActions.js';
import { terminalName } from '../../../web/src/components/panels/bottomPanel/TerminalViewer.js';
import { gatewayWorkspaceOwner, runtimeResourceUri, gatewayWorkspaceKey, workspaceRequestKey, requireGatewayWorkspaceRequestTarget, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { resourceActionLabels, resourceActionMessageKeys, settleWorkspaceResourceOperation, workspaceResourceName, type WorkspaceResourceActionSource } from '../../../web/src/hooks/workspace/resourceActions.js';
import { gateway } from '../workspace/agentApi.js';
import { captureSearchOwner } from '../search/target.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { TerminalEditorInput, TerminalEditorPane, inputTerminalName, pickTerminalIcon, terminalScheme, terminalUri, workspaceTerminalViewId } from './terminalEditor.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import type { WorkspacePanel } from '../panels/workspacePanel.js';

export const resourceActionCommand = (action: ResourceAction) => `backyard.resource.${action}`;
export const resourceFocusCommand = 'backyard.resource.focus';
export interface RuntimeResourceCommandTarget {
  owner: WorkspaceRouteOwner;
  resource: WorkspaceResourceDTO | Pick<WorkspaceResourceDTO, 'resource_id' | 'owner_revision'>;
  source?: WorkspaceResourceActionSource;
}

/** 保留原 owner 的能力和 revision，删除确认后再次核验来源和权限。 */
async function runResourceAction(accessor: ServicesAccessor, action: ResourceAction,
  supplied?: RuntimeResourceCommandTarget): Promise<WorkspaceResourceDTO | undefined> {
  const editors = accessor.get(IEditorService), quick = accessor.get(IQuickInputService);
  const dialogs = accessor.get(IDialogService), notifications = accessor.get(INotificationService);
  const initial = workspaceContext.getSnapshot(), origin = editors.activeEditor;
  const explicit = supplied ? { ...supplied, owner: { ...supplied.owner }, resource: structuredClone(supplied.resource) } : undefined;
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
    if (action === 'delete') {
      const confirmed = await dialogs.confirm({ type: 'warning', message: t(resource.kind === 'terminal' ? 'workbench.resource.deleteTerminal' : 'workbench.resource.deleteBrowser'),
        detail: t(resource.kind === 'browser' && resource.metadata?.persistent === true ? 'bottom.browser.deleteProfile'
          : resource.status === 'running' ? 'workbench.resource.deleteRunning' : 'workbench.resource.deleteRecord', workspaceResourceName(resource)), primaryButton: t('resources.deleteResource') });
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
      result = await source.run(action);
    } else {
      const settled = await settleWorkspaceResourceOperation(0, workspaceKey, resource.kind, () => {
        assertAccess(); return controlWorkspaceResource(0, workspaceKey, resource, action);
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

  async run(accessor: ServicesAccessor, folder?: { owner: WorkspaceRouteOwner; uri: string }): Promise<void> {
    const editors = accessor.get(IEditorService);
    const commands = accessor.get(ICommandService);
    const origin = editors.activeEditor;
    const snapshot = workspaceContext.getSnapshot();
    if (snapshot.loading || !snapshot.gatewayId) await workspaceContext.ensureReady();
    const owner = folder?.owner ?? captureSearchOwner(editors, origin ?? null);
    const lifetime = createManagementTargetLifecycle(t('workbench.resource.accessChanged'));
    try {
      const resource = await createWorkspaceTerminal(0, workspaceRequestKey(owner), null, 'workspace', folder?.uri);
      lifetime.check();
      await commands.executeCommand(resourceFocusCommand, { owner, resource });
    } finally { lifetime.dispose(); }
  }
});

// 右键命令使用被点击的编辑器。命令面板只使用当前窗口的活动组。
for (const [kind, scheme, title, original] of [
  ['terminal', terminalScheme, 'navigation.clipboard.copyUri', 'Copy URI'],
  ['browser', 'backyard-browser', 'bottom.browser.copyInstance', 'Copy Browser URI'],
] as const) {
  const when = ContextKeyExpr.equals('resourceScheme', scheme);
  registerAction2(class extends Action2 {
    constructor() {
      super({ id: `backyard.${kind}.copyUri`, title: { value: t(title), original },
        menu: { id: MenuId.EditorTitleContext, group: '2_copy', when } });
    }
    async run(accessor: ServicesAccessor, ...args: unknown[]): Promise<void> {
      const { groupedEditors } = resolveCommandsContext(args, accessor.get(IEditorService),
        accessor.get(IEditorGroupsService), accessor.get(IListService));
      const editor = groupedEditors[0]?.editors[0];
      if (groupedEditors.length !== 1 || groupedEditors[0].editors.length !== 1 || !editor || !groupedEditors[0].group.contains(editor)) {
        throw new Error(t('workbench.resource.referenceTargetMissing'));
      }
      if (kind === 'terminal' && editor instanceof TerminalEditorInput) {
        return accessor.get(IClipboardService).writeText(runtimeResourceUri(gatewayWorkspaceOwner(editor.route), 'terminal', editor.terminalId));
      }
      if (kind === 'browser' && editor instanceof BrowserEditorInput) {
        return accessor.get(IClipboardService).writeText(runtimeResourceUri(editor.owner, 'browser', editor.browserId));
      }
      throw new Error(t('workbench.resource.referenceTargetMissing'));
    }
  });
  registerAction2(class extends Action2 {
    constructor() {
      super({ id: `backyard.${kind}.copyCurrent`, f1: true, precondition: when,
        title: kind === 'terminal' ? { value: t('bottom.terminal.copyCurrent'), original: 'Copy Current Terminal URI' }
          : { value: t('bottom.browser.copyCurrent'), original: 'Copy Current Tab URI' } });
    }
    async run(accessor: ServicesAccessor): Promise<void> {
      const group = accessor.get(IEditorGroupsService).getPart(getActiveWindow().document.body).activeGroup;
      const editor = group.activeEditor;
      if (kind === 'terminal' && editor instanceof TerminalEditorInput) {
        return accessor.get(IClipboardService).writeText(runtimeResourceUri(gatewayWorkspaceOwner(editor.route), 'terminal', editor.terminalId));
      }
      if (kind === 'browser' && editor instanceof BrowserEditorInput && group.activeEditorPane instanceof BrowserEditorPane) {
        const pageId = group.activeEditorPane.activePageId;
        if (pageId) return accessor.get(IClipboardService).writeText(runtimeResourceUri(editor.owner, 'browser', editor.browserId, pageId));
      }
      throw new Error(t('workbench.resource.referenceTargetMissing'));
    }
  });
}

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
        workspace: route,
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
            run: action => write(() => controlWorkspaceResource(0, route, entry, action)) };
          const result = await commands.executeCommand<WorkspaceResourceDTO | undefined>(resourceActionCommand(action), { owner, resource: entry, source });
          if (result?.status === 'deleted') {
            editor.setDisconnected(false);
            if (group.contains(editor)) await group.closeEditor(editor);
          }
        },
        changeAppearance: async change => { await write(() => setTerminalAppearance(0, route, entry, change)); },
        rename: async () => {
          const name = terminalName(entry);
          const title = (await inputTerminalName(quick, name))?.trim();
          if (title && title !== name) await write(() => setTerminalAppearance(0, route, entry, { title }));
        },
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
