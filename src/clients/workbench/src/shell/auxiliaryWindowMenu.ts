import { t } from '../../../shared/core/i18n/index.js';
import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { managementGateway } from '../workspace/managementTarget.js';
import { addDisposableListener, getActiveElement, onDidUnregisterWindow } from '../../upstream/src/vs/base/browser/dom.js';
import { AnchorAlignment } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { DropdownMenuActionViewItem } from '../../upstream/src/vs/base/browser/ui/dropdown/dropdownActionViewItem.js';
import { HoverPosition } from '../../upstream/src/vs/base/browser/ui/hover/hoverWidget.js';
import { Separator, toAction, type IAction } from '../../upstream/src/vs/base/common/actions.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Disposable, DisposableStore, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { IActionViewItemService } from '../../upstream/src/vs/platform/actions/browser/actionViewItemService.js';
import { MenuId, MenuRegistry } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IContextMenuService, IContextViewService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { IListService } from '../../upstream/src/vs/platform/list/browser/listService.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { NEW_EMPTY_EDITOR_WINDOW_COMMAND_ID } from '../../upstream/src/vs/workbench/browser/parts/editor/editorCommands.js';
import { resolveCommandsContext } from '../../upstream/src/vs/workbench/browser/parts/editor/editorCommandsContext.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { IsAuxiliaryWindowContext } from '../../upstream/src/vs/workbench/common/contextkeys.js';
import { IAuxiliaryWindowService } from '../../upstream/src/vs/workbench/services/auxiliaryWindow/browser/auxiliaryWindowService.js';
import { IEditorGroupsService, type IAuxiliaryEditorPart } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { auxiliaryWindowConfiguration, auxiliaryWindowConfigurationSnapshot, observeAuxiliaryWindowConfiguration, onDidChangeAuxiliaryWindowConfiguration } from './auxiliaryWindowConfiguration.js';
import { closedAuxiliaryWindows, forgetClosedAuxiliaryWindow, sameAuxiliaryWindow, type AuxiliaryWindowIdentity, type AuxiliaryWindowState } from './auxiliaryWindowState.js';
import './auxiliaryWindowMenu.css';

const menuCommand = 'backyard.window.menu';
const menuClassName = 'backyard-auxiliary-window-menu';
const settingsCommand = 'backyard.window.settings';
const reopenCommand = 'backyard.window.reopenLast';
const moveToWindow = MenuId.for('BackyardMoveEditorToAuxiliaryWindow');
const newWindow = { id: NEW_EMPTY_EDITOR_WINDOW_COMMAND_ID, title: t('workbench.newAuxiliaryWindow') };
const windowMenu = { id: menuCommand, title: t('workbench.auxiliaryWindows.title'), icon: Codicon.multipleWindows };
for (const [order, command] of [
  newWindow,
  { id: reopenCommand, title: t('workbench.auxiliaryWindows.reopen') },
  { id: settingsCommand, title: t('workbench.auxiliaryWindows.settings') },
].entries()) {
  MenuRegistry.appendMenuItem(MenuId.MenubarViewMenu, { command, group: '2_appearance', order: 3 + order / 10 });
}

class AuxiliaryWindowMenu extends Disposable {
  private readonly moveMenu = this._register(new DisposableStore());
  private readonly observation = this._register(new MutableDisposable());
  private gatewayId?: string;
  private readonly opening = new Map<string, Promise<IAuxiliaryEditorPart>>();

