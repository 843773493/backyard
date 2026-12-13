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
import { WorkspacePanelSurface } from './workspacePanelView.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';

export class WorkspacePanel extends ViewPane {
  private surface?: WorkspacePanelSurface;
  constructor(options: IViewPaneOptions,
    @IKeybindingService keybindings: IKeybindingService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IConfigurationService configuration: IConfigurationService,
    @IContextKeyService contexts: IContextKeyService,
    @IViewDescriptorService views: IViewDescriptorService,
    @IInstantiationService instantiation: IInstantiationService,
    @IOpenerService opener: IOpenerService,
    @IThemeService private readonly themes: IThemeService,
    @IHoverService hover: IHoverService,
    @IEditorService private readonly editors: IEditorService,
    @INotificationService private readonly notifications: INotificationService,
    @ICommandService private readonly commands: ICommandService,
    @ILogService private readonly log: ILogService,
  ) {
    super(options, keybindings, menus, configuration, contexts, views, instantiation, opener, themes, hover);
    this._register(this.onDidChangeBodyVisibility(visible => this.surface?.setVisible(visible)));
    this._register(themes.onDidColorThemeChange(theme => this.surface?.setTheme(theme)));
  }
  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    container.style.height = '100%';
    this.surface = new WorkspacePanelSurface(container, this.editors, this.id, this.isBodyVisible(), this.notifications, this.commands, this.menus, this.hoverService, this.themes.getColorTheme(), message => this.log.error(message));
  }
  override focus(): void { super.focus(); this.surface?.focus(); }
  revealResource(owner: WorkspaceRouteOwner, resourceId: string, temporary: boolean): void {
    if (!this.surface) throw new Error('工作区资源面板尚未挂载');
    this.surface.revealResource(owner, resourceId, temporary);
  }
  override dispose(): void { this.surface?.dispose(); super.dispose(); }
}
