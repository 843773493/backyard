import { FileTreeOptions, FileTreePreferenceContext, type FileTreePreferences } from '../../../web/src/components/workspace/fileTree/FileTreePreferences.js';
import { fileTreePreferences } from './treeActions.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { t } from '../../../shared/core/i18n/index.js';
import { createElement, useMemo } from 'react';
import { MutableDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ViewPane, type IViewPaneOptions } from '../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IViewDescriptorService } from '../../upstream/src/vs/workbench/common/views.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorResolverService } from '../../upstream/src/vs/workbench/services/editor/common/editorResolverService.js';
import TooltipButton from '../../../web/src/components/overlays/TooltipButton.js';
import WorkspaceFileTreeWithFavorites from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeWithFavorites.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { ReactSurface } from '../react/surface.js';
import type { ShowFileTreeMenu } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import { registerFileDropTarget } from '../resources/fileDrop.js';
import { showFileTreeMenu } from '../resources/fileOpenMenu.js';
import { IWorkspaceBrowser } from './browseWorkspace.js';
import { gitFileTreeDecorations } from './gitDecorations.js';
import { workspaceFileUri, workspaceFileEditorInput, workspaceFileSource } from './workspaceFiles.js';
import workspaceStyles from '../../../web/src/styles/workspace/workspaceDialogs.css?text';
import fileTreeStyles from '../../../web/src/styles/workspace/fileTree.css?text';
import layoutStyles from '../../../web/src/styles/foundation/workbenchLayout.css?text';
import surfaceStyles from '../../../web/src/styles/foundation/panelShared.css?text';
import menuStyles from '../../../web/src/styles/session/agentSessionsPanel.css?text';
import filesStyles from './filesView.css?text';

export const filesViewId = 'backyard.workspace.files';

const keepSearchOpen = () => {};

function BrowseFiles({ browser, visible, decorateGit, activeFile, reveal, pick, open, menu, reportStatus }: {
  reportStatus: (message: string) => void;
  browser: IWorkspaceBrowser; visible: boolean; decorateGit: boolean; activeFile?: string;
  reveal?: { path: string; missing: () => void };
  pick: (anchor: HTMLButtonElement) => void; open: (path: string, pinned: boolean) => void;
  menu: ShowFileTreeMenu;
}) {
  const { target, targetLabel, selectedKey, requestKey, selectionError, status, gitError } = browser.state;
  const decorations = useMemo(() => decorateGit && status ? gitFileTreeDecorations(status) : undefined, [decorateGit, status]);
  const control = <div className="files-workspace-controls">
    <TooltipButton type="button" className="button-with-icon files-workspace-select" aria-haspopup="listbox" aria-expanded={false}
      tooltip={target ? `${targetLabel} · ${target.gateway_id}` : t('workbench.files.selectWorkspace')}
      onClick={event => pick(event.currentTarget)}>
      <span className="codicon codicon-folder-opened" aria-hidden="true" />
      <span>{targetLabel ?? t('workbench.files.selectWorkspace')}</span>
      <span className="codicon codicon-chevron-down" aria-hidden="true" />
    </TooltipButton>
    <FileTreeOptions />
    {gitError && <PanelFeedback message={gitError} retry={() => browser.retry(selectedKey)} />}
  </div>;
  if (!target || target.starting || !selectedKey || !requestKey || selectionError) return <div className="browse-workspace-files">{control}
    <div className="files-workspace-status" role={selectionError ? 'alert' : 'status'}>
      {selectionError ?? t(target?.starting ? 'gateway.workspace.startingWorkspace' : 'workbench.files.loading')}
    </div>
  </div>;
  return <div className="browse-workspace-files"><WorkspaceFileTreeWithFavorites key={JSON.stringify([requestKey, target.backend_generation])} active={visible} apiPort={0}
    workspaceId={requestKey} workspaceName={target.name} activeFilePath={reveal?.path ?? activeFile ?? null} reveal={reveal} searchOpen
    collapseVersion={0} expandedPaths={browser.expanded(selectedKey)}
    onExpandedPathsChange={paths => browser.storeExpanded(selectedKey, paths)}
    workspaceControls={control} searchWorkspace decorations={decorations} onCloseSearch={keepSearchOpen}
    registerFileDropTarget={registerFileDropTarget}
    onOpenFile={(node, pinned) => open(node.path, Boolean(pinned))} showFileTreeMenu={menu} onStatusChange={reportStatus}
  /></div>;
}

