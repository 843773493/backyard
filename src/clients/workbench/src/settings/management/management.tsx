import { useEffect, useState } from 'react';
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
import { ILayoutService } from '../../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { IEditorService } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IPreferencesService } from '../../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { gateway } from '../../workspace/agentApi.js';
import { ThreadInput } from '../../sessions/threadInput.js';
import { getSession } from '../../../../web/src/api/session/sessions.js';
import { ReactSurface } from '../../react/surface.js';
import { productStyles } from '../../react/productStyles.js';
import WarmConfirmProvider from '../../../../web/src/components/shell/WarmConfirmProvider.js';
import GatewaySettingsContent from '../../../../web/src/components/workspace/gateway/GatewaySettingsContent.js';
import { APPEARANCE_SETTING } from '../../../../web/src/theme/backgroundImage.js';
import { readAppearanceSettings, type BackgroundOverride } from '../../../../web/src/theme/appearance.js';
import { readWorkbenchBackground, updateAppearanceSettings } from '../../theme/appearanceConfiguration.js';
import { createManagementTargetLifecycle, listManagementTargets } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { gatewayWorkspaceKey, type GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { notifyPluginCommandGatewayReconnected } from '../../extensions/pluginCommands.js';
import { watchChannelSnapshot } from '../../../../web/src/api/gateway/channels.js';
import { listGatewayWorkspaces } from '../../../../web/src/gatewayApi.js';
import type { GatewayWorkspaceList } from '../../../../web/src/types/backend.js';
import { errorDiagnostic, errorMessage } from '../../../../web/src/utils/errorMessage.js';
import type { SourceSettings } from '../sources/editor.js';
import { isAppearanceSection, settingsCategories, type ManagementPage, type SettingsCategory, type SettingsCategoryOptions } from '../categories.js';
import { settingsSourceScope } from '../sources/sourceOwner.js';
import { CompactionPolicyCatalog } from '../models/compactionPolicyCatalog.js';
import { AppearanceSettingsPage } from './appearanceSettings.js';
import { captureAppearanceReadingState, type AppearanceReadingState } from './appearanceReadingState.js';
import { auxiliaryWindowSettings } from './auxiliaryWindowSettings.js';
import { networkSettings } from './networkSettings.js';
import { selectPluginTheme } from '../../extensions/packages/pluginThemes.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { getGatewayMaintenanceStatus, retryGatewayMaintenanceUnit, setGatewayMaintenancePaused } from '../../../../web/src/gatewayApi.js';
import { MaintenanceSettings } from '../../../../web/src/components/settings/MaintenanceSettings.js';
import { updateBridge, type InstalledUpdateSource } from '../../host/code-oss/installedUpdateBridge.js';
import styles from './management.css?text';
import './management.css';

const pageCategory = { connections: 'connections', credentials: 'connections', appearance: 'client', updates: 'client', channels: 'plugins', network: 'network', auxiliaryWindows: 'auxiliaryWindows', maintenance: 'runtime' } as const;
const pageTitle = { connections: 'gateway.control.connections', credentials: 'gateway.control.connectionsAndCredentials',
  appearance: 'settings.client.appearance', updates: 'settings.updateSource.title',
  channels: 'channels.title', network: 'settings.category.network', auxiliaryWindows: 'workbench.auxiliaryWindows.title',
  maintenance: 'settings.maintenance.title' } as const;

function UpdateSourceSettings() {
  const bridge = updateBridge()!;
  const [source, setSource] = useState<InstalledUpdateSource>();
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    void bridge.source().then(value => {
      if (!active) return;
      setSource(value);
      setDraft(value.sourceUrl ?? '');
    }, cause => { if (active) setError(errorMessage(cause)); });
    return () => { active = false; };
  }, [bridge]);
  async function save(value: string | null) {
    setSaving(true);
    setError('');
    setSaved(false);
    try {
      const result = await bridge.setSource(value);
      setSource(result);
      setDraft(result.sourceUrl ?? '');
      setSaved(true);
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setSaving(false); }
  }
  return <div className="settings-network-content">
    <p>{t('settings.updateSource.description')}</p>
    {source && <form className="settings-update-source" onSubmit={event => { event.preventDefault(); void save(draft); }}>
      <label className="configuration-entity-field">
        {t('settings.updateSource.address')}
        <input type="url" value={draft} placeholder={source.defaultUrl} disabled={saving}
          onChange={event => { setDraft(event.target.value); setSaved(false); }} />
      </label>
      <p>{t('settings.updateSource.default', source.defaultUrl)}</p>
      <button type="submit" className="settings-management-form-button"
        disabled={saving || !draft.trim() || draft === source.sourceUrl}>{t('settings.updateSource.save')}</button>
      <button type="button" className="settings-management-form-button"
        disabled={saving || source.sourceUrl === null} onClick={() => void save(null)}>{t('settings.updateSource.reset')}</button>
    </form>}
    {error && <p className="bt-error-notice" role="alert">{error}</p>}
    {saved && <p role="status">{t('settings.updateSource.saved')}</p>}
  </div>;
}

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
  private page?: keyof typeof pageCategory;
  private request: SettingsCategoryOptions = {};
  private restoreAppearance?: AppearanceReadingState;
  private selectedAuxiliaryWindow?: string;
  private dialog?: 'ssh' | 'external-device';
  private revision = 0;
  private paneVisible = true;
  private channelObservation?: { key: string; controller: AbortController };
  private channelsAvailable = false;
  private readonly header = document.createElement('div');
  private readonly saveStatus = this._register(new SaveStatus());
  private saveAction?: Action;
  private readonly heading = document.createElement('h2');
  private readonly body = document.createElement('div');
  constructor(private readonly element: HTMLElement, private readonly visible: (active: boolean) => void,
    private readonly openBackgroundImages: () => void,
    private readonly layout: () => void,
    @ICommandService private readonly commands: ICommandService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @INotificationService private readonly notifications: INotificationService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IEditorService private readonly editors: IEditorService,
    @IPreferencesService private readonly preferences: IPreferencesService,
    @ILogService private readonly log: ILogService,
    @ILayoutService workbenchLayout: ILayoutService) {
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
    this.surface = this._register(new ReactSurface(this.body, [...productStyles, styles], message => log.error(message), workbenchLayout));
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
        this.channelObservation?.controller.abort();
        if (this.page !== 'updates') this.hide();
        this.toolbar.setActions([]);
      }));
      this.updateActions(); this.render();
    });
    this.ready.catch(error => { if (!this._store.isDisposed) this.notifications.error(error); });
    this._register({ dispose: () => { element.remove(); } });
    this._register({ dispose: () => this.channelObservation?.controller.abort() });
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
    this.category = category; this.source = source; this.request = request;
    const localConnections = category === 'connections' && source?.location.gateway_id === workspaceContext.getSnapshot().gatewayId;
    const defaultPage = preservePage ? previousPage : localConnections ? 'connections' : undefined;
    this.page = searching ? undefined : category === 'client' ? (isAppearanceSection(request.settingsSection) ? 'appearance'
      : request.settingsSection === 'updates' && updateBridge() ? 'updates' : undefined)
      : category === 'network' || category === 'auxiliaryWindows' ? (source ? category : undefined)
      : request.managementPage ?? (restored ? restored.page ?? undefined : defaultPage);
    this.restoreAppearance = this.page === 'appearance' ? restored?.appearance : undefined;
    if (this.page && pageCategory[this.page] !== category) this.page = undefined;
    if (this.page === 'channels' && source?.location.workspace_id) this.page = undefined;
    this.updateActions(); this.render();
  }
  hide(): void { this.page = undefined; this.restoreAppearance = undefined; this.dialog = undefined; this.surface.render(null); this.element.style.display = 'none'; this.visible(false); this.updateActions(); }
  setVisible(visible: boolean): void { this.paneVisible = visible; this.updateActions(); this.render(); }
  updateConfiguration(source: SourceSettings): void {
    if (!this.paneVisible || this.source !== source) return;
    if (this.saveAction) this.saveStatus.update(source, this.saveAction);
    if (this.page === 'network') this.surface.render(networkSettings(source, () => this.lifetime.check(), this.notifications));
    if (this.page === 'auxiliaryWindows') this.render();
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
    this.observeChannels();
    this.actions.clear();
    this.saveAction = undefined;
    const action = (id: string, label: string, icon: string, run: () => Promise<unknown> | void) =>
      this.actions.add(new Action(id, label, ThemeIcon.asClassName(ThemeIcon.fromId(icon)), true, () => this.run(run)));
    if ((this.page === 'network' || this.page === 'auxiliaryWindows') && this.source) {
      const source = this.source;
      const network = this.page === 'network';
      if (!network && source.location.gateway_id !== this.lifetime.entryGatewayId) {
        this.saveStatus.update();
        this.toolbar.setActions([]);
        return;
      }
      this.saveAction = action(network ? 'settings.network.save' : 'settings.auxiliaryWindows.save', t('configuration.entities.save'), 'save', () => source.saveOrQuery());
      this.saveStatus.update(source, this.saveAction);
      const sourceAction = action(network ? 'settings.network.source' : 'settings.auxiliaryWindows.source', t('configuration.entities.openJsonc'), 'json', () =>
        this.commands.executeCommand('boxteam.settings.openSource', { location: source.location }));
      this.toolbar.setActions([this.saveAction], [sourceAction, ...(network ? [
        action('settings.network.secrets', t('settings.secrets.manage'), 'key', () =>
          this.commands.executeCommand('boxteam.settings.secrets', source.location)),
      ] : [])]);
      return;
    }
    this.saveStatus.update();
    const openPage = (page: ManagementPage) => {
      // 入口连接和设备授权由当前入口 Gateway 持有，不能冒充远端的管理目录。
      if (['connections', 'credentials'].includes(page) && this.source?.location.gateway_id !== this.lifetime.entryGatewayId) {
        return this.commands.executeCommand('boxteam.gateway.' + (page === 'credentials' ? 'credentials' : 'connections'));
      }
      this.page = page; this.dialog = undefined; this.updateActions(); this.render();
    };
    const pages: ManagementPage[] = this.category === 'connections' ? ['connections', 'credentials']
      : this.category === 'plugins' && (this.channelsAvailable || this.page === 'channels') ? ['channels']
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
    if (this.page && this.page !== 'appearance' && this.page !== 'updates') {
      secondary.push(action('settings.management.refresh', t('gateway.common.refresh'), 'refresh', async () => {
        try { if (this.page === 'connections') await this.updateWorkspaceDirectory(); }
        finally { this.revision++; this.render(); }
      }));
      actions.push(action('settings.management.configuration', t('settings.management.configuration'), 'settings-gear', () => {
        this.page = undefined; this.dialog = undefined; this.updateActions(); this.render();
      }));
    }
    this.toolbar.setActions(actions, secondary);
  }
  private observeChannels(): void {
    const location = this.source?.location;
    const target = this.paneVisible && this.category === 'plugins' && location && !location.workspace_id && this.page !== 'channels'
      ? { gateway_id: location.gateway_id, gateway_connection_id: location.gateway_connection_id } : undefined;
    const key = target ? JSON.stringify(target) : undefined;
    if (this.channelObservation?.key === key) return;
    this.channelObservation?.controller.abort(); this.channelObservation = undefined; this.channelsAvailable = false;
    if (!target || !key) return;
    const controller = new AbortController(); this.channelObservation = { key, controller };
    void watchChannelSnapshot(target, controller.signal, snapshot => {
      if (controller.signal.aborted) return;
      const available = snapshot.providers.length > 0 || snapshot.accounts.length > 0;
      if (available !== this.channelsAvailable) { this.channelsAvailable = available; this.updateActions(); this.render(); }
    }).catch(cause => { if (!controller.signal.aborted && !this._store.isDisposed) this.notifications.error(cause); });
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

  private render(): void {
    if (this.page !== 'updates' && (!this.lifetime || this.lifetime.signal.aborted)) return;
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
    if (this.page === 'network') {
      this.surface.render(networkSettings(this.source!, () => this.lifetime.check(), this.notifications));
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
            this.run(() => this.commands.executeCommand('boxteam.window.settings'))}>{t('workbench.auxiliaryWindows.settings')}</button>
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
      page={this.page} entryGatewayId={this.lifetime.entryGatewayId} workspaces={snapshot.workspaces} revision={this.revision}
      target={location ?? { gateway_id: this.lifetime.entryGatewayId }}
      revealConnection={this.request.revealConnection}
      dialog={this.dialog} onCloseDialog={() => { this.dialog = undefined; this.render(); }}
      onChanged={() => { this.revision++; this.render(); }}
      mutateWorkspaceDirectory={(operation, signal, replaceMissingActive) => this.updateWorkspaceDirectory(operation, signal, replaceMissingActive)}
      refreshWorkspaceDirectory={() => this.updateWorkspaceDirectory()}
      onRemoteGatewayReconnected={notifyPluginCommandGatewayReconnected}
      onShowConnectionActions={(anchor, items) => this.menus.showContextMenu({ getAnchor: () => anchor,
        getActions: () => items.map(item => new Action(item.id, item.label, undefined, item.enabled, () => item.run())) })}
      onOpenConfiguration={async () => this.hide()}
      onOpenLogs={gatewayConnectionId => this.run(async () => {
        const targets = await listManagementTargets(this.lifetime.signal); this.lifetime.check();
        const target = targets.find(item => item.gateway_connection_id === gatewayConnectionId);
        if (!target) throw new Error(t('gateway.connections.ownerUnavailable'));
        await this.commands.executeCommand('boxteam.gateway.diagnostics', target);
      })}
      onOpenChannelThread={async target => {
        this.lifetime.check();
        const workspaceKey = await gateway.resolveWorkspace({ gatewayId: target.gateway_id, workspaceId: target.workspace_id }, this.lifetime.signal);
        const session = await getSession(0, target.session_id, workspaceKey, { signal: this.lifetime.signal });
        this.lifetime.check();
        await this.editors.openEditor(new ThreadInput({ workspaceKey, gatewayId: target.gateway_id, workspaceId: target.workspace_id,
          sessionId: target.session_id, threadId: target.thread_id, title: session.title }), { pinned: true });
      }}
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
      const background = { ...current.overrides.background, ...patch };
      if (patch.playback) {
        const playback = { ...current.overrides.background?.playback, ...patch.playback };
        if (playback.fit === undefined) delete playback.fit;
        background.playback = Object.keys(playback).length ? playback : undefined;
      }
      for (const key of Object.keys(background) as (keyof BackgroundOverride)[]) {
        if (background[key] === undefined) delete background[key];
      }
      const { scene: _scene, playback: _playback, ...image } = background;
      readWorkbenchBackground(image);
      const overrides = { ...current.overrides };
      if (Object.keys(background).length) overrides.background = background;
      else delete overrides.background;
      return { ...current, overrides };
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