  constructor(
    @IActionViewItemService actionViews: IActionViewItemService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IContextViewService views: IContextViewService,
    @IHoverService hover: IHoverService,
    @ICommandService private readonly commands: ICommandService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @IAuxiliaryWindowService private readonly windows: IAuxiliaryWindowService,
    @IStorageService private readonly storage: IStorageService,
  ) {
    super();
    this._register(actionViews.register(MenuId.TitleBarAdjacentCenter, menuCommand, (action, options) =>
      new DropdownMenuActionViewItem(action, { getActions: () => this.actions() }, menus, {
        ...options, classNames: ['codicon-multiple-windows', 'backyard-auxiliary-window-trigger'], menuClassName,
        anchorAlignmentProvider: () => AnchorAlignment.RIGHT,
      })));
    // 标题栏已在恢复阶段创建；先注册下拉渲染器，再让原生工具栏收到入口加入事件。
    this._register(MenuRegistry.appendMenuItem(MenuId.TitleBarAdjacentCenter, {
      command: windowMenu, when: IsAuxiliaryWindowContext.negate(),
    }));
    this._register(CommandsRegistry.registerCommand(menuCommand, () => {
      const anchor = getActiveElement();
      this.menus.showContextMenu({ getAnchor: () => anchor instanceof HTMLElement ? anchor : { x: 0, y: 0 },
        getActions: () => this.actions(), getMenuClassName: () => menuClassName, anchorAlignment: AnchorAlignment.RIGHT });
    }));
    const rowHovers = this._register(new DisposableStore());
    this._register(menus.onDidShowContextMenu(() => {
      const container = views.getContextViewElement();
      if (!container.classList.contains(menuClassName)) return;
      for (const row of container.querySelectorAll<HTMLElement>('.action-menu-item[role="menuitem"]')) {
        const label = row.querySelector<HTMLElement>('.action-label');
        if (!label?.textContent || label.scrollWidth <= label.clientWidth) continue;
        const options = { content: label.textContent, additionalClasses: ['backyard-auxiliary-window-name-hover'],
          position: { hoverPosition: HoverPosition.RIGHT },
          persistence: { hideOnHover: true, hideOnKeyDown: true } };
        rowHovers.add(hover.setupDelayedHover(row, options, { setupKeyboardEvents: false }));
        rowHovers.add(addDisposableListener(row, 'focus', () => hover.showDelayedHover({ ...options, target: row }, {})));
      }
    }));
    this._register(menus.onDidHideContextMenu(() => rowHovers.clear()));
    this._register(CommandsRegistry.registerCommand(settingsCommand, async () => {
      const gatewayId = (await workspaceContext.ensureReady()).gatewayId!;
      await commands.executeCommand('backyard.settings.openTarget', managementGateway('settings', gatewayId),
        { source_scope: 'gateway' }, { settingsCategory: 'auxiliaryWindows' });
    }));
    this._register(CommandsRegistry.registerCommand(reopenCommand, () => {
      const saved = this.latestClosed();
      if (saved) return this.open(saved.backyardIdentity, saved);
    }));
    this._register(groups.onDidCreateAuxiliaryEditorPart(() => this.updateWindows()));
    this._register(onDidUnregisterWindow(() => this.updateWindows()));
    this._register(onDidChangeAuxiliaryWindowConfiguration(() => this.updateWindows()));
    this._register(toDisposable(workspaceContext.subscribe(() => this.observeGateway())));
    this.observeGateway();
    this.updateWindows();
  }

  private observeGateway(): void {
    const id = workspaceContext.getSnapshot().gatewayId ?? undefined;
    if (id === this.gatewayId) return;
    this.gatewayId = id;
    const controller = new AbortController();
    this.observation.value = toDisposable(() => controller.abort());
    if (id) observeAuxiliaryWindowConfiguration(id, controller.signal);
  }

  private openParts(): IAuxiliaryEditorPart[] {
    return this.groups.parts.filter(part => this.windows.getWindow(part.windowId)) as IAuxiliaryEditorPart[];
  }

  private label(part: IAuxiliaryEditorPart, index: number): string {
    return auxiliaryWindowConfiguration(part.backyardIdentity)?.name ?? t('workbench.auxiliaryWindows.temporary', index + 1);
  }

  private summary(part: IAuxiliaryEditorPart): string {
    const count = part.groups.reduce((total, group) => total + group.count, 0);
    const editors = t('workbench.auxiliaryWindows.editorCount', count);
    return part.groups.length > 1 ? t('workbench.auxiliaryWindows.groupCount', part.groups.length, editors) : editors;
  }

  private focus(part: IAuxiliaryEditorPart): void {
    this.windows.getWindow(part.windowId)?.window.focus();
    part.activeGroup.focus();
  }