export class WorkspaceFilesView extends ViewPane {
  private surface?: ReactSurface;
  private readonly preferences: FileTreePreferences;
  private readonly observation = this._register(new MutableDisposable());
  private reveal?: { ownerKey: string; path: string; missing: () => void };

  private readonly reportStatus = (message: string) => {
    this.notifications.status(message, { hideAfter: 2400 });
  };

  constructor(options: IViewPaneOptions,
    @IKeybindingService keybindings: IKeybindingService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IConfigurationService private readonly workbenchConfiguration: IConfigurationService,
    @IContextKeyService contexts: IContextKeyService,
    @IViewDescriptorService views: IViewDescriptorService,
    @IInstantiationService private readonly services: IInstantiationService,
    @IOpenerService opener: IOpenerService,
    @IThemeService theme: IThemeService,
    @IHoverService hover: IHoverService,
    @IWorkspaceBrowser private readonly browser: IWorkspaceBrowser,
    @IEditorService private readonly editors: IEditorService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @IEditorResolverService private readonly resolver: IEditorResolverService,
    @INotificationService private readonly notifications: INotificationService,
  ) {
    super({ ...options, minimumBodySize: 220 }, keybindings, menus, workbenchConfiguration, contexts, views, services, opener, theme, hover);
    this.preferences = services.invokeFunction(fileTreePreferences);
    this._register(this.onDidChangeBodyVisibility(visible => this.observe(visible)));
    this._register(browser.onDidChange(() => this.renderTree()));
    this._register(workbenchConfiguration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration('git.decorations.enabled')) this.renderTree();
    }));
    this._register(editors.onDidActiveEditorChange(() => {
      this.reveal = undefined;
      if (this.isBodyVisible()) this.renderTree();
    }));
  }

  revealFile(ownerKey: string, path: string): void {
    if (ownerKey !== this.browser.state.selectedKey) throw new Error(t('workbench.managementTarget.accessChanged'));
    this.reveal = { ownerKey, path, missing: () => this.notifications.warn(t('workbench.files.revealMissing', path)) };
    this.renderTree();
  }

  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    this.surface = this._register(this.services.createInstance(ReactSurface, container, [workspaceStyles, layoutStyles, fileTreeStyles, surfaceStyles, menuStyles, filesStyles], undefined));
    this.observe(this.isBodyVisible());
  }

  private observe(visible: boolean): void {
    if (visible && !this.observation.value) this.observation.value = this.browser.observe();
    if (!visible) { this.observation.clear(); this.browser.closeWorkspaceMenu(); }
    this.renderTree();
  }

  private renderTree(): void {
    const target = this.browser.state.target;
    if (this.reveal?.ownerKey !== this.browser.state.selectedKey) this.reveal = undefined;
    const owner = target && { ...gatewayWorkspaceOwner(target), gatewayConnectionId: this.browser.state.gatewayConnectionId };
    const editor = this.editors.activeEditor?.resource;
    const current = editor?.scheme === 'backyard-file' && workspaceFileSource(editor);
    this.surface?.render(<FileTreePreferenceContext.Provider value={this.preferences}>{createElement(BrowseFiles, {
      reportStatus: this.reportStatus,
      browser: this.browser, visible: this.isBodyVisible(),
      decorateGit: this.workbenchConfiguration.getValue<boolean>('git.decorations.enabled') !== false,
      activeFile: current && current.gatewayId === owner?.gatewayId && current.workspaceId === owner?.workspaceId ? current.path : undefined,
      reveal: this.reveal,
      pick: anchor => void this.browser.showWorkspaceMenu(anchor).catch(error => this.notifications.error(error)),
      open: (path, pinned) => {
        const root = resourceFileRootUri(path);
        if (!owner || !root) return this.notifications.error(t('workbench.fileMenu.rootMissing'));
        const group = this.groups.activeGroup.id;
        void workspaceFileEditorInput({ resource: workspaceFileUri(owner, path, root), options: { pinned, sourceGroup: group } }, this.resolver)
          .then(input => { if (this.groups.getGroup(group)) return this.editors.openEditor(input, group); })
          .catch(error => this.notifications.error(error));
      },
      menu: request => {
        if (!owner) throw new Error(t('workbench.fileMenu.rootMissing'));
        return showFileTreeMenu(request, owner, this.menus, this.editors, this.groups, this.services, this.groups.activeGroup);
      },
    })}</FileTreePreferenceContext.Provider>);
  }

  override focus(): void { super.focus(); this.surface?.focus('.files-tree-search input'); }
}
