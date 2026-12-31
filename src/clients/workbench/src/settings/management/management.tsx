import { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { UpdateSourceSettings } from './updateSourceSettings.js';
import { IStorageService } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { VaultSettings } from './vaultSettings.js';
import { chooseCredential } from '../secrets.js';
import { SaveStatus } from '../saveStatus.js';
import { Action, type IAction } from '../../../upstream/src/vs/base/common/actions.js';
import { Disposable, DisposableStore } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { ToolBar } from '../../../upstream/src/vs/base/browser/ui/toolbar/toolbar.js';
import { ActionViewItem } from '../../../upstream/src/vs/base/browser/ui/actionbar/actionViewItems.js';
import { ThemeIcon } from '../../../upstream/src/vs/base/common/themables.js';
import { IContextMenuService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { ILogService } from '../../../upstream/src/vs/platform/log/common/log.js';
import { IPreferencesService } from '../../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { ReactSurface } from '../../react/surface.js';
import { productStyles } from '../../react/productStyles.js';
import WarmConfirmProvider from '../../../../web/src/components/shell/WarmConfirmProvider.js';
import GatewaySettingsContent from '../../../../web/src/components/workspace/gateway/GatewaySettingsContent.js';
import { APPEARANCE_SETTING } from '../../../../web/src/theme/backgroundImage.js';
import { readAppearanceSettings, type BackgroundOverride } from '../../../../web/src/theme/appearance.js';
import { patchAppearanceBackground, updateAppearanceSettings } from '../../theme/appearanceConfiguration.js';
import { createManagementTargetLifecycle, listManagementTargets } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { gatewayWorkspaceKey, type GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { listGatewayWorkspaces } from '../../../../web/src/gatewayApi.js';
import type { GatewayWorkspaceList } from '../../../../web/src/types/backend.js';
import { errorDiagnostic, errorMessage } from '../../../../web/src/utils/errorMessage.js';
import type { SourceSettings } from '../sources/editor.js';
import { isAppearanceSection, settingsCategories, type ManagementPage, type SettingsCategory, type SettingsCategoryOptions } from '../categories.js';
import { settingsSourceScope } from '../sources/sourceOwner.js';
import { CompactionPolicyCatalog } from '../models/compactionPolicyCatalog.js';
import { AppearanceSettingsPage } from './appearanceSettings.js';
import { ReplyNotificationSettings } from '../../notifications/replyNotificationSettings.js';
import { captureAppearanceReadingState, type AppearanceReadingState } from './appearanceReadingState.js';
import { auxiliaryWindowSettings } from './auxiliaryWindowSettings.js';
import { networkSettings } from './networkSettings.js';
import { UserDataSettings } from './userDataSettings.js';
import { selectPluginTheme } from '../../extensions/packages/pluginThemes.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { getGatewayMaintenanceStatus, retryGatewayMaintenanceUnit, setGatewayMaintenancePaused } from '../../../../web/src/gatewayApi.js';
import { MaintenanceSettings } from '../../../../web/src/components/settings/MaintenanceSettings.js';
import { installedPluginGroups } from '../../extensions/packages/pluginInventory.js';
import { enableChannelPlugin } from '../sources/pluginConfiguration.js';
import type { ChannelPluginActions } from '../../../../web/src/components/workspace/gateway/channels/ChannelSettingsPage.js';
import appearanceStyles from './appearanceSettings.css?text';
import catalogStyles from '../models/compactionPolicyCatalog.css?text';
import styles from './management.css?text';
import './management.css';

const channelPlugins: ChannelPluginActions = {
  enable: enableChannelPlugin,
  installed: inventory => installedPluginGroups(inventory, [], 'gateway').flatMap(group => group.plugins.flatMap(({ plugin, manifest }) =>
    (plugin.contributes?.channels ?? []).map(({ id, ...channel }) => ({
      ...channel, runtime_state: 'installed', bundled: manifest.version === group.bundledVersion,
      identity: { package_id: manifest.package_id, package_version: manifest.version, plugin_id: plugin.id, provider_id: id },
    })))),
};

const pageCategory = { userData: 'userData', vault: 'vault', connections: 'connections', credentials: 'connections', appearance: 'client', notifications: 'client', updates: 'updates', channels: 'channels', network: 'network', auxiliaryWindows: 'auxiliaryWindows', maintenance: 'runtime' } as const;
const pageTitle = { vault: 'settings.category.vault', connections: 'gateway.control.connections', credentials: 'gateway.control.connectionsAndCredentials',
  appearance: 'settings.client.appearance', notifications: 'settings.notifications.title', updates: 'settings.updateSource.title',
  channels: 'channels.title', network: 'settings.category.network', auxiliaryWindows: 'workbench.auxiliaryWindows.title',
  userData: 'settings.category.userData', maintenance: 'settings.maintenance.title' } as const;

export interface ManagementViewState {
  page: keyof typeof pageCategory | null;
  appearance?: AppearanceReadingState;
}

function compactionCatalogTarget(source: SourceSettings | undefined, request: SettingsCategoryOptions,
  page: keyof typeof pageCategory | undefined): GatewayWorkspaceRequestTarget | undefined {
  const location = source?.location;
  if (page || request.settingsSection !== 'context' || !location?.workspace_id || !source) return undefined;
  const document = source.document;
  const uri = 'source_baseline' in document ? document.source_baseline[location.source_key]?.uri : undefined;
  if (settingsSourceScope(location, { layer: document.layer, uri }) !== 'workspace') return undefined;
  return { gateway_id: location.gateway_id, gateway_connection_id: location.gateway_connection_id, workspace_id: location.workspace_id };
}

/** 管理内容与配置树共用同一 Settings Pane；原生工具栏只切换内容，不再创建控制中心。 */
export class SettingsManagementView extends Disposable {
  private readonly surface: ReactSurface;
  private readonly toolbar: ToolBar;
  private readonly actions = this._register(new DisposableStore());
  private lifetime!: ReturnType<typeof createManagementTargetLifecycle>;
  private readonly ready: Promise<void>;
  private category: SettingsCategory = 'client';
  private source?: SourceSettings;
  private pluginJump?: AbortController;
  private page?: keyof typeof pageCategory;
  private request: SettingsCategoryOptions = {};
  private restoreAppearance?: AppearanceReadingState;
  private selectedAuxiliaryWindow?: string;
  private dialog?: 'ssh' | 'external-device';
  private revision = 0;
  private paneVisible = true;
  private readonly header = document.createElement('div');
  private readonly saveStatus = this._register(new SaveStatus());
  private saveAction?: Action;
  private readonly heading = document.createElement('h2');
  private readonly body = document.createElement('div');
  constructor(private readonly element: HTMLElement, private readonly visible: (active: boolean) => void,
    private readonly openBackgroundImages: () => void,
    private readonly importDefinitions: () => Promise<void>,
    private readonly openCategory: (category: SettingsCategory) => Promise<void>,
    private readonly layout: () => void,
    @IQuickInputService private readonly quick: IQuickInputService,
    @IStorageService private readonly storage: IStorageService,
    @ICommandService private readonly commands: ICommandService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @INotificationService private readonly notifications: INotificationService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IPreferencesService private readonly preferences: IPreferencesService,
    @ILogService private readonly log: ILogService,
    @IInstantiationService instantiation: IInstantiationService) {
    super();
    element.className = 'settings-management-view';
    this.header.className = 'settings-management-header';
    this.heading.className = 'settings-group-title-label settings-group-level-1';
    const toolbarContainer = document.createElement('div');
    toolbarContainer.className = 'settings-management-actions';
    this.header.append(this.heading, this.saveStatus.element, toolbarContainer);
    this.body.className = 'settings-management-body';
    element.append(this.header, this.body);
    this.toolbar = this._register(new ToolBar(toolbarContainer, menus, {
      actionViewItemProvider: (action, options) => action.id.startsWith('settings.management.') || action.id.endsWith('.save')
        ? new ActionViewItem(undefined, action, { ...options, icon: false, label: true }) : undefined,
    }));
    this.surface = this._register(instantiation.createInstance(ReactSurface, this.body, [...productStyles, styles, appearanceStyles, catalogStyles], message => log.error(message)));
    let observedHeight = -1;
    const resize = new ResizeObserver(() => {
      const height = element.offsetHeight;
      if (!element.classList.contains('is-inline') || height === observedHeight) return;
      observedHeight = height; this.layout();
    });
    resize.observe(element);
    this._register({ dispose: () => resize.disconnect() });
    this._register({ dispose: workspaceContext.subscribe(() => { if (this.page) this.render(); }) });
    this._register(configuration.onDidChangeConfiguration(event => { if (this.page === 'appearance' && event.affectsConfiguration(APPEARANCE_SETTING)) this.render(); }));
    this.ready = workspaceContext.ensureReady().then(() => {
      if (this._store.isDisposed) return;
      this.lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
      this._register(this.lifetime.token.onCancellationRequested(() => {
        if (this.page !== 'updates' && this.page !== 'notifications') this.hide();
        this.toolbar.setActions([]);
      }));
      this.updateActions(); this.render();
    });
    this.ready.catch(error => { if (!this._store.isDisposed) this.notifications.error(error); });
    this._register({ dispose: () => { this.pluginJump?.abort(); element.remove(); } });
  }
  get active(): boolean { return this.page !== undefined; }
  get viewState(): ManagementViewState {
    const appearance = this.page === 'appearance' && this.surface.content.querySelector<HTMLElement>('.appearance-settings');
    return { page: this.page ?? null, ...(appearance ? { appearance: captureAppearanceReadingState(appearance) } : {}) };
  }
  get headerHeight(): number { return this.element.style.display === 'none' ? 0 : this.element.offsetHeight; }
  show(category: SettingsCategory, source: SourceSettings | undefined, request: SettingsCategoryOptions = {}, searching = false,
    restored?: ManagementViewState): void {
    const preservePage = this.category === category && (this.source !== undefined || this.page !== undefined);
    const previousPage = this.page;
    if (category === 'client') this.dialog = undefined;
    else if (this.category === category && this.source === source && request.managementPage === undefined && !searching) {
      request = { ...this.request, ...request, managementPage: undefined };
    } else this.dialog = undefined;
    if (this.source !== source || this.category !== category || searching) this.pluginJump?.abort();
    this.category = category; this.source = source; this.request = request;
    const localConnections = category === 'connections' && source?.location.gateway_id === workspaceContext.getSnapshot().gatewayId;
    const defaultPage = preservePage ? previousPage : localConnections ? 'connections' : undefined;
    this.page = searching ? undefined : category === 'updates' ? 'updates'
      : category === 'client' ? (request.settingsSection === 'notifications' ? 'notifications'
        : isAppearanceSection(request.settingsSection) ? 'appearance' : undefined)
      : category === 'channels' || category === 'network' || category === 'vault' || category === 'auxiliaryWindows' || category === 'userData' ? (source ? category : undefined)
      : request.managementPage ?? (restored ? restored.page ?? undefined : defaultPage);
    this.restoreAppearance = this.page === 'appearance' ? restored?.appearance : undefined;
    if (this.page && pageCategory[this.page] !== category) this.page = undefined;
    if (this.page === 'channels' && source?.location.workspace_id) this.page = undefined;
    this.updateActions(); this.render();
  }
  hide(): void { this.pluginJump?.abort(); this.page = undefined; this.restoreAppearance = undefined; this.dialog = undefined; this.surface.render(null); this.element.style.display = 'none'; this.visible(false); this.updateActions(); }
  setVisible(visible: boolean): void { this.paneVisible = visible; this.updateActions(); this.render(); }
  updateConfiguration(source: SourceSettings): void {
    if (!this.paneVisible || this.source !== source) return;
    if (this.saveAction) this.saveStatus.update(source, this.saveAction);
    if (this.page === 'network') this.renderNetwork(source);
    if (this.page === 'auxiliaryWindows' || this.page === 'userData') this.render();
  }
  focus(): void {
    const appearance = this.restoreAppearance && this.surface.content.querySelector<HTMLElement>('.appearance-settings');
    if (appearance) {
      // Tab 回焦不应把已经恢复的正文滚回首个按钮。
      appearance.focus({ preventScroll: true });
    } else if (!this.surface.focus('button, input, select, summary')) this.toolbar.focus();
  }
  private run(action: () => Promise<unknown> | void): void {
    this.ready.then(() => { this.lifetime.check(); return action(); }).catch(error => {
      if (!this._store.isDisposed) this.notifications.error(error instanceof Error ? error : String(error));
    });
  }
  private updateActions(): void {
    if (!this.lifetime || this.lifetime.signal.aborted) return;
    this.actions.clear();
    this.saveAction = undefined;
    const action = (id: string, label: string, icon: string, run: () => Promise<unknown> | void) =>
      this.actions.add(new Action(id, label, ThemeIcon.asClassName(ThemeIcon.fromId(icon)), true, () => this.run(run)));
    if ((this.page === 'network' || this.page === 'auxiliaryWindows' || this.page === 'userData') && this.source) {
      const source = this.source;
      if (this.page === 'auxiliaryWindows' && source.location.gateway_id !== this.lifetime.entryGatewayId) {
        this.saveStatus.update();
        this.toolbar.setActions([]);
        return;
      }
      this.saveAction = action(`settings.${this.page}.save`, t('configuration.entities.save'), 'save', () => source.saveOrQuery());
      this.saveStatus.update(source, this.saveAction);
      const sourceAction = action(`settings.${this.page}.source`, t('configuration.entities.openJsonc'), 'json', () =>
        this.commands.executeCommand('backyard.settings.openSource', { location: source.location }));
      this.toolbar.setActions([this.saveAction], [sourceAction, ...(this.page === 'network' ? [
        action('settings.network.secrets', t('settings.secrets.manage'), 'key', () =>
          this.commands.executeCommand('backyard.settings.secrets', source.location)),
      ] : [])]);
      return;
    }
    this.saveStatus.update();
    if (this.page === 'vault') {
      const target = this.source!.location;
      this.toolbar.setActions([
        action('settings.management.secrets', t('settings.secrets.manage'), 'key', () => this.commands.executeCommand('backyard.settings.secrets', target)),
        action('settings.management.refresh', t('gateway.common.refresh'), 'refresh', () => { this.revision++; this.render(); }),
      ]);
      return;
    }
    const openPage = (page: ManagementPage) => {
      // 入口连接和设备授权由当前入口 Gateway 持有，不能冒充远端的管理目录。
      if (['connections', 'credentials'].includes(page) && this.source?.location.gateway_id !== this.lifetime.entryGatewayId) {
        return this.commands.executeCommand('backyard.gateway.' + (page === 'credentials' ? 'credentials' : 'connections'));
      }
      this.page = page; this.dialog = undefined; this.updateActions(); this.render();
    };
    const pages: ManagementPage[] = this.category === 'connections' ? ['connections', 'credentials']
      : this.category === 'runtime' ? ['maintenance'] : [];
    const pageActions = pages.map(page => action('settings.management.' + page, t(pageTitle[page]),
      page === 'credentials' ? 'shield' : page === 'maintenance' ? 'tools' : 'plug', () => openPage(page)));
    const actions = this.page ? [] : pageActions;
    const secondary: IAction[] = [];
    if (this.page) actions.push(...pageActions.filter(item => item.id !== 'settings.management.' + this.page));
    if (this.page === 'connections' || this.page === 'credentials') actions.push(action('settings.management.add',
      t(this.page === 'credentials' ? 'gateway.inbound.addDevice' : 'gateway.connection.addSsh'), 'add', () => {
        // 已有连接草稿时回到输入，不把编辑中的连接替换成新增表单。
        if (this.page === 'connections' && this.surface.focus('.gateway-connection-editor')) return;
        this.dialog = this.page === 'credentials' ? 'external-device' : 'ssh'; this.render();
      }));
    if (this.page && !['appearance', 'notifications', 'updates'].includes(this.page)) {
      secondary.push(action('settings.management.refresh', t('gateway.common.refresh'), 'refresh', async () => {
        try { if (this.page === 'connections') await this.updateWorkspaceDirectory(); }
        finally { this.revision++; this.render(); }
      }));
      if (this.page !== 'channels') actions.push(action('settings.management.configuration', t('settings.management.configuration'), 'settings-gear', () => {
        this.page = undefined; this.dialog = undefined; this.updateActions(); this.render();
      }));
    }
    this.toolbar.setActions(actions, secondary);
  }
  private updateWorkspaceDirectory(operation?: () => Promise<GatewayWorkspaceList>, signal?: AbortSignal, replaceMissingActive = !operation): Promise<void> {
    return workspaceContext.runDirectoryTask(async () => {
      this.lifetime.check();
      signal?.throwIfAborted();
      const selection = workspaceContext.selectionVersion();
      const read = async () => {
        try { return await listGatewayWorkspaces(0, { signal: this.lifetime.signal }); }
        catch (cause) {
          if (!this.lifetime.signal.aborted) workspaceContext.reportDirectoryFailure(cause);
          throw new Error(t('gateway.workspace.readGatewayWorkspaceListFailed', errorMessage(cause)), { cause });
        }
      };
      const publish = (directory: GatewayWorkspaceList) => {
        this.lifetime.check();
        const active = workspaceContext.getSnapshot().activeId;
        workspaceContext.applyDirectory(directory,
          replaceMissingActive && !directory.items.some(item => gatewayWorkspaceKey(item) === active) ? selection : undefined);
      };
      let directory: GatewayWorkspaceList;
      try { directory = await (operation ? operation() : read()); }
      catch (error) {
        if (operation && !this.lifetime.signal.aborted) {
          try { publish(await read()); }
          catch (cause) { if (!this.lifetime.signal.aborted) this.log.error(errorDiagnostic(cause)); }
        }
        throw error;
      }
      publish(directory);
    });
  }

  private renderNetwork(source: SourceSettings): void {
    this.surface.render(networkSettings(source, () => this.lifetime.check(), this.notifications, (target, username, apply) => this.run(async () => {
      const version = source.model.textEditorModel!.getVersionId();
      const ref = await chooseCredential(source.location, this.quick, this.lifetime, this.storage, { purpose: 'proxy', target, username });
      this.lifetime.check();
      if (!ref) return;
      if (source !== this.source || version !== source.model.textEditorModel!.getVersionId()) throw new Error(t('settings.secrets.draftChanged'));
      apply(ref);
    })));
  }

  private render(): void {
    if (this.page !== 'updates' && this.page !== 'notifications' && (!this.lifetime || this.lifetime.signal.aborted)) return;
    const location = this.source?.location;
    const catalogTarget = compactionCatalogTarget(this.source, this.request, this.page);
    const inlineCatalog = catalogTarget !== undefined;
    this.heading.textContent = t(this.page ? pageTitle[this.page] : settingsCategories.find(category => category.id === this.category)!.label);
    this.element.style.display = this.paneVisible && (this.page || inlineCatalog || this.toolbar.getItemsLength()) ? '' : 'none';
    this.element.classList.toggle('is-active', !!this.page);
    this.element.classList.toggle('is-inline', inlineCatalog);
    this.header.style.display = inlineCatalog ? 'none' : '';
    this.body.style.display = this.page || inlineCatalog ? '' : 'none';
    this.visible(!!this.page);
    if (!this.paneVisible) { this.surface.render(null); return; }
    if (catalogTarget) {
      this.surface.render(<CompactionPolicyCatalog target={catalogTarget} />);
      return;
    }
    if (!this.page) { this.surface.render(null); return; }
    if (this.page === 'updates') {
      this.surface.render(<UpdateSourceSettings />);
      return;
    }
    if (this.page === 'notifications') {
      this.surface.render(<ReplyNotificationSettings configuration={this.configuration} notifications={this.notifications} />);
      return;
    }
    if (this.page === 'vault') {
      this.surface.render(<VaultSettings key={JSON.stringify([location!.gateway_id, location!.gateway_connection_id, location!.workspace_id])}
        target={location!} revision={this.revision} manage={id => this.run(() => this.commands.executeCommand('backyard.settings.secrets', location, id))} />);
      return;
    }
    if (this.page === 'network') {
      this.renderNetwork(this.source!);
      return;
    }
    if (this.page === 'userData') {
      const source = this.source!;
      this.surface.render(<UserDataSettings key={JSON.stringify([source.resource.toString(), source.location.gateway_connection_id])}
        source={source} menus={this.menus} check={() => this.lifetime.check()}
        importDefinitions={() => this.run(this.importDefinitions)}
        openCategory={category => this.run(() => this.openCategory(category))} />);
      return;
    }
    if (this.page === 'auxiliaryWindows') {
      const check = () => this.lifetime.check();
      this.surface.render(location?.gateway_id === this.lifetime.entryGatewayId
        ? auxiliaryWindowSettings(this.source!, check, this.notifications, {
          gatewayId: location.gateway_id,
          selected: this.selectedAuxiliaryWindow,
          select: id => { this.selectedAuxiliaryWindow = id; this.render(); },
          openImageLibrary: this.openBackgroundImages,
        })
        : <div className="settings-auxiliary-window-content">
          <p>{t('workbench.auxiliaryWindows.entryOnly')}</p>
          <button type="button" className="settings-auxiliary-window-button" onClick={() =>
            this.run(() => this.commands.executeCommand('backyard.window.settings'))}>{t('workbench.auxiliaryWindows.settings')}</button>
        </div>);
      return;
    }
    if (this.page === 'appearance') {
      this.renderAppearance();
      return;
    }
    if (this.page === 'maintenance') {
      this.renderMaintenance();
      return;
    }
    const snapshot = workspaceContext.getSnapshot();
    this.surface.render(<WarmConfirmProvider><GatewaySettingsContent key={JSON.stringify([this.page, location?.gateway_id, location?.workspace_id])}
      {...(this.page === 'channels' ? {
        page: this.page, channelPlugins, revealChannelAccount: this.request.revealChannelAccount,
        onInstallPlugins: () => {
          this.pluginJump?.abort();
          const jump = this.pluginJump = new AbortController();
          this.run(() => this.commands.executeCommand('backyard.plugins.openGateway', location, jump.signal));
        },
      } : { page: this.page })}
      entryGatewayId={this.lifetime.entryGatewayId} workspaces={snapshot.workspaces} revision={this.revision}
      target={location ?? { gateway_id: this.lifetime.entryGatewayId }}
      revealConnection={this.request.revealConnection}
      dialog={this.dialog} onCloseDialog={() => { this.dialog = undefined; this.render(); }}
      onChanged={() => { this.revision++; this.render(); }}
      mutateWorkspaceDirectory={(operation, signal, replaceMissingActive) => this.updateWorkspaceDirectory(operation, signal, replaceMissingActive)}
      refreshWorkspaceDirectory={() => this.updateWorkspaceDirectory()}
      onShowConnectionActions={(anchor, items) => this.menus.showContextMenu({ getAnchor: () => anchor,
        getActions: () => items.map(item => new Action(item.id, item.label, undefined, item.enabled, () => item.run())) })}
      onOpenConfiguration={async () => this.hide()}
      onOpenLogs={gatewayConnectionId => this.run(async () => {
        const targets = await listManagementTargets(this.lifetime.signal); this.lifetime.check();
        const target = targets.find(item => item.gateway_connection_id === gatewayConnectionId);
        if (!target) throw new Error(t('gateway.connections.ownerUnavailable'));
        await this.commands.executeCommand('backyard.gateway.diagnostics', target);
      })}
    /></WarmConfirmProvider>);
  }

  private renderMaintenance(): void {
    const location = this.source?.location;
    const entryGateway = location === undefined || location.gateway_id === this.lifetime.entryGatewayId;
    this.surface.render(<MaintenanceSettings
      load={signal => entryGateway
        ? getGatewayMaintenanceStatus(0, { signal })
        : Promise.reject(new Error(t('settings.maintenance.entryOnly')))}
      pause={entryGateway ? paused => setGatewayMaintenancePaused(0, paused) : undefined}
      retry={entryGateway ? ownerId => retryGatewayMaintenanceUnit(0, ownerId) : undefined} />);
  }

  private renderAppearance(): void {
    const appearance = readAppearanceSettings(this.configuration.getValue(APPEARANCE_SETTING));
    const updateBackground = (patch: BackgroundOverride) => updateAppearanceSettings(this.configuration, current => {
      this.lifetime.check();
      return patchAppearanceBackground(current, patch);
    });
    this.surface.render(<AppearanceSettingsPage gatewayId={this.lifetime.entryGatewayId} settings={appearance}
      readingState={this.restoreAppearance}
      reveal={this.request.revealAppearance}
      updateBackground={updateBackground}
      selectColorTheme={() => this.run(() => this.commands.executeCommand('workbench.action.selectTheme'))}
      selectTheme={selection => this.run(() => selectPluginTheme(this.configuration, selection))}
      openJson={() => this.run(() => this.preferences.openUserSettings({ jsonEditor: true, revealSetting: { key: APPEARANCE_SETTING, edit: true } }))} />);
  }
}