  private updateWindows(): void {
    const parts = this.openParts();
    this.moveMenu.clear();
    if (!parts.length) return;
    this.moveMenu.add(MenuRegistry.appendMenuItem(MenuId.EditorTitleContext, {
      submenu: moveToWindow, title: t('workbench.auxiliaryWindows.moveTo'), group: '2_backyard_window', order: 1,
    }));
    parts.forEach((part, index) => {
      if (part.backyardIdentity) part.setBackyardWindowTitle(auxiliaryWindowConfiguration(part.backyardIdentity)?.name ?? '');
      const id = 'backyard.window.moveTo.' + part.windowId;
      this.moveMenu.add(MenuRegistry.appendMenuItem(moveToWindow, {
        command: { id, title: this.label(part, index) }, order: index,
      }));
      this.moveMenu.add(CommandsRegistry.registerCommand(id, (accessor, ...args) => {
        const context = resolveCommandsContext(args, accessor.get(IEditorService), this.groups, accessor.get(IListService));
        const destination = this.openParts().find(candidate => candidate.windowId === part.windowId);
        if (!destination) throw new Error(t('workbench.auxiliaryWindows.closed'));
        for (const { group, editors } of context.groupedEditors) {
          if (this.groups.getPart(group) === destination) continue;
          if (!group.moveEditors(editors.map(editor => ({ editor })), destination.activeGroup)) {
            throw new Error(t('workbench.auxiliaryWindows.moveFailed'));
          }
        }
        this.focus(destination);
      }));
    });
  }

  private latestClosed(): AuxiliaryWindowState | undefined {
    const open = this.openParts();
    return closedAuxiliaryWindows(this.storage).find(({ backyardIdentity: identity }) => !identity ||
      (identity.gatewayId === this.gatewayId && !open.some(part => sameAuxiliaryWindow(part.backyardIdentity, identity))));
  }

  private async open(identity?: AuxiliaryWindowIdentity, saved?: AuxiliaryWindowState): Promise<void> {
    const existing = identity && this.openParts().find(part => sameAuxiliaryWindow(part.backyardIdentity, identity));
    if (existing) return this.focus(existing);
    // 已移除的名称不能重新成为共享窗口；仅「重开上一个」可将原布局作为临时窗口打开。
    if (identity && !auxiliaryWindowConfiguration(identity) && !saved) return;
    const key = JSON.stringify(identity ?? null);
    let creating = this.opening.get(key);
    if (!creating) {
      const previous = saved ?? (identity && closedAuxiliaryWindows(this.storage).find(item => sameAuxiliaryWindow(item.backyardIdentity, identity)));
      creating = this.groups.createAuxiliaryEditorPart({ ...previous, backyardIdentity: auxiliaryWindowConfiguration(identity) ? identity : undefined })
        .then(part => {
          if (previous) forgetClosedAuxiliaryWindow(this.storage, previous);
          return part;
        }).finally(() => this.opening.delete(key));
      this.opening.set(key, creating);
    }
    this.focus(await creating);
  }

  private actions(): IAction[] {
    const parts = this.openParts();
    const { published, failure } = auxiliaryWindowConfigurationSnapshot();
    const closed = this.latestClosed();
    const controls: IAction[] = [
      toAction({ id: newWindow.id, label: newWindow.title, run: () => this.commands.executeCommand(newWindow.id) }),
      toAction({ id: reopenCommand, label: t('workbench.auxiliaryWindows.reopen'), enabled: Boolean(closed),
        run: () => this.commands.executeCommand(reopenCommand) }),
      toAction({ id: settingsCommand, label: t('workbench.auxiliaryWindows.settings'), run: () => this.commands.executeCommand(settingsCommand) }),
    ];
    const choices = parts.map((part, index) => {
      const label = this.label(part, index);
      return toAction({ id: 'focus.' + part.windowId, label: label + ' · ' + this.summary(part), tooltip: label, run: () => {
        if (!this.windows.getWindow(part.windowId)) throw new Error(t('workbench.auxiliaryWindows.closed'));
        this.focus(part);
      } });
    });
    if (published) for (const [id, profile] of Object.entries(published.windows)) {
      const identity = { gatewayId: published.gateway_id, id };
      if (!parts.some(part => sameAuxiliaryWindow(part.backyardIdentity, identity))) {
        choices.push(toAction({ id, label: profile.name, tooltip: profile.name, run: () => this.open(identity) }));
      }
    }
    if (failure) choices.push(toAction({ id: 'unavailable', label: t('workbench.auxiliaryWindows.unavailable'), tooltip: errorSummary(failure), enabled: false, run: () => {} }));
    return choices.length ? [...controls, new Separator(), ...choices] : controls;
  }
}

registerWorkbenchContribution2('backyard.auxiliaryWindowMenu', AuxiliaryWindowMenu, WorkbenchPhase.AfterRestored);
