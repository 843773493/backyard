import { beginTerminalDisplayMove, terminalDisplayId } from '../../../web/src/components/panels/bottomPanel/terminalDisplay.js';
import { ViewPane, IViewPaneOptions } from '../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IViewDescriptorService } from '../../upstream/src/vs/workbench/common/views.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { addDisposableListener, getWindowId } from '../../upstream/src/vs/base/browser/dom.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IListService } from '../../upstream/src/vs/platform/list/browser/listService.js';
import { IEditorGroupsService, type IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { resolveCommandsContext } from '../../upstream/src/vs/workbench/browser/parts/editor/editorCommandsContext.js';
import { t } from '../../../shared/core/i18n/index.js';
import { TerminalEditorInput, draggedTerminalEditor, terminalDragType, terminalScheme, workspaceTerminalViewId } from '../resources/terminalEditor.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import { WorkspacePanelSurface } from './workspacePanelView.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';

export class WorkspacePanel extends ViewPane {
  private surface?: WorkspacePanelSurface;
  constructor(options: IViewPaneOptions,
    @IKeybindingService keybindings: IKeybindingService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IConfigurationService configuration: IConfigurationService,
    @IContextKeyService contexts: IContextKeyService,
    @IViewDescriptorService views: IViewDescriptorService,
    @IInstantiationService private readonly instantiation: IInstantiationService,
    @IOpenerService opener: IOpenerService,
    @IThemeService private readonly themes: IThemeService,
    @IHoverService hover: IHoverService,
    @IEditorService private readonly editors: IEditorService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @INotificationService private readonly notifications: INotificationService,
    @ICommandService private readonly commands: ICommandService,
    @ILogService private readonly log: ILogService,
    @IQuickInputService private readonly quickInput: IQuickInputService,
  ) {
    super(options, keybindings, menus, configuration, contexts, views, instantiation, opener, themes, hover);
    this._register(this.onDidChangeBodyVisibility(visible => this.surface?.setVisible(visible)));
    this._register(themes.onDidColorThemeChange(theme => this.surface?.setTheme(theme)));
  }
  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    container.style.height = '100%';
    this.surface = new WorkspacePanelSurface(container, this.editors, this.id, this.isBodyVisible(), this.notifications, this.commands,
      { menus: this.menus, instantiation: this.instantiation, quickInput: this.quickInput },
      this.hoverService, this.themes.getColorTheme(), message => this.log.error(message));
    if (this.id === workspaceTerminalViewId) this.registerTerminalDrop();
  }

  private registerTerminalDrop(): void {
    const document = this.element.ownerDocument;
    const clear = () => this.element.style.removeProperty('--bkyd-terminal-frame-pointer-events');
    // iframe 的拖放事件不冒泡到工作台。仅在拖动终端标签期间让面板接收命中。
    this._register(addDisposableListener(document, 'dragstart', (event: DragEvent) => {
      if (event.dataTransfer?.types.includes(terminalDragType) && draggedTerminalEditor()) {
        this.element.style.setProperty('--bkyd-terminal-frame-pointer-events', 'none');
      }
    }));
    this._register(addDisposableListener(document, 'dragend', clear, true));
    this._register(addDisposableListener(document, 'drop', clear, true));
    this._register(addDisposableListener(this.element, 'dragover', (event: DragEvent) => {
      if (!event.dataTransfer?.types.includes(terminalDragType) || !draggedTerminalEditor()) return;
      event.preventDefault();
      event.stopPropagation();
      event.dataTransfer.dropEffect = 'move';
    }));
    this._register(addDisposableListener(this.element, 'drop', (event: DragEvent) => {
      if (!event.dataTransfer?.types.includes(terminalDragType)) return;
      const source = draggedTerminalEditor();
      const group = source && this.groups.getGroup(source.groupId);
      if (!group || !source) return;
      event.preventDefault();
      event.stopPropagation();
      void this.moveTerminalHere(source.editor, group).catch((cause: unknown) =>
        this.notifications.error(cause instanceof Error ? cause : String(cause)));
    }));
  }

  async moveTerminalHere(editor: TerminalEditorInput, group: IEditorGroup): Promise<void> {
    const lifetime = createManagementTargetLifecycle(t('workbench.resource.accessChanged'));
    try {
      const route = editor.route;
      const entry = await editor.read(lifetime.signal);
      lifetime.check();
      if (!group.contains(editor)) return;
      if (editor.route !== route) throw new Error(t('workbench.resource.accessChanged'));
      const document = this.element.ownerDocument;
      const cancel = group.windowId === getWindowId(document.defaultView!) ? beginTerminalDisplayMove(
        document, terminalDisplayId(document, route, entry.resource_id, 'editor'), route, entry.resource_id, 'editor',
      ) : undefined;
      try {
        this.revealResource({ gatewayId: route.gateway_id, workspaceId: route.workspace_id,
          gatewayConnectionId: route.gateway_connection_id }, entry.resource_id, entry.retention_scope === 'thread');
        if (!await group.closeEditor(editor, { preserveFocus: true })) cancel?.();
      } catch (error) { cancel?.(); throw error; }
    } finally { lifetime.dispose(); }
  }
  override focus(): void { super.focus(); this.surface?.focus(); }
  revealResource(owner: WorkspaceRouteOwner, resourceId: string, temporary: boolean): void {
    if (!this.surface) throw new Error('工作区资源面板尚未挂载');
    this.surface.revealResource(owner, resourceId, temporary);
  }
  override dispose(): void { this.surface?.dispose(); super.dispose(); }
}

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.terminal.moveToPanel', title: { value: t('bottom.terminal.moveToPanel'), original: 'Move Terminal into Panel' },
      menu: { id: MenuId.EditorTitleContext, group: '2_backyard_terminal', when: ContextKeyExpr.equals('resourceScheme', terminalScheme) } });
  }

  async run(accessor: ServicesAccessor, ...args: unknown[]): Promise<void> {
    const views = accessor.get(IViewsService);
    const { groupedEditors } = resolveCommandsContext(args, accessor.get(IEditorService), accessor.get(IEditorGroupsService), accessor.get(IListService));
    const [source] = groupedEditors;
    const editor = source?.editors[0];
    if (!(editor instanceof TerminalEditorInput)) return;
    const view = await views.openView<WorkspacePanel>(workspaceTerminalViewId, true);
    if (!view) throw new Error(t('workbench.resource.panelUnavailable'));
    await view.moveTerminalHere(editor, source.group);
  }
});
