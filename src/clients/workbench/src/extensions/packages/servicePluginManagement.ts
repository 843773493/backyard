import { errorDiagnostic, errorMessage, errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { failureSummary } from '../../../../shared/core/failurePresentation.js';
import { copyTextToClipboard } from '../../../../web/src/utils/clipboard.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { append, $, clearNode } from '../../../upstream/src/vs/base/browser/dom.js';
import { ViewPane, type IViewPaneOptions } from '../../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { IKeybindingService } from '../../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { IContextMenuService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService } from '../../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IViewDescriptorService } from '../../../upstream/src/vs/workbench/common/views.js';
import { IInstantiationService, type ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IOpenerService } from '../../../upstream/src/vs/platform/opener/common/opener.js';
import { IThemeService } from '../../../upstream/src/vs/platform/theme/common/themeService.js';
import { IHoverService } from '../../../upstream/src/vs/platform/hover/browser/hover.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { IProgressService, type IProgressRunner } from '../../../upstream/src/vs/platform/progress/common/progress.js';
import type { PluginInventoryResultDTO, PluginRuntimeStatusDTO, PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { gateway } from '../../workspace/agentApi.js';
import { createManagementTargetLifecycle, managementGateway, onDidChangeExtensionManagementTarget, selectManagementTarget } from '../../workspace/managementTarget.js';
import { ManagementTargetSelect } from '../../workspace/managementTargetSelect.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';

import { manageConfig, setPluginBindings, type Scope } from '../../settings/sources/pluginConfiguration.js';

import { PluginScope, pluginActions, pluginStateLabel, pluginIcon, pluginDescription } from './pluginScope.js';
import { channelNames, gatewayRuntimePackages, installedPluginGroups, pluginDisplayVersion, type InstalledPlugin } from './pluginInventory.js';
import { PluginEditorInput } from './pluginEditor.js';
import { recommendPlugins, installPluginAcquisition, installPackageFromView, uninstallPackageFromView, pluginGatewayLabel } from './pluginInstallation.js';
import { updatePlugins } from './pluginUpdates.js';
import { browseSharedPlugins } from './pluginSharing.js';
import { cleanupBundledPlugins } from './pluginCleanup.js';
import type { IViewsService } from '../../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { IEditorService, SIDE_GROUP } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { DisposableStore } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { SettingsEditor2Input } from '../../../upstream/src/vs/workbench/services/preferences/common/preferencesEditorInput.js';
import { captureSettingsLocation } from '../../settings/sources/editor.js';
import type { ISettingsEditorOptions } from '../../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { IEditorGroupsService } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { Action } from '../../../upstream/src/vs/base/common/actions.js';
import { ActionBar } from '../../../upstream/src/vs/base/browser/ui/actionbar/actionbar.js';
import { InputBox } from '../../../upstream/src/vs/base/browser/ui/inputbox/inputBox.js';
import { addDisposableListener } from '../../../upstream/src/vs/base/browser/dom.js';
import { ILayoutService } from '../../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { appendSearchTrigger, SearchDropdown, type SearchDropdownChoice } from '../../controls/searchDropdown.js';
import { IContextViewService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { defaultInputBoxStyles } from '../../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { WorkbenchList } from '../../../upstream/src/vs/platform/list/browser/listService.js';
import '../../../upstream/src/vs/workbench/contrib/extensions/browser/media/extension.css';
import '../../../upstream/src/vs/workbench/contrib/extensions/browser/media/extensionsWidgets.css';
import '../../../upstream/src/vs/workbench/contrib/extensions/browser/media/extensionActions.css';
import './plugins.css';
const pluginRowHeight = 96;

type PluginScopeChoice = SearchDropdownChoice & { scope: Scope; workspaceId?: string };

/** 原 Extensions Viewlet 中展示 Gateway 自有插件模型，不伪造 IExtension 或 Gallery 对象。 */
export class ServicePluginPackagesView extends ViewPane {
  // openView 会先触发可见性刷新。显式跳转在设置目标和范围后统一读取。
  private static revealing?: AbortSignal;
  static async revealGateway(views: IViewsService, signal: AbortSignal) {
    this.revealing = signal;
    try { return await views.openView<ServicePluginPackagesView>('backyard.views.extensionPackages', true); }
    finally { if (this.revealing === signal) this.revealing = undefined; }
  }

  private scope: Scope = 'workspace';
  private content: HTMLElement | undefined;
  private feedback: HTMLElement | undefined;
  private workspaceTarget: GatewayWorkspaceRequestTarget | undefined;
  private refreshRevision = 0;
  private refreshProgress: IProgressRunner | undefined;
  private searchInput: InputBox | undefined;
  private query = '';
  private controls: HTMLElement | undefined;
  private state: PluginScope | undefined;
  private updating = false;
  private readonly packageActions = this._register(new DisposableStore());
  private readonly rememberedWorkspaces = new Map<string, string>();
  private useInitialWorkspace = true;
  private targetSelector: ManagementTargetSelect | undefined;
  private scopeTrigger?: ReturnType<typeof appendSearchTrigger>;
  private readonly scopeMenu: SearchDropdown;
  private scopeChoices: PluginScopeChoice[] = [];
  private readonly lists: WorkbenchList<InstalledPlugin>[] = [];
  private bodyWidth = 0;
  private get runtimeStatus(): PluginRuntimeStatusDTO | undefined { return this.state?.runtime; }

  constructor(options: IViewPaneOptions, @IKeybindingService keybindings: IKeybindingService,
    @IContextMenuService private readonly pluginMenus: IContextMenuService, @IConfigurationService configuration: IConfigurationService,
    @IContextKeyService contextKeys: IContextKeyService, @IViewDescriptorService descriptors: IViewDescriptorService,
    @IInstantiationService instantiation: IInstantiationService, @IOpenerService opener: IOpenerService,
    @IThemeService theme: IThemeService, @IHoverService private readonly controlHover: IHoverService,
    @IQuickInputService private readonly quickInput: IQuickInputService,
    @INotificationService private readonly notifications: INotificationService,
    @ICommandService private readonly commands: ICommandService,
    @IProgressService private readonly progress: IProgressService,
    @IDialogService private readonly dialogs: IDialogService,
    @IEditorService private readonly editors: IEditorService,
    @IContextViewService private readonly contextView: IContextViewService,
    @ILayoutService private readonly workbenchLayout: ILayoutService) {
    super(options, keybindings, pluginMenus, configuration, contextKeys, descriptors, instantiation, opener, theme, controlHover);
    this.scopeMenu = this._register(new SearchDropdown(workbenchLayout));
    this._register(onDidChangeExtensionManagementTarget(() => {
      this.stopRuntimeStatus();
      this.refreshRevision++;
      this.workspaceTarget = undefined;
      this.scopeChoices = [];
      this.scopeMenu.close();
      if (this.scopeTrigger) {
        this.scopeTrigger.text.textContent = t('plugins.managementScope');
        this.scopeTrigger.button.disabled = true;
      }
      const gatewayId = workspaceContext.getSnapshot().gatewayId;
      this.targetSelector?.setCurrent(gatewayId ? managementGateway('extensions') : undefined);
      if (this.content) clearNode(this.content);
      void this.refresh();
    }));
    this._register(this.onDidChangeBodyVisibility(visible => {
      if (visible) void this.refresh();
      else { this.scopeMenu.close(); this.targetSelector?.stop(); this.refreshRevision++; this.stopRuntimeStatus(); this.refreshProgress?.done(); }
    }));
  }

  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    container.classList.add('service-plugin-packages-view');
    this.searchInput = this._register(new InputBox(append(container, $('.service-plugin-search')), this.contextView, {
      ariaLabel: t('plugins.searchInstalled'), placeholder: t('plugins.searchInstalled'), inputBoxStyles: defaultInputBoxStyles,
    }));
    this.searchInput.inputElement.type = 'search';
    this.searchInput.value = this.query;
    this._register(this.searchInput.onDidChange(value => void this.commands.executeCommand('workbench.extensions.search', value)
      .catch(error => this.notifications.error(error instanceof Error ? error : errorMessage(error)))));
    const controls = this.controls = append(container, $('.service-plugin-controls'));
    this.targetSelector = this._register(new ManagementTargetSelect(append(controls, $('.service-plugin-target')), this.workbenchLayout, this.controlHover,
      target => selectManagementTarget('extensions', target),
      error => this.notifications.error(error)));
    const scopeLabel = t('plugins.managementScope');
    const { button } = this.scopeTrigger = appendSearchTrigger(append(controls, $('.service-plugin-scope')), scopeLabel);
    button.disabled = true;
    this._register(addDisposableListener(button, 'click', () => {
      const targetKey = this.targetKey(managementGateway('extensions'));
      this.scopeMenu.toggle(button, {
        label: scopeLabel, searchLabel: t('workbench.workspace.search'),
        fixed: this.scopeChoices.filter(choice => choice.scope !== 'workspace'),
        items: this.scopeChoices.filter(choice => choice.scope === 'workspace'),
        selected: this.scope === 'workspace' ? this.workspaceTarget?.workspace_id : this.scope,
        onSelect: ({ id }) => {
          const choice = this.scopeChoices.find(item => item.id === id);
          const current = managementGateway('extensions');
          if (!choice || targetKey !== this.targetKey(current) ||
            choice.workspaceId && !workspaceContext.getSnapshot().workspaces.some(item =>
              item.gateway_id === current.gateway_id && item.workspace_id === choice.workspaceId)) {
            this.notifications.error(t('plugins.operationTargetChanged'));
            return;
          }
          if (this.scope === choice.scope && this.workspaceTarget?.workspace_id === choice.workspaceId) return;
          this.scope = choice.scope;
          if (choice.workspaceId) this.rememberedWorkspaces.set(targetKey, choice.workspaceId);
          if (this.content) clearNode(this.content);
          void this.refresh();
        },
      });
    }));
    const toolbar = this._register(new ActionBar(append(controls, $('div')), { focusOnlyEnabledItems: true }));
    this._register(toolbar.onDidRun(({ error }) => { if (error) this.notifications.error(error instanceof Error ? error : errorMessage(error)); }));
    const moreAction = this._register(new Action('plugins.manage', t('plugins.scopeMenu'), 'codicon codicon-ellipsis', true, () => {
      const target = { ...managementGateway('extensions') };
      const state = this.state;
      const scopeLabel = state && this.scopeChoices.find(choice => choice.scope === state.scope
        && choice.workspaceId === state.workspace?.workspace_id)?.label;
      const actions = [
        new Action('plugins.updateAll', t('plugins.updateAll'), undefined, Boolean(state?.inventory && scopeLabel) && !this.updating, async () => {
          if (!state?.inventory || !scopeLabel || state !== this.state || this.updating) return;
          this.updating = true;
          try {
            const checkSelection = () => {
              if (this.scope !== state.scope || this.workspaceTarget?.workspace_id !== state.workspace?.workspace_id
                || this.targetKey(managementGateway('extensions')) !== this.targetKey(state.target)) {
                throw new Error(t('plugins.operationTargetChanged'));
              }
            };
            await this.runTargetOperation(lifecycle => updatePlugins(state.target, state.scope, state.workspace, scopeLabel, lifecycle, checkSelection, {
              dialogs: this.dialogs, notifications: this.notifications, progress: this.progress, quickInput: this.quickInput,
            }), state.lifecycle.entryGatewayId);
          } finally { this.updating = false; }
        }),
        new Action('plugins.recommend', t('plugins.recommend.title'), undefined, Boolean(state?.inventory),
          () => this.runOperation(async () => {
            if (!state || state !== this.state) throw new Error(t('plugins.managementTargetChanged'));
            await recommendPlugins(state, this.quickInput, this.notifications, this.progress, async (packageId, version, pluginId, name) => {
              await this.editors.openEditor(new PluginEditorInput(state.target, state.workspace, state.scope, packageId, version, pluginId, name));
            });
          })),
        new Action('plugins.install', t('plugins.installPackage'), undefined, true,
          () => this.runOperation(() => this.commands.executeCommand('backyard.plugins.installPackage', target))),
        new Action('plugins.cleanupBundled', t('plugins.cleanupBundled'), undefined, Boolean(state?.inventory),
          () => this.runTargetOperation(lifecycle => cleanupBundledPlugins({
            gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id,
          }, this.dialogs, () => {
            lifecycle.check();
            if (this.targetKey(target) !== this.targetKey(managementGateway('extensions'))) {
              throw new Error(t('plugins.operationTargetChanged'));
            }
          }, lifecycle.signal), state?.lifecycle.entryGatewayId)),
      ];
      actions.push(new Action('plugins.sources', t('plugins.manageSources'), undefined, true,
        () => this.runOperation(() => this.commands.executeCommand('backyard.plugins.manageSources', target))));
      actions.push(new Action('plugins.sharing', t('plugins.share.manage'), undefined, true,
        () => this.runOperation(() => this.commands.executeCommand('backyard.plugins.manageSources', target, 'sharing'))));
      if (target.gateway_id === state?.lifecycle.entryGatewayId) {
        actions.push(new Action('plugins.browseShared', t('plugins.share.browse'), undefined, true,
          () => this.runOperation(() => browseSharedPlugins({ quickInput: this.quickInput, commands: this.commands,
            notifications: this.notifications, progress: this.progress }, target.gateway_id))));
      }
      this.pluginMenus.showContextMenu({ getAnchor: () => toolbar.domNode.querySelector<HTMLElement>('.action-item:last-child')!, getActions: () => actions,
        onHide: () => actions.forEach(action => action.dispose()) });
    }));
    toolbar.push(moreAction, { icon: true, label: false });
    this.content = append(container, $('.service-plugin-packages-content'));
    this.feedback = append(container, $('.service-plugin-feedback'));
    this.feedback.setAttribute('role', 'alert');
    this.feedback.hidden = true;
    void this.refresh();
  }

  get searchValue(): string { return this.query; }

  protected override layoutBody(height: number, width: number): void {
    super.layoutBody(height, width);
    this.bodyWidth = width;
    this.searchInput?.layout();
    for (const list of this.lists) list.layout(list.length * pluginRowHeight, width);
  }

  async openScope(target: PluginTarget, scope: 'gateway' | 'workspace', signal?: AbortSignal): Promise<void> {
    const checkTarget = () => {
      const current = managementGateway('extensions');
      if (current.gateway_id !== target.gateway_id || current.gateway_connection_id !== target.gateway_connection_id) {
        throw new Error(t('plugins.managementTargetChanged'));
      }
    };
    checkTarget();
    if (scope !== this.scope && this.content) clearNode(this.content);
    this.scope = scope;
    this.search('');
    const loading = this.refresh();
    const revision = this.refreshRevision;
    const cancel = () => {
      if (revision !== this.refreshRevision) return;
      this.refreshRevision++;
      this.stopRuntimeStatus();
      if (this.content) clearNode(this.content);
      this.refreshProgress?.done();
    };
    signal?.addEventListener('abort', cancel, { once: true });
    try {
      await loading;
      checkTarget();
    } finally { signal?.removeEventListener('abort', cancel); }
  }

  async openPlugin(target: PluginTarget, packageId: string, version: string, pluginId: string, scope: 'gateway' | 'workspace'): Promise<void> {
    await this.openScope(target, scope);
    if (scope === 'workspace' && !this.workspaceTarget) throw new Error(t('plugins.chooseWorkspaceFirst'));
    await this.editors.openEditor(new PluginEditorInput(target, this.workspaceTarget, scope, packageId, version, pluginId, pluginId));
  }

  search(query: string): void {
    this.query = query;
    if (this.searchInput) this.searchInput.value = query;
    const otherView = /(?:^|\s)@(mcp|agentPlugins)(?:\s|$)/i.test(query);
    const wasVisible = this.content !== undefined && !this.content.hidden;
    if (this.controls) this.controls.hidden = otherView;
    if (this.content) this.content.hidden = otherView;
    if (otherView) { this.targetSelector?.stop(); this.refreshRevision++; this.stopRuntimeStatus(); this.refreshProgress?.done(); if (this.feedback) this.feedback.hidden = true; }
    else if (!otherView && !wasVisible && this.isBodyVisible()) void this.refresh();
    for (const section of this.content?.querySelectorAll<HTMLElement>('.service-plugin-package') ?? []) {
      section.hidden = !section.dataset.search?.includes(query.trim().toLocaleLowerCase());
    }
  }

  override dispose(): void {
    this.stopRuntimeStatus();
    this.packageActions.clear();
    this.lists.length = 0;
    this.refreshRevision++;
    this.content = undefined;
    this.refreshProgress?.done();
    this.feedback = undefined;
    super.dispose();
  }

  async refresh(): Promise<void> {
    if (ServicePluginPackagesView.revealing && !ServicePluginPackagesView.revealing.aborted) return;
    if (!this.content || !this.isBodyVisible() || this.content.hidden) return;
    this.stopRuntimeStatus();
    const revision = ++this.refreshRevision;
    const scope = this.scope;
    const container = this.content;
    container.inert = true;
    if (this.feedback) this.feedback.hidden = true;
    this.refreshProgress?.done();
    const progress = this.refreshProgress = this.getProgressIndicator().show(true, 800);
    try {
      await this.renderPackages(container, revision, scope);
    } catch (error) {
      if (revision !== this.refreshRevision || this.content !== container) return;
      this.stopRuntimeStatus();
      if (!this.isBodyVisible() || container.hidden) return;
      const feedback = this.feedback!;
      clearNode(feedback);
      feedback.hidden = false;
      append(feedback, $('span')).textContent = errorSummary(error);
      const copy = append(feedback, $('button.bkyd-error-action'));
      copy.textContent = t('shell.copyDiagnostic');
      copy.addEventListener('click', () => {
        void copyTextToClipboard(errorDiagnostic(error)).catch(copyError => this.notifications.error(copyError));
      });
      const retry = append(feedback, $('button.bkyd-error-action'));
      retry.textContent = t('plugins.retry');
      retry.addEventListener('click', () => void this.refresh());
    } finally {
      if (this.refreshProgress === progress) { progress.done(); this.refreshProgress = undefined; }
    }
  }

  private async runOperation(operation: () => Promise<void>): Promise<void> {
    const revision = this.refreshRevision;
    try { await operation(); }
    catch (error) {
      this.notifications.error(error instanceof Error ? error : errorMessage(error));
      if (revision === this.refreshRevision) await this.refresh();
    }
  }

  private async runTargetOperation(operation: (lifecycle: ReturnType<typeof createManagementTargetLifecycle>) => Promise<void>,
    expectedEntryGatewayId?: string): Promise<void> {
    await this.runOperation(async () => {
      const lifecycle = createManagementTargetLifecycle(t('plugins.operationTargetChanged'), expectedEntryGatewayId);
      try { lifecycle.check(); await operation(lifecycle); }
      finally { lifecycle.dispose(); }
    });
  }

  private stopRuntimeStatus(): void { this.state?.dispose(); this.state = undefined; }

  private updateRuntimeStatusPresentation(): void {
    const container = this.content;
    if (!container || !this.state) return;
    for (const row of container.querySelectorAll<HTMLElement>('[data-plugin-runtime-row]')) {
      const packageId = row.dataset.packageId;
      const pluginId = row.dataset.pluginId;
      if (!packageId || !pluginId) continue;
      const status = this.state.slot(packageId, pluginId);
      const output = row.querySelector<HTMLElement>('[data-plugin-runtime-value]');
      const themeIds: string[] | undefined = row.dataset.themeIds ? JSON.parse(row.dataset.themeIds) : undefined;
      row.title = themeIds ? this.state.summary(packageId, pluginId, false, themeIds)
        : this.state.label(packageId, pluginId, row.dataset.runtime === 'true');
      if (output) output.textContent = this.state.summary(packageId, pluginId, row.dataset.runtime === 'true', themeIds);
      const failure = row.querySelector<HTMLElement>('[data-plugin-runtime-error]');
      if (failure) {
        failure.hidden = !(status?.error || this.state.error);
        failure.textContent = status?.error || this.state.error ? errorSummary(status?.error ?? this.state.error) : '';
      }
    }
    const workspace = container.querySelector<HTMLElement>('[data-plugin-workspace-handoff]');
    if (workspace) {
      const state = this.runtimeStatus?.workspace_configurations.find(item => item.workspace_id === workspace.dataset.workspaceId);
      workspace.hidden = state?.state === 'ready';
      workspace.textContent = t('plugins.workspaceHandoffSummary', state ? pluginStateLabel(state.state) : t('plugins.notReceived'));
      workspace.title = failureSummary(t('plugins.workspaceHandoff', workspace.dataset.workspaceId, state ? pluginStateLabel(state.state) : t('plugins.notReceived'), state?.error ? ` · ${state.error}` : ''));
    }
  }

  private targetKey(target: PluginTarget): string { return JSON.stringify([target.gateway_id, target.gateway_connection_id]); }
  private renderScopeSelector(entryGatewayId: string, target: ReturnType<typeof managementGateway>, scope: Scope): void {
    const targetKey = this.targetKey(target);
    const workspaces = workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
    if (this.useInitialWorkspace && target.gateway_id === entryGatewayId && workspaces[0]) {
      this.rememberedWorkspaces.set(targetKey, workspaces[0].workspace_id);
    }
    this.useInitialWorkspace = false;
    const workspaceId = scope === 'workspace' ? this.rememberedWorkspaces.get(targetKey) : undefined;
    this.workspaceTarget = workspaceId && workspaces.some(item => item.workspace_id === workspaceId)
      ? { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id, workspace_id: workspaceId } : undefined;
    const choices: PluginScopeChoice[] = [
      { id: 'gateway', scope: 'gateway', label: t('plugins.scopeGatewayConfig') },
      { id: 'defaults', scope: 'defaults', label: t('plugins.scopeDefaultsConfig') },
      ...workspaces.map(item => ({ id: item.workspace_id, scope: 'workspace' as const, workspaceId: item.workspace_id, label: item.name,
        description: workspaces.some(other => other !== item && other.name === item.name) ? item.workspace_id : undefined })),
    ];
    this.scopeChoices = choices;
    if (this.scopeTrigger) {
      const label = choices.find(choice => choice.scope === scope && choice.workspaceId === this.workspaceTarget?.workspace_id)?.label
        ?? t(workspaces.length ? 'plugins.chooseWorkspace' : 'plugins.noWorkspaces');
      this.scopeTrigger.text.textContent = label;
      this.scopeTrigger.button.disabled = false;
      this.scopeTrigger.button.setAttribute('aria-label', `${t('plugins.managementScope')} · ${label}`);
    }
  }

  private async renderPackages(container: HTMLElement, revision: number, scope: Scope): Promise<void> {
    await workspaceContext.ensureReady();
    if (revision !== this.refreshRevision) return;
    const entryGatewayId = workspaceContext.getSnapshot().gatewayId;
    if (!entryGatewayId) throw new Error(t('plugins.gatewayNotReady'));
    const target = managementGateway('extensions');
    this.targetSelector?.setCurrent(target);
    this.targetSelector?.start();
    this.renderScopeSelector(entryGatewayId, target, scope);
    const workspace = this.workspaceTarget;
    if (scope === 'workspace' && !workspace) { this.packageActions.clear(); this.lists.length = 0; clearNode(container); container.inert = false; append(container, $('p')).textContent = t('plugins.chooseWorkspaceFirst'); return; }
    const pluginTarget: PluginTarget = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id };
    const state = this.state = new PluginScope(scope, pluginTarget, workspace, this.configurationService);
    const [inventory] = await Promise.all([
      gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory', { method: 'POST', target: pluginTarget, signal: state.lifecycle.signal, body: JSON.stringify(pluginTarget) }),
      state.load(),
    ]);
    if (this.content !== container || revision !== this.refreshRevision) return;
    const packageVersions = (value: PluginInventoryResultDTO) => JSON.stringify([value.runtime_catalog, value.packages.map(item =>
      [item.manifest?.package_id, item.manifest?.version, item.digest, item.bundled_state])]);
    state.observeInventory(inventory);
    let renderedPackages = packageVersions(inventory);
    const boundVersions = () => JSON.stringify(state.bindings);
    let renderedVersions = boundVersions();
    this.drawPackages(container, state, inventory, entryGatewayId);
    state.onDidChange(() => {
      if (state !== this.state || !state.inventory) return;
      const packages = packageVersions(state.inventory), bindings = boundVersions();
      if (bindings !== renderedVersions || packages !== renderedPackages) {
        renderedPackages = packages;
        renderedVersions = bindings;
        this.drawPackages(container, state, state.inventory, entryGatewayId);
      } else this.updateRuntimeStatusPresentation();
    });
  }

  private drawPackages(container: HTMLElement, state: PluginScope, inventory: PluginInventoryResultDTO, entryGatewayId: string): void {
    const { scope, target: pluginTarget, workspace, runtime, bindings: scopeBindings } = state;
    const target = pluginTarget;
    const scrollTop = container.scrollTop;
    this.packageActions.clear();
    this.lists.length = 0;
    clearNode(container);
    container.inert = false;
    if (scope === 'defaults') append(container, $('p')).textContent = t('plugins.defaultsFutureOnly');
    if (workspace) {
      const handoff = runtime!.workspace_configurations.find(item => item.workspace_id === workspace.workspace_id);
      const summary = append(container, $('p'));
      summary.setAttribute('aria-label', t('plugins.workspaceHandoffAria'));
      summary.dataset.pluginWorkspaceHandoff = 'true';
      summary.dataset.workspaceId = workspace.workspace_id;
      summary.hidden = handoff?.state === 'ready';
      summary.textContent = t('plugins.workspaceHandoffSummary', handoff ? pluginStateLabel(handoff.state) : t('plugins.notReceived'));
      summary.title = failureSummary(t('plugins.workspaceHandoff', workspace.workspace_id, handoff ? pluginStateLabel(handoff.state) : t('plugins.notReceived'), handoff?.error ? ` · ${handoff.error}` : ''));
    }
    const pluginScope = scope === 'gateway' ? 'gateway' : 'workspace';
    const bindings = scopeBindings.filter(item => scope === 'workspace'
      ? item.workspace_id === workspace?.workspace_id : item.workspace_id == null);
    const sections = new Map<string, HTMLElement>();
    if (scope === 'gateway') {
      for (const error of inventory.runtime_catalog?.errors ?? []) {
        append(container, $('p', { role: 'alert' })).textContent = t('plugins.runtimeArtifactError', error);
      }
      for (const { manifest, digest, installed } of gatewayRuntimePackages(inventory)) {
        const section = append(container, $('section.service-plugin-package'));
        sections.set(manifest.package_id, section);
        const platforms = manifest.plugins.map(channelNames).filter(Boolean).join(' · ');
        section.dataset.search = [manifest.package_id, manifest.name, manifest.version, platforms].join(' ').toLocaleLowerCase();
        const heading = append(section, $('h3'));
        append(heading, $('span')).textContent = manifest.name;
        const availability = installed ? t('plugins.runtimeInstalled') : t('plugins.runtimeAvailable');
        append(section, $('p')).textContent = [availability, pluginDisplayVersion(manifest.version), platforms].filter(Boolean).join(' · ');
        if (installed) continue;
        const bar = this.packageActions.add(new ActionBar(append(heading, $('div'))));
        const install = this.packageActions.add(new Action('plugin.runtime.install', t('plugins.runtimeInstall'), undefined, true,
          () => this.runTargetOperation(async lifecycle => {
            install.enabled = false;
            try {
              await installPluginAcquisition(pluginTarget, { runtime_digest: digest, path: '', development_directory: false,
                artifact: undefined }, this.progress, this.notifications, () => { lifecycle.check(); state.lifecycle.check(); });
            } finally { install.enabled = true; }
          }, entryGatewayId)));
        bar.push(install, { icon: false, label: true });
      }
    }
    for (const group of installedPluginGroups(inventory, bindings, pluginScope)) {
      const { manifest } = group;
      const matching = group.plugins.map(item => item.plugin);
      if (!matching.length) continue;
      const packageSection = sections.get(manifest.package_id) ?? append(container, $('section.service-plugin-package'));
      packageSection.dataset.search = [packageSection.dataset.search, manifest.package_id, manifest.name, manifest.description,
        ...group.plugins.flatMap(({ plugin }) => [plugin.id, plugin.name, channelNames(plugin)])].join(' ').toLocaleLowerCase();
      const packageHeading = packageSection.querySelector('h3') ?? append(packageSection, $('h3'));
      if (!packageHeading.firstChild) append(packageHeading, $('span')).textContent = manifest.name;
      packageHeading.title = manifest.package_id;
      const packageMenu = append(packageHeading, $('div'));
      const packageBar = this.packageActions.add(new ActionBar(packageMenu));
      const openVersion = async (pluginId?: string) => {
        const versions = group.versions.filter(item => item.plugins.some(plugin => plugin.instance_scope === pluginScope && (!pluginId || plugin.id === pluginId)));
        const packageBindings = bindings.filter(binding => binding.package_id === manifest.package_id && (!pluginId || binding.plugin_id === pluginId));
        const versionItems = versions.map(manifest => {
          const boundPlugins = manifest.plugins.filter(plugin => packageBindings.some(binding =>
            binding.package_version === manifest.version && binding.plugin_id === plugin.id));
          const isBound = boundPlugins.length > 0;
          const isBundled = manifest.version === group.bundledVersion;
          const version = pluginDisplayVersion(manifest.version);
          const status = isBound ? t('plugins.boundVersion') : isBundled ? t('plugins.bundledVersion') : undefined;
          const label = version === manifest.version ? version : status ?? version;
          const description = [label === version ? status : version, isBound && isBundled ? t('plugins.bundledVersion') : undefined,
            !pluginId && boundPlugins.length < packageBindings.length ? boundPlugins.map(plugin => plugin.name).join(', ') : undefined]
            .filter(Boolean).join(' · ');
          return { label, description, order: isBound ? 0 : isBundled ? 1 : 2, manifest };
        }).sort((left, right) => left.order - right.order);
        const history = versionItems.filter(item => item.order === 2 && group.historicalVersions.has(item.manifest.version));
        const choices: { label: string; description?: string; manifest?: typeof manifest }[] =
          versionItems.filter(item => !history.includes(item));
        if (history.length) choices.push({ label: t('plugins.bundledVersionHistory') });
        const selected = await this.quickInput.pick(choices, { title: t('plugins.installedVersions'), placeHolder: manifest.name }, state.lifecycle.token);
        if (!selected) return;
        const selectedManifest = selected.manifest ?? (await this.quickInput.pick(history.map(item => ({
          label: item.label, description: item.manifest.version, manifest: item.manifest,
        })), { title: t('plugins.bundledVersionHistory'), placeHolder: manifest.name, matchOnDescription: true }, state.lifecycle.token))?.manifest;
        if (!selectedManifest) return;
        const plugins = selectedManifest.plugins.filter(plugin => plugin.instance_scope === pluginScope && (!pluginId || plugin.id === pluginId));
        const plugin = plugins.length === 1 ? plugins[0] : (await this.quickInput.pick(plugins.map(plugin => ({ label: plugin.name, plugin })),
          { title: manifest.name }, state.lifecycle.token))?.plugin;
        if (!plugin) return;
        state.lifecycle.check();
        await this.editors.openEditor(new PluginEditorInput(pluginTarget, workspace, scope, manifest.package_id, selectedManifest.version, plugin.id, plugin.name));
      };
      const packageActions: Action[] = [];
      if (group.versions.length > 1) packageActions.push(new Action('plugin.package.versions', t('plugins.installedVersions'), undefined, true,
        () => openVersion().catch(error => this.notifications.error(error instanceof Error ? error : errorMessage(error)))));
      const followsApplication = manifest.plugins.some(plugin => plugin.workspace_host_contract_version !== undefined);
      const configurable = group.plugins.filter(({ plugin }) => plugin.workspace_host_contract_version === undefined
        && (plugin.runtime || !plugin.contributes?.themes.length));
      const batchButtons = (configurable.length ? [true, false] : []).map(enabled => {
        const button = new Action(`plugin.package.${enabled}`, enabled ? t('plugins.enableAll') : t('plugins.disableAll'), undefined, true, () => this.runTargetOperation(async lifecycle => {
          batchButtons.forEach(item => { item.enabled = false; });
          try {
            const batchBindings = configurable.map(item => ({ package_id: manifest.package_id, plugin_id: item.plugin.id,
              package_version: state.binding(manifest.package_id, item.plugin.id)?.package_version
                ?? item.manifest.version, enabled }));
            const excluded = manifest.plugins.filter(plugin => plugin.instance_scope !== pluginScope || (!plugin.runtime && Boolean(plugin.contributes?.themes.length)));
            const owner = `Gateway ${target.gateway_id}${target.gateway_connection_id ? t('plugins.connectionSuffix', target.gateway_connection_id) : ''} · ${scope}${workspace ? t('plugins.workspaceSuffix', workspace.workspace_id) : ''}`;
            const confirmation = await this.dialogs.confirm({ message: t('plugins.confirmBatch', enabled ? t('plugins.enableAction') : t('plugins.disableAction'), manifest.package_id),
              detail: t('plugins.batchDetail', owner, configurable.map(({ plugin }) => plugin.id).join(t('plugins.listSeparator')), batchBindings.map(binding => `${binding.plugin_id}@${binding.package_version}`).join(t('plugins.listSeparator')), excluded.map(plugin => t('plugins.scopeEntry', plugin.id, plugin.instance_scope)).join(t('plugins.listSeparator')) || t('plugins.none'))
                + (scope === 'defaults' ? t('plugins.defaultsOnly') : t('plugins.independentCommits')),
              primaryButton: enabled ? t('plugins.enableAll') : t('plugins.disableAll') });
            if (!confirmation.confirmed) return;
            lifecycle.check();
            const results = await setPluginBindings(scope, target, workspace, this.quickInput,
              batchBindings,
              enabled, lifecycle.check, lifecycle.token, lifecycle.signal);
            if (!results) return;
            await state.refreshBindings();
            let current: PluginRuntimeStatusDTO | undefined, readError: string | undefined;
            if (scope !== 'defaults') {
              try {
                lifecycle.check();
                current = await gateway.request<PluginRuntimeStatusDTO>('/api/gateway/service-plugins/status',
                  { method: 'POST', target: pluginTarget, body: JSON.stringify(pluginTarget) });
                lifecycle.check();
              }
              catch (error) { readError = errorMessage(error); }
            }
            const lines = results.map(({ binding: item, configuration }) => {
              const actual = current?.plugins.find(slot => slot.gateway_id === target.gateway_id && slot.binding?.package_id === item.package_id
                && slot.binding.plugin_id === item.plugin_id && slot.binding.package_version === item.package_version
                && (scope === 'workspace' ? slot.binding.workspace_id === workspace?.workspace_id : slot.binding.workspace_id == null));
              const state = scope === 'defaults' ? t('plugins.defaultsChanged') : readError ? t('plugins.runtimeReadFailed', readError)
                : actual ? `${actual.binding?.enabled ? t('plugins.enabled') : t('plugins.disabled')} · ${actual.declarative ? t('plugins.declarative') : pluginStateLabel(actual.state)}${actual.error ? ` · ${actual.error}` : ''}${actual.instance ? t('plugins.instanceSuffix', actual.instance.instance_id) : ''}` : t('plugins.runtimeUnpublished');
              return t('plugins.batchResult', owner, item.package_id, item.plugin_id, item.package_version, typeof configuration === 'string' ? configuration : errorDiagnostic(configuration), state);
            });
            await this.dialogs.info(t('plugins.batchResultsTitle'), lines.join('\n\n'));
          } finally { batchButtons.forEach(item => { item.enabled = true; }); }
        }, entryGatewayId));
        packageActions.push(button);
        return button;
      });
      if (!followsApplication) packageActions.push(new Action('plugin.package.install', t('plugins.reinstall'), undefined, true, () => this.runOperation(() => installPackageFromView(
        this.quickInput, this.notifications, this.progress, pluginTarget, entryGatewayId))));
      const removable = inventory.packages.filter(item => item.manifest?.package_id === manifest.package_id
        && (!followsApplication || item.bundled_state !== 'current'));
      const uninstall = new Action('plugin.package.uninstall', t('plugins.uninstallWholePackage'), undefined, true, async () => {
        uninstall.enabled = false;
        try {
          const selected = removable.length === 1 ? removable[0] : (await this.quickInput.pick(
            removable.map(item => ({ label: item.manifest?.version ?? '', description: item.installation_id, item })),
            { title: t('plugins.uninstallWholePackage'), placeHolder: manifest.name }, state.lifecycle.token))?.item;
          if (selected?.manifest) await this.runTargetOperation(lifecycle => uninstallPackageFromView(
            this.quickInput, this.notifications, pluginTarget, manifest.package_id, selected.manifest!.version,
            selected.installation_id, lifecycle), entryGatewayId);
        } finally { uninstall.enabled = true; }
      });
      if (removable.length) packageActions.push(uninstall);
      else uninstall.dispose();
      const packageAction = this.packageActions.add(new Action('plugins.package.manage', t('plugins.managePlugin', manifest.name), 'codicon codicon-ellipsis', true,
        () => this.pluginMenus.showContextMenu({ getAnchor: () => packageMenu, getActions: () => packageActions })));
      packageBar.push(packageAction, { icon: true, label: false });
      for (const action of packageActions) this.packageActions.add(action);
      const listContainer = append(packageSection, $('.service-plugin-package-list'));
      const list = this.packageActions.add(this.instantiationService.createInstance(WorkbenchList<InstalledPlugin>, 'ServicePluginPackages', listContainer,
        { getHeight: () => pluginRowHeight, getTemplateId: () => 'plugin' }, [{
          templateId: 'plugin',
          renderTemplate: (container: HTMLElement) => ({ container, disposables: new DisposableStore() }),
          renderElement: (item: InstalledPlugin, _index: number, template: { container: HTMLElement; disposables: DisposableStore }) => {
            template.disposables.clear(); clearNode(template.container);
            const { plugin, manifest } = item;
            const row = append(template.container, $('.extension-list-item'));
            const icon = append(append(row, $('.icon-container')), $('.extension-icon'));
            append(icon, $(`span.codicon.${pluginIcon(plugin)}`)).setAttribute('aria-hidden', 'true');
            const body = append(row, $('.details'));
            row.dataset.pluginRuntimeRow = 'true';
            row.dataset.packageId = manifest.package_id;
            row.dataset.pluginId = plugin.id;
            row.dataset.packageVersion = manifest.version;
            const themeIds = !plugin.runtime && plugin.contributes?.themes.length ? plugin.contributes.themes.map(theme => theme.id) : undefined;
            if (themeIds) row.dataset.themeIds = JSON.stringify(themeIds);
            row.title = themeIds ? state.summary(manifest.package_id, plugin.id, false, themeIds)
              : state.label(manifest.package_id, plugin.id, Boolean(plugin.runtime || plugin.workspace_host_contract_version));
            row.dataset.workspaceId = scope === 'workspace' ? workspace?.workspace_id ?? '' : '';
            row.dataset.scope = scope;
            row.dataset.runtime = String(Boolean(plugin.runtime || plugin.workspace_host_contract_version));
            const header = append(append(body, $('.header-container')), $('.header'));
            const open = append(header, $('span.name'));
            open.textContent = plugin.name;
            const platforms = channelNames(plugin);
            append(body, $('.description.ellipsis')).textContent = platforms
              ? [t('plugins.installedPackage'), pluginDisplayVersion(manifest.version), platforms].join(' · ')
              : pluginDescription(plugin, manifest);
            const footer = append(body, $('.footer'));
            const publisher = append(footer, $('.publisher-container.ellipsis'));
            const gearBar = template.disposables.add(new ActionBar(footer));
            const gear = template.disposables.add(new Action('plugins.plugin.manage', t('plugins.managePlugin', plugin.name), 'extension-action icon codicon codicon-gear', true, () => {
              const actions = pluginActions(state, manifest, plugin, this.quickInput, this.notifications, this.commands);
              if (group.versions.filter(item => item.plugins.some(candidate => candidate.id === plugin.id && candidate.instance_scope === pluginScope)).length > 1) actions.push(new Action('plugin.versions', t('plugins.installedVersions'), undefined, true, () => openVersion(plugin.id).catch(error => this.notifications.error(error instanceof Error ? error : errorMessage(error)))));
              this.pluginMenus.showContextMenu({ getAnchor: () => footer, getActions: () => actions,
                onHide: () => actions.forEach(action => action.dispose()) });
            }));
            gearBar.push(gear, { icon: true, label: false });
            const runtimeValue = append(publisher, $('span.publisher-name'));
            runtimeValue.dataset.pluginRuntimeValue = 'true';
            runtimeValue.textContent = state.summary(manifest.package_id, plugin.id, Boolean(plugin.runtime || plugin.workspace_host_contract_version), themeIds);
            const failure = append(body, $('span'));
            failure.dataset.pluginRuntimeError = 'true';
            failure.setAttribute('role', 'alert');
            failure.hidden = true;
          },
          disposeTemplate: (template: { disposables: DisposableStore }) => template.disposables.dispose(),
        }], { multipleSelectionSupport: false, setRowLineHeight: false, horizontalScrolling: false, openOnSingleClick: true,
          accessibilityProvider: { getWidgetAriaLabel: () => manifest.name, getAriaLabel: (item: InstalledPlugin) => item.plugin.name },
          keyboardNavigationLabelProvider: { getKeyboardNavigationLabel: (item: InstalledPlugin) => item.plugin.name },
        }));
      this.packageActions.add(list.onDidOpen(event => {
        if (!event.element) return;
        const { plugin, manifest } = event.element;
        void this.editors.openEditor(new PluginEditorInput(pluginTarget, workspace, scope, manifest.package_id, manifest.version, plugin.id, plugin.name), event.editorOptions, event.sideBySide ? SIDE_GROUP : undefined)
          .catch(error => this.notifications.error(error instanceof Error ? error : errorMessage(error)));
      }));
      this.lists.push(list);
      list.splice(0, 0, group.plugins);
      list.layout(group.plugins.length * pluginRowHeight, this.bodyWidth || container.clientWidth);
    }
    for (const binding of bindings) {
      const installed = inventory.packages.some(pkg => pkg.manifest?.package_id === binding.package_id
        && pkg.manifest.version === binding.package_version
        && pkg.manifest.plugins.some(plugin => plugin.id === binding.plugin_id && plugin.instance_scope === pluginScope));
      if (installed) continue;
      const section = append(container, $('section.service-plugin-package'));
      section.dataset.search = `${binding.package_id} ${binding.plugin_id} ${binding.package_version}`.toLocaleLowerCase();
      section.setAttribute('aria-label', t('plugins.missingManifestAria'));
      append(section, $('h3')).textContent = `${binding.package_id}/${binding.plugin_id}@${binding.package_version}`;
      append(section, $('p')).textContent = `${pluginGatewayLabel(target)} · ${scope}${workspace ? t('plugins.workspaceSuffix', workspace.workspace_id) : ''}`;
      append(section, $('p')).textContent = t('plugins.missingManifest');
      const row = append(section, $('article'));
      row.dataset.pluginRuntimeRow = 'true';
      row.dataset.packageId = binding.package_id;
      row.dataset.pluginId = binding.plugin_id;
      row.dataset.workspaceId = workspace?.workspace_id ?? '';
      row.dataset.scope = scope;
      // 未取得原声明时不能将插件误报为纯声明插件。
      row.dataset.runtime = 'true';
      row.dataset.initialRuntimeValue = t('plugins.defaultRuntimeVersion', binding.enabled ? t('plugins.enabledOnCreate') : t('plugins.disabledOnCreate'), binding.package_version);
      const status = state.slot(binding.package_id, binding.plugin_id);
      const runtimeText = append(row, $('p'));
      runtimeText.dataset.pluginRuntimeValue = 'true';
      runtimeText.textContent = scope === 'defaults' ? row.dataset.initialRuntimeValue
        : state.label(binding.package_id, binding.plugin_id, true);
      const failure = append(row, $('p'));
      failure.dataset.pluginRuntimeError = 'true';
      failure.hidden = !status?.error;
      failure.textContent = status?.error ? failureSummary(status.error) : '';
      this.renderInstanceLog(row, target, status?.log_id, state.lifecycle.signal);
      const install = append(section, $('button'));
      install.textContent = t('plugins.installMissing');
      install.addEventListener('click', () => void this.runOperation(() => installPackageFromView(
        this.quickInput, this.notifications, this.progress, pluginTarget, entryGatewayId)));
      const unbind = append(section, $('button')) as HTMLButtonElement;
      unbind.textContent = scope === 'defaults' ? t('plugins.removeFromDefaults') : t('plugins.unbindScope');
      unbind.addEventListener('click', () => {
        unbind.disabled = true;
        void this.runTargetOperation(async lifecycle => {
          await manageConfig(scope, target, workspace, this.quickInput, this.notifications,
            binding, null, false, undefined, lifecycle.check, lifecycle.token, lifecycle.signal);
          await state.refreshBindings();
        }, entryGatewayId).finally(() => { unbind.disabled = false; });
      });
    }
    this.search(this.query);
    container.scrollTop = scrollTop;
    this.updateRuntimeStatusPresentation();
    if (!inventory.packages.length && !bindings.length) append(container, $('p')).textContent = t('plugins.noPackages', '');
  }

  private renderInstanceLog(container: HTMLElement, target: PluginTarget, logId: string | undefined, signal: AbortSignal): void {
    if (!logId) return;
    const logs = append(container, $('button')) as HTMLButtonElement;
    logs.textContent = t('plugins.viewInstanceLog');
    logs.addEventListener('click', () => {
      logs.disabled = true;
      void this.commands.executeCommand('backyard.output.openLog', { ...target, log_id: logId })
        .catch(error => { if (!signal.aborted) this.notifications.error(error instanceof Error ? error : String(error)); })
        .finally(() => { if (!signal.aborted) logs.disabled = false; });
    });
  }

}

/** 下载源仍编辑 Gateway 正式来源；数组覆盖、预检和保存由原 Settings owner 负责。 */
export async function manageServicePluginSources(accessor: ServicesAccessor, explicitTarget?: PluginTarget, section: 'sources' | 'sharing' = 'sources'): Promise<void> {
  const parent = accessor.get(IInstantiationService), editors = accessor.get(IEditorService);
  const groups = accessor.get(IEditorGroupsService), groupId = groups.activeGroup.id;
  const lifecycle = createManagementTargetLifecycle(t('plugins.settingsTargetChanged'));
  const target = explicitTarget ? { ...explicitTarget, name: explicitTarget.gateway_id,
    connection_kind: explicitTarget.gateway_id === lifecycle.entryGatewayId ? 'local' : 'remote_gateway' } : managementGateway('extensions');
  try {
    const captured = await captureSettingsLocation(parent, lifecycle.token, target, {});
    lifecycle.check();
    if (!groups.getGroup(groupId)) throw new Error(t('workbench.settings.originGroupClosed'));
    const options: ISettingsEditorOptions = { pinned: true, query: 'plugins.' + section + '.entries' };
    if (captured) await editors.openEditor(parent.createInstance(SettingsEditor2Input, captured.location, captured.document), { ...options, sourceGroup: groupId });
  } finally { lifecycle.dispose(); }
}
