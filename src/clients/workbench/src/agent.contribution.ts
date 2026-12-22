import { Registry } from '../upstream/src/vs/platform/registry/common/platform.js';
import { t } from '../../shared/core/i18n/index.js';
import actionTitles from '../../shared/core/i18n/actionTitles.en.json';
import { SyncDescriptor } from '../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { Extensions as ViewExtensions, IViewsRegistry, IViewContainersRegistry, ViewContainerLocation } from '../upstream/src/vs/workbench/common/views.js';
import { VIEW_CONTAINER } from '../upstream/src/vs/workbench/contrib/files/browser/explorerViewlet.js';
import { ArchivedSessionsPane, SessionNavigation } from './sessions/navigation/sessionNavigation.js';
import { ViewPaneContainer } from '../upstream/src/vs/workbench/browser/parts/views/viewPaneContainer.js';
import { Codicon } from '../upstream/src/vs/base/common/codicons.js';
import { WorkspacePanel } from './panels/workspacePanel.js';
import { WorkspaceFilesView, filesViewId } from './workspace/filesView.js';
import './workspace/sourceControl.js';
import { PortsView } from './ports/view.js';
import './panels/workspaceOutput.js';
import './panels/gatewayServiceViews.js';
import { registerManagedBackendCommands } from './workspace/managedBackendCommands.js';
import { registerAction2, Action2 } from '../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IViewsService } from '../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { McpServersListView } from '../upstream/src/vs/workbench/contrib/mcp/browser/mcpServersView.js';
import './panels/workspacePanelState.js';
import './workspace/workspaceIdentityRecovery.js';
import './workspace/workspaceFileLabels.js';
import './shell/developmentRuntime.js';
import './shell/installationUpdate.js';
import './shell/localData.js';
import './search/searchService.js';
import './settings/sources/commands.js';

registerManagedBackendCommands();

const views = Registry.as<IViewsRegistry>(ViewExtensions.ViewsRegistry);
// 原生文件树替换为走工作区 owner、按层读取的共享文件树。
const replaceFileViews = () => {
  const fileViews = views.getViews(VIEW_CONTAINER).filter(view => ['workbench.explorer.fileView', 'workbench.explorer.emptyView'].includes(view.id));
  if (fileViews.length) views.deregisterViews(fileViews, VIEW_CONTAINER);
};
replaceFileViews();
views.onViewsRegistered(events => { if (events.some(event => event.viewContainer.id === VIEW_CONTAINER.id)) queueMicrotask(replaceFileViews); });
views.registerViews([{
  id: 'backyard.sessions', name: { value: t('workbench.view.sessions'), original: actionTitles['workbench.view.sessions'] }, ctorDescriptor: new SyncDescriptor(SessionNavigation),
  order: 0, canToggleVisibility: true, canMoveView: true, collapsed: false,
}, {
  id: filesViewId, name: { value: t('workspace.editor.files'), original: 'Files' },
  ctorDescriptor: new SyncDescriptor(WorkspaceFilesView),
  order: 1, canToggleVisibility: true, canMoveView: true, collapsed: true,
}, {
  id: 'backyard.archivedSessions', name: { value: t('thread.archive.sessions'), original: actionTitles['thread.archive.sessions'] },
  ctorDescriptor: new SyncDescriptor(ArchivedSessionsPane),
  order: 1.5, canToggleVisibility: true, canMoveView: true, collapsed: true,
}], VIEW_CONTAINER);

