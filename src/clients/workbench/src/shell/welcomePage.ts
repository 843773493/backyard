import { $, addDisposableListener, reset } from '../../upstream/src/vs/base/browser/dom.js';
import { DisposableStore, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { IResourceEditorInput } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { isResourceEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import type { IAnythingQuickAccessProviderRunOptions } from '../../upstream/src/vs/workbench/contrib/search/common/search.js';
import type { IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { IHistoryService } from '../../upstream/src/vs/workbench/services/history/common/history.js';
import { ILifecycleService, LifecyclePhase } from '../../upstream/src/vs/workbench/services/lifecycle/common/lifecycle.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { ModelPlanDirectory } from '../../../web/src/api/workspaceDirectories.js';
import { ThreadInput } from '../sessions/threadInput.js';
import type { SearchInvocationOptions } from '../search/target.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import './welcomePage.css';

export function mountWelcomePage(container: HTMLElement, startup: HTMLElement, services: {
  commands: ICommandService;
  editor: IEditorService;
  group: IEditorGroup;
  history: IHistoryService;
  instantiation: IInstantiationService;
  notifications: INotificationService;
  quickInput: IQuickInputService;
  openGuide(): Promise<void>;
  layout(): void;
}) {
  const disposables = new DisposableStore();
  const recentDisposables = disposables.add(new DisposableStore());
  const { commands, editor, group, history, notifications } = services;
  const execute = (id: string) => () => commands.executeCommand(id);
  const icon = (name: string) => $('span.codicon.codicon-' + name, { 'aria-hidden': 'true' });
  const button = (label: string, symbol: string, action: () => unknown, style = '', store = disposables) => {
    const element = $('button.backyard-welcome-button' + style, { type: 'button' }, icon(symbol), $('span', {}, label));
    store.add(addDisposableListener(element, 'click', () => {
      Promise.resolve().then(action).catch(error => notifications.error(error));
    }));
    return element;
  };

  const selectWorkspace = execute('backyard.quickAccess.workspaces');
  const workspaceName = $('strong');
  const workspaceStatus = $('span.backyard-welcome-status', { role: 'status' });
  const switchWorkspace = button(t('welcome.switchWorkspace'), 'arrow-swap', selectWorkspace);
  const create = { label: t('navigation.sessions.new'), icon: 'add', run: execute('backyard.sessions.createSession') };
  const choose = { label: t('welcome.selectWorkspace'), icon: 'folder', run: selectWorkspace };
  const connections = { label: t('welcome.manageConnections'), icon: 'remote', run: execute('backyard.gateway.connections') };
  const models = { label: t('welcome.configureModels'), icon: 'settings-gear', run: execute('backyard.settings.modelsProviders') };
  let primaryAction = create;
  const primary = button(create.label, create.icon, () => {
    if (primary.getAttribute('aria-disabled') !== 'true') return primaryAction.run();
  }, '.primary');
  const search = button(t('navigation.search.sessions'), 'search', execute('backyard.quickAccess.sessions'));
  const fileOptions: SearchInvocationOptions & IAnythingQuickAccessProviderRunOptions = { filesOnly: true, searchGroup: group.id };
  const files = button(t('welcome.openFile'), 'go-to-file', () => services.quickInput.quickAccess.show('', { providerOptions: fileOptions }));
  const recentList = $('ul');
  const recent = $('section.backyard-welcome-recent', {}, $('h2', {}, t('welcome.recentSessions')), recentList);
  const actions = $('section.backyard-welcome-start', {},
    $('h2', {}, t('welcome.start')),
    $('.backyard-welcome-actions', {}, primary, search, files));
  const settings = $('section.backyard-welcome-resources', {},
    $('h2', {}, t('welcome.settingsAndHelp')),
    $('.backyard-welcome-settings', {},
      button(t('workbench.settings.modelsProviders'), 'settings-gear', models.run),
      button(t('welcome.agents'), 'organization', execute('backyard.settings.agents')),
      button('Gateway', 'remote', connections.run),
      button(t('welcome.guide'), 'book', () => services.openGuide())));
  const footer = $('footer.backyard-welcome-footer', {}, startup);
  const page = $('article.backyard-welcome', {},
    $('header.backyard-welcome-header', {},
      $('h1', {}, 'Backyard'),
      $('.backyard-welcome-workspace', {},
        icon('folder'), $('.backyard-welcome-workspace-name', {}, workspaceName, workspaceStatus), switchWorkspace)),
    $('.backyard-welcome-content', {}, actions, recent),
    settings, footer);
  reset(container, page);

  let shown: { input: IResourceEditorInput | ThreadInput; title: string }[] = [];
  const render = () => {
    const state = workspaceContext.getSnapshot();
    const workspace = state.workspaces.find(item => gatewayWorkspaceKey(item) === state.activeId);
    const offline = workspace?.status === 'offline';
    if (workspace) {
      const remote = workspace.remote_gateways[0];
      const target = workspace.connection_kind === 'local' ? t('welcome.local')
        : remote?.ssh_config_host || remote?.name || remote?.host || workspace.gateway_id;
      workspaceName.textContent = t('welcome.workspacePath', target, workspace.name);
    } else {
      workspaceName.textContent = t(state.loading && !state.error ? 'welcome.loadingWorkspace' : 'welcome.noWorkspace');
    }
    const status = state.error ?? (workspace?.starting ? t('gateway.workspace.startingWorkspace')
      : offline ? t('gateway.runtime.offlineOrError') : '');
    workspaceStatus.textContent = status;
    workspaceStatus.hidden = !status;
    switchWorkspace.hidden = !workspace;

    const modelPlans = workspace && !state.loading && !offline
      ? ModelPlanDirectory.peekLoaded(0, workspace) : undefined;
    const action = state.error || offline ? connections : !workspace ? choose : modelPlans?.plans.length === 0 ? models : create;
    if (action !== primaryAction) {
      primaryAction = action;
      reset(primary, icon(action.icon), $('span', {}, action.label));
    }
    // 加载期间保持控件及焦点，直接在工作区数据就绪后切换主操作。
    primary.setAttribute('aria-disabled', String(state.loading && !state.error));
    search.hidden = files.hidden = !workspace || offline || Boolean(state.error);

    const next: typeof shown = [];
    const sessions = new Set<string>();
    if (workspace && !state.loading && !state.error && !offline) {
      for (const input of history.getHistory()) {
        if (input.resource?.scheme !== 'backyard-thread') continue;
        if (!(input instanceof ThreadInput) && !isResourceEditorInput(input)) continue;
        if (input instanceof ThreadInput && (input.isDisposed() || !input.restorable)) continue;
        const { gatewayId, workspaceId, sessionId, threadId } = ThreadInput.ownerFromResource(input.resource);
        if (gatewayId !== workspace.gateway_id || workspaceId !== workspace.workspace_id || sessions.has(sessionId)) continue;
        sessions.add(sessionId);
        const title = input instanceof ThreadInput ? input.latestSession?.title ?? input.getName() : input.label ?? threadId;
        next.push({ input, title });
        if (next.length === 3) break;
      }
    }
    if (shown.length !== next.length || next.some(({ input, title }, index) => input !== shown[index].input || title !== shown[index].title)) {
      recentDisposables.clear();
      reset(recentList, ...next.map(({ input, title }) => {
        if (input instanceof ThreadInput) recentDisposables.add(input.onDidChangeLabel(render));
        const open = () => input instanceof ThreadInput ? editor.openEditor(input, { pinned: true }, group)
          : editor.openEditor({ ...input, options: { ...input.options, pinned: true } }, group);
        return $('li', {}, button(title, 'comment-discussion', open, '', recentDisposables));
      }));
      shown = next;
    }
    recent.hidden = shown.length === 0;
    services.layout();
  };
  disposables.add(toDisposable(workspaceContext.subscribe(render)));
  // 等原生历史记录本次切换，再读取 MRU。
  disposables.add(editor.onDidActiveEditorChange(() => queueMicrotask(() => {
    if (!disposables.isDisposed) render();
  })));
  disposables.add(editor.onDidEditorsChange(render));
  render();
  const { lifecycle, views } = services.instantiation.invokeFunction(accessor => ({
    lifecycle: accessor.get(ILifecycleService), views: accessor.get(IViewsService),
  }));
  // 侧栏在恢复后仍隐藏时，由现有工作区镜像完成一次初始化。
  void lifecycle.when(LifecyclePhase.Restored).then(() => {
    const { loading } = workspaceContext.getSnapshot();
    if (!disposables.isDisposed && loading && !views.isViewVisible('backyard.sessions')) return workspaceContext.refresh();
  }).catch(error => notifications.error(error));
  return { footer, dispose: () => disposables.dispose() };
}