const persistentTasks = Registry.as<IViewContainersRegistry>(ViewExtensions.ViewContainersRegistry).registerViewContainer({
  id: 'backyard.persistentTasks', title: { value: t('workbench.view.persistentTasks'), original: actionTitles['workbench.view.persistentTasks'] }, icon: Codicon.checklist,
  ctorDescriptor: new SyncDescriptor(ViewPaneContainer, ['backyard.persistentTasks', { mergeViewWithContainerWhenSingleView: true }]),
  storageId: 'backyard.persistentTasks', order: 6, hideIfEmpty: true,
}, ViewContainerLocation.Panel);
views.registerViews([{
  id: 'backyard.persistentTasks.tasks', name: { value: t('workbench.view.persistentTasks'), original: actionTitles['workbench.view.persistentTasks'] },
  canToggleVisibility: true, canMoveView: true, ctorDescriptor: new SyncDescriptor(WorkspacePanel),
  openCommandActionDescriptor: { id: 'backyard.persistentTasks.focus', title: { value: t('workbench.view.openPersistentTasks'), original: actionTitles['workbench.view.openPersistentTasks'] } },
}], persistentTasks);

// 终端沿用原生容器与打开动作；输出直接使用原生视图及通道注册。
const containers = Registry.as<IViewContainersRegistry>(ViewExtensions.ViewContainersRegistry);
for (const [kind, containerId, titleKey] of [
  ['terminal', 'terminal', 'workbench.view.workspaceTerminal'],
] as const) {
  const container = containers.get(containerId);
  if (!container) throw new Error(t('workbench.view.upstreamPanelMissing', containerId));
  const original = views.getView(containerId);
  if (original) {
    views.deregisterViews([original], container);
  }
  views.registerViews([{
    id: `backyard.workspace.${kind}`, name: { value: t(titleKey), original: actionTitles[titleKey] }, order: -1,
    canToggleVisibility: true, canMoveView: true,
    ctorDescriptor: new SyncDescriptor(WorkspacePanel),
    openCommandActionDescriptor: original?.openCommandActionDescriptor,
  }], container);
}
registerAction2(class FocusWorkspaceTerminal extends Action2 {
  constructor() { super({ id: 'backyard.terminal.focus', title: { value: t('workbench.view.openWorkspaceTerminal'), original: actionTitles['workbench.view.openWorkspaceTerminal'] }, f1: false }); }
  async run(accessor: ServicesAccessor): Promise<void> {
    await accessor.get(IViewsService).openView('backyard.workspace.terminal', true);
  }
});
registerAction2(class FocusOutput extends Action2 {
  constructor() { super({ id: 'backyard.output.focus', title: { value: t('workbench.view.openWorkspaceOutput'), original: actionTitles['workbench.view.openWorkspaceOutput'] }, f1: false }); }
  async run(accessor: ServicesAccessor): Promise<void> { await accessor.get(IViewsService).openView('workbench.panel.output', true); }
});
for (const [kind, titleKey, openKey, icon, order] of [
  ['ports', 'workbench.view.ports', 'workbench.view.openPorts', Codicon.serverEnvironment, 4],
  ['mcp', 'workbench.view.mcp', 'workbench.view.openMcp', Codicon.plug, 7],
  ['browser', 'workbench.view.browser', 'workbench.view.openBrowser', Codicon.browser, 5],
  ['transfers', 'workbench.view.fileTransfers', 'workbench.view.openFileTransfers', Codicon.cloudUpload, 8],
] as const) {
  const id = `backyard.${kind}`;
  const container = containers.registerViewContainer({
    id, title: { value: t(titleKey), original: actionTitles[titleKey] }, icon, order,
    ctorDescriptor: new SyncDescriptor(ViewPaneContainer, [id, { mergeViewWithContainerWhenSingleView: true }]),
    storageId: id, hideIfEmpty: true,
  }, ViewContainerLocation.Panel);
  views.registerViews([{
    id: `${id}.view`, name: { value: t(titleKey), original: actionTitles[titleKey] },
    canToggleVisibility: true, canMoveView: true,
    ctorDescriptor: kind === 'ports' ? new SyncDescriptor(PortsView) : kind === 'mcp' ? new SyncDescriptor(McpServersListView) : new SyncDescriptor(WorkspacePanel),
    openCommandActionDescriptor: { id: `${id}.focus`, title: { value: t(openKey), original: actionTitles[openKey] } },
  }], container);
}
