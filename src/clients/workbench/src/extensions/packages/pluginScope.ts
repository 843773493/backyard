import { t } from '../../../../shared/core/i18n/index.js';
import { Disposable, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { Emitter } from '../../../upstream/src/vs/base/common/event.js';
import { DeferredPromise, raceTimeout } from '../../../upstream/src/vs/base/common/async.js';
import { Action } from '../../../upstream/src/vs/base/common/actions.js';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { DEFAULT_API_REQUEST_TIMEOUT_MS, HttpRequestError } from '../../../../web/src/api/http.js';
import { watchPluginRuntimeStatus } from '../../../../web/src/api/pluginRuntimeStatus.js';
import { watchConfigChanges } from '../../../../web/src/api/configSources.js';
import type { PluginBinding, PluginInventoryResultDTO, PluginRuntimeStatusDTO, PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { createManagementTargetLifecycle, managementGateway } from '../../workspace/managementTarget.js';
import type { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { gateway } from '../../workspace/agentApi.js';
import { manageConfig, readPluginBindingState, writeOnlyFields, type Scope } from '../../settings/sources/pluginConfiguration.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import { errorDiagnostic, errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { copyTextToClipboard } from '../../../../web/src/utils/clipboard.js';

import type { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import { APPEARANCE_SETTING } from '../../../../web/src/theme/backgroundImage.js';
import { readAppearanceSettings, themeSelectionKeys } from '../../../../web/src/theme/appearance.js';
import { pickPluginTheme } from './pluginThemes.js';
import { installedThemes } from './pluginInventory.js';
import { watchPluginInventory } from '../../../../web/src/api/pluginInventory.js';

export type PackageManifest = NonNullable<PluginInventoryResultDTO['packages'][number]['manifest']>;
export type PackagePlugin = PackageManifest['plugins'][number];
function pluginService(plugin: PackagePlugin): string | undefined {
  return plugin.contributes?.debuggers.length ? 'debugger' : plugin.contributes?.services[0]?.service_type;
}
export function pluginIcon(plugin: PackagePlugin): string {
  switch (pluginService(plugin)) {
    case 'terminal': return 'codicon-terminal';
    case 'browser': return 'codicon-browser';
    case 'debugger': return 'codicon-debug-alt';
    default: return 'codicon-extensions';
  }
}
export function pluginDescription(plugin: PackagePlugin, manifest: PackageManifest): string {
  if (plugin.contributes?.presentation?.summary) return plugin.contributes.presentation.summary;
  switch (pluginService(plugin)) {
    case 'terminal': return t('plugins.description.terminal');
    case 'browser': return t('plugins.description.browser');
    case 'debugger': return t('plugins.description.debugger');
    default: return manifest.description ?? '';
  }
}
export function pluginStateLabel(state: string): string {
  switch (state) {
    case 'stopped': return t('plugins.state.stopped');
    case 'sleeping': return t('plugins.state.sleeping');
    case 'starting': return t('plugins.state.starting');
    case 'ready': return t('plugins.state.ready');
    case 'stopping': return t('plugins.state.stopping');
    case 'failed': return t('plugins.state.failed');
    case 'waiting': return t('plugins.state.waiting');
    default: return state;
  }
}

/** 列表与详情各持有自己的固定范围；只观察原状态流，配置期望仍读原来源 owner。 */
export class PluginScope extends Disposable {
  private readonly changed = this._register(new Emitter<void>());
  readonly onDidChange = this.changed.event;
  readonly lifecycle = createManagementTargetLifecycle(t('plugins.operationTargetChanged'));
  private readonly controller = new AbortController();
  private revision = 0;
  bindings: readonly PluginBinding[] = [];
  runtime: PluginRuntimeStatusDTO | undefined;
  inventory: PluginInventoryResultDTO | undefined;
  error: unknown;
  constructor(readonly scope: Scope, readonly target: PluginTarget, readonly workspace: GatewayWorkspaceRequestTarget | undefined, readonly configuration: IConfigurationService) {
    super();
    this._register(configuration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration(APPEARANCE_SETTING)) this.changed.fire();
    }));
    this._register(toDisposable(() => { this.revision++; this.controller.abort(); this.lifecycle.dispose(); }));
    this.lifecycle.signal.addEventListener('abort', () => this.controller.abort(this.lifecycle.signal.reason), { once: true });
  }
  async load(): Promise<void> {
    if (this.scope === 'defaults') return this.refreshBindings();
    const refresh = () => void this.refreshBindings().catch(error => {
      if (!this.controller.signal.aborted) { this.error = error; this.changed.fire(); }
    });
    if (this.workspace) {
      let connected = false;
      void watchConfigChanges(this.workspace, this.controller.signal, event => {
        if (!event && !connected) { connected = true; return; }
        if (!event || event.changed_paths.some(path => path === '/plugins' || path.startsWith('/plugins/'))
          || this.restartRequired) refresh();
      }).catch(error => {
        if (!this.controller.signal.aborted) { this.error = error; this.changed.fire(); }
      });
    }
    const first = new DeferredPromise<void>();
    this.controller.signal.addEventListener('abort', () => void first.cancel(), { once: true });
    const observe = (async () => {
      void watchPluginRuntimeStatus(this.target, this.controller.signal, snapshot => {
        if (this.controller.signal.aborted) return;
        const previous = this.runtime;
        this.runtime = snapshot;
        if (!this.workspace && previous && JSON.stringify(previous.configured_bindings.filter(binding => !binding.workspace_id))
          !== JSON.stringify(snapshot.configured_bindings.filter(binding => !binding.workspace_id))) {
          refresh();
        }
        this.changed.fire();
        void first.complete();
      }).catch(error => {
        if (this.controller.signal.aborted) return;
        if (!first.isSettled) void first.error(error);
        else { this.error = error; this.changed.fire(); }
      });
      if (await raceTimeout(first.p.then(() => true), DEFAULT_API_REQUEST_TIMEOUT_MS) !== true) {
        this.controller.abort();
        throw new Error(t('plugins.runtimeSnapshotTimeout'));
      }
    })();
    await Promise.all([observe, this.refreshBindings()]);
  }
  async refreshBindings(): Promise<void> {
    // 切换范围会销毁旧列表，但已提交的批量操作仍要展示原目标的回执。
    const { signal } = this.controller;
    if (signal.aborted) return;
    const revision = ++this.revision;
    const state = await readPluginBindingState(this.scope, this.workspace ?? this.target, signal).catch(error => {
      if (!signal.aborted) throw error;
    });
    if (!state || revision !== this.revision || signal.aborted) return;
    this.bindings = state.desired;
    this.activeBindings = state.active;
    this.restartRequired = state.restartRequired;
    this.changed.fire();
  }
  observeInventory(inventory: PluginInventoryResultDTO): void {
    if (inventory.gateway_id !== this.target.gateway_id) throw new Error(t('plugins.inventoryOwnerMismatch'));
    this.inventory = inventory;
    void watchPluginInventory(this.target, this.controller.signal, snapshot => {
      if (snapshot.gateway_id !== this.target.gateway_id) {
        this.error = new Error(t('plugins.inventoryOwnerMismatch'));
        this.changed.fire();
        return;
      }
      this.inventory = snapshot;
      this.changed.fire();
    }).catch(error => {
      if (!this.controller.signal.aborted) { this.error = error; this.changed.fire(); }
    });
  }
  themes(packageId: string, pluginId: string) {
    return this.scope === 'gateway' && this.inventory ? installedThemes(this.inventory, this.target.gateway_id).filter(item =>
      item.selection.package_id === packageId && item.selection.plugin_id === pluginId) : [];
  }
  binding(packageId: string, pluginId: string): PluginBinding | undefined {
    return this.bindings.find(item => item.package_id === packageId && item.plugin_id === pluginId && (item.workspace_id ?? undefined) === this.workspace?.workspace_id);
  }
  private activeBindings: PluginBinding[] = [];
  private restartRequired = false;
  pendingToggle(packageId: string, pluginId: string): boolean | undefined {
    if (this.scope !== 'workspace' || !this.restartRequired) return;
    const active = this.activeBindings.find(item => item.package_id === packageId && item.plugin_id === pluginId);
    const desired = this.binding(packageId, pluginId);
    return desired && active?.enabled !== desired.enabled ? desired.enabled : undefined;
  }
  slot(packageId: string, pluginId: string): PluginRuntimeStatusDTO['plugins'][number] | undefined {
    return this.runtime?.plugins.find(item => item.binding?.package_id === packageId && item.binding.plugin_id === pluginId
      && (item.binding.workspace_id ?? undefined) === this.workspace?.workspace_id);
  }
  configurationLabel(packageId: string, pluginId: string): string {
    const binding = this.binding(packageId, pluginId);
    const pending = this.pendingToggle(packageId, pluginId);
    if (pending !== undefined) return t(pending ? 'plugins.pendingEnable' : 'plugins.pendingDisable');
    return binding ? `${binding.enabled ? t('plugins.enabled') : t('plugins.disabled')} @${binding.package_version}${binding.pinned ? ` · ${t('plugins.versionPinned')}` : ''}` : t('plugins.unbound');
  }
  actualLabel(status: ReturnType<PluginScope['slot']>, runtime: boolean): string {
    if (status?.binding && !status.declarative && status.state === 'ready') {
      return t('plugins.actualVersion', pluginStateLabel(status.state), status.binding.package_version);
    }
    return status?.instance ? t('plugins.actualVersion', pluginStateLabel(status.state), status.instance.package_version)
      : runtime ? t('plugins.actualNotReady', status ? pluginStateLabel(status.state) : t('plugins.notRunning')) : t('plugins.declarative');
  }
  label(packageId: string, pluginId: string, runtime: boolean): string {
    return `${this.configurationLabel(packageId, pluginId)} · ${this.actualLabel(this.slot(packageId, pluginId), runtime)}`;
  }
  get theme() { return readAppearanceSettings(this.configuration.getValue(APPEARANCE_SETTING)).theme; }
  selectedTheme(packageId: string, pluginId: string, themeIds: readonly string[]) {
    const current = this.theme;
    if (!current || !themeIds.includes(current.theme_id)) return;
    return this.themes(packageId, pluginId).find(({ selection }) => themeSelectionKeys.every(key => selection[key] === current[key]));
  }
  summary(packageId: string, pluginId: string, runtime: boolean, themeIds?: readonly string[]): string {
    if (themeIds) {
      const selected = this.selectedTheme(packageId, pluginId, themeIds);
      return selected ? `${t('appearance.currentPluginTheme')} · ${selected.theme.name}` : t('appearance.pluginThemeNotSelected');
    }
    const binding = this.binding(packageId, pluginId), status = this.slot(packageId, pluginId);
    if (this.scope === 'defaults') return t(binding ? binding.enabled ? 'plugins.enabledOnCreate' : 'plugins.disabledOnCreate' : 'plugins.notInDefaults');
    const pending = this.pendingToggle(packageId, pluginId);
    if (pending !== undefined) {
      const saved = t(pending ? 'plugins.pendingEnable' : 'plugins.pendingDisable');
      return runtime ? `${saved} · ${status ? pluginStateLabel(status.state) : t('plugins.notRunning')}` : saved;
    }
    const configuration = t(binding ? binding.enabled ? 'plugins.enabledState' : 'plugins.disabledState' : 'plugins.notEnabled');
    const mismatch = binding && status?.instance && binding.package_version !== status.instance.package_version;
    if (!runtime || (binding?.enabled && status?.state === 'ready' && !mismatch)) return configuration;
    const actual = status ? pluginStateLabel(status.state) : t('plugins.notRunning');
    return `${configuration} · ${actual}${mismatch ? ` · ${t('plugins.versionMismatch')}` : ''}`;
  }
}

/** 同一动作供原侧栏菜单和详情工具栏使用，写入仍只有原配置流程。 */
export function pluginActions(state: PluginScope, manifest: PackageManifest, plugin: PackagePlugin,
  quickInput: IQuickInputService, notifications: INotificationService, commands: ICommandService): Action[] {
  const { scope, target, workspace, lifecycle } = state;
  const binding = state.binding(manifest.package_id, plugin.id), status = state.slot(manifest.package_id, plugin.id);
  const otherVersion = binding && binding.package_version !== manifest.version;
  const workspaceHosted = plugin.workspace_host_contract_version !== undefined;
  const currentRelease = state.inventory?.packages.some(item => item.bundled_state === 'current'
    && item.manifest?.package_id === manifest.package_id && item.manifest.version === manifest.version);
  const value = { package_id: manifest.package_id, plugin_id: plugin.id, package_version: manifest.version,
    enabled: true, followBundled: workspaceHosted || undefined };
  const actions: Action[] = [];
  const action = (id: string, label: string, run: () => Promise<unknown>, refreshBindings = true) => {
    const item = new Action(id, label, undefined, true, async () => {
      item.enabled = false;
      let failure: unknown;
      try { lifecycle.check(); await run(); lifecycle.check(); }
      catch (error) { failure = error; }
      finally {
        item.enabled = true;
        if (refreshBindings && !lifecycle.signal.aborted) {
          try { await state.refreshBindings(); }
          catch (error) { failure = failure === undefined ? error : new AggregateError([failure, error], errorMessage(failure)); }
        }
      }
      if (failure !== undefined) notifications.error(failure instanceof Error ? failure : errorMessage(failure));
    });
    actions.push(item);
  };
  if (status?.binding_uri && !otherVersion) {
    const uri = status.binding_uri;
    action('plugin.copyUri', t('navigation.clipboard.copyUri'), () => copyTextToClipboard(uri), false);
  }
  const themes = plugin.contributes?.themes ?? [];
  const configuration = plugin.contributes?.configuration;
  const canEditParameters = scope !== 'defaults' && !otherVersion;
  const themeIds = themes.map(theme => theme.id);
  const availableThemes = () => state.themes(manifest.package_id, plugin.id).filter(({ theme }) => themeIds.includes(theme.id));
  if (themeIds.length && target.gateway_id === lifecycle.entryGatewayId && availableThemes().length) {
    action('plugin.theme.select', t('appearance.selectPluginTheme'), () => pickPluginTheme(state.configuration,
      quickInput, lifecycle.signal, availableThemes, current => current?.gateway_id === target.gateway_id
        && current.package_id === manifest.package_id && current.plugin_id === plugin.id), false);
  }
  const configure = (enabled: boolean | null | 'preserve', parameters = false, secret?: ReturnType<typeof writeOnlyFields>[number]) =>
    manageConfig(scope, target, workspace, quickInput, notifications, value, enabled, parameters, secret, lifecycle.check, lifecycle.token, lifecycle.signal);
  // 只观察原操作。运行状态始终由原目标的订阅更新，迟到回执不能写回新代次。
  const restart = async (recovery?: { operation_id: string; expected_attempt_id: string; workspace_config_revision?: string }) => {
    const current = state.slot(manifest.package_id, plugin.id);
    if (!status || !current || current.revision !== status.revision || current.binding?.package_version !== manifest.version
      || current.instance?.instance_id !== status.instance?.instance_id || current.workspace_attempt_id !== status.workspace_attempt_id
      || current.workspace_config_revision !== status.workspace_config_revision || current.attempt_id !== status.attempt_id) {
      throw new Error(t('plugins.operationTargetChanged'));
    }
    const restartIdentity: { expected_instance_id?: string; expected_attempt_id?: string; workspace_config_revision?: string } = recovery
      ? { expected_attempt_id: recovery.expected_attempt_id, workspace_config_revision: recovery.workspace_config_revision }
      : status.instance ? { expected_instance_id: status.instance.instance_id } : {};
    const envelope = { ...target, package_id: manifest.package_id, package_version: manifest.version,
      plugin_id: plugin.id, revision: status.revision, workspace_id: workspace?.workspace_id,
      operation_id: recovery?.operation_id ?? generateUuid(), ...restartIdentity };
    if (!envelope.expected_instance_id && !envelope.expected_attempt_id) throw new Error(t('plugins.operationTargetChanged'));
    let requestId: string | null = null;
    let result: PluginRuntimeStatusDTO['plugins'][number];
    try {
      result = await gateway.request('/api/gateway/service-plugins/restart', {
        method: 'POST', target, timeoutMs: 60_000, signal: lifecycle.signal, body: JSON.stringify(envelope),
        onResponse: id => { requestId = id; },
      });
      if (result.gateway_id !== envelope.gateway_id || result.operation_id !== envelope.operation_id || result.binding?.package_id !== envelope.package_id
        || result.binding.plugin_id !== envelope.plugin_id || result.binding.package_version !== envelope.package_version
        || (result.binding.workspace_id ?? undefined) !== envelope.workspace_id
        || (recovery && (result.revision !== envelope.revision || (recovery.workspace_config_revision
          ? result.workspace_config_revision !== recovery.workspace_config_revision || !result.workspace_attempt_id
          : !result.attempt_id)))
        || (!recovery && result.state !== 'failed' && (result.state !== 'ready' || !result.instance
          || result.instance.instance_id === status.instance?.instance_id))) {
        throw new Error(t('plugins.receiptMismatch'));
      }
    } catch (error) {
      if (error instanceof HttpRequestError && error.status >= 400 && error.status < 500 && error.status !== 408) throw error;
      const identity = [envelope.plugin_id, envelope.operation_id, recovery?.expected_attempt_id ?? status.instance?.instance_id,
        target.gateway_id, target.gateway_connection_id, envelope.workspace_id,
        envelope.package_id, envelope.package_version, envelope.revision, recovery?.expected_attempt_id, requestId].filter(Boolean).join(' / ');
      throw new Error(t('plugins.lifecycleUnknown', identity, errorMessage(error)), { cause: error });
    }
    if (result.state === 'failed') throw new Error(result.error || t('plugins.state.failed'));
  };
  if (workspaceHosted) {
    const reason = new Action('plugin.followsApplication', t('plugins.followsApplication'), undefined, false);
    actions.push(reason);
    if (currentRelease) {
      action('plugin.toggle', t(scope === 'defaults'
        ? binding?.enabled ? 'plugins.disableOnCreate' : 'plugins.enableOnCreate'
        : binding?.enabled ? 'plugins.disableScope' : 'plugins.enableScope'), () => configure(!binding?.enabled));
      if (workspace && status?.state === 'failed' && status.binding?.package_version === manifest.version
        && status.workspace_attempt_id && status.workspace_config_revision) {
        const expected_attempt_id = status.workspace_attempt_id;
        const { workspace_config_revision } = status;
        action('plugin.recover', t(status.binding.enabled ? 'plugins.retryStart' : 'plugins.retryStop'), () =>
          restart({ expected_attempt_id, workspace_config_revision, operation_id: generateUuid() }), false);
      }
    }
    return actions;
  }
  // 纯声明主题只使用 profile 选择；已有范围绑定仍可由原配置入口解除。
  if (!themes.length || plugin.runtime) action('plugin.toggle', otherVersion ? t('plugins.switchVersion') : scope === 'defaults'
    ? binding?.enabled ? t('plugins.disableOnCreate') : t('plugins.enableOnCreate')
    : binding?.enabled ? t('plugins.disableScope') : t('plugins.enableScope'), () => configure(otherVersion ? 'preserve' : !binding?.enabled));
  if (binding && !otherVersion) action('plugin.unbind', scope === 'defaults' ? t('plugins.removeFromDefaults') : t('plugins.unbindScope'), () => configure(null));
  if (binding && !otherVersion) action('plugin.pinVersion', t(binding.pinned ? 'plugins.unpinVersion' : 'plugins.pinVersion'),
    () => manageConfig(scope, target, workspace, quickInput, notifications, { ...value, pinned: !binding.pinned },
      'preserve', false, undefined, lifecycle.check, lifecycle.token, lifecycle.signal));
  const bundled = state.inventory?.packages.find(item => item.bundled_state === 'current'
    && item.manifest?.package_id === manifest.package_id && item.manifest.plugins.some(item =>
      item.id === plugin.id && item.instance_scope === plugin.instance_scope))?.manifest;
  if (binding && !binding.pinned && bundled) {
    action('plugin.followBundled', t('plugins.followBundled'), () => manageConfig(scope, target, workspace, quickInput,
      notifications, { ...value, package_version: bundled.version, fromVersion: binding.package_version, followBundled: true }, 'preserve',
      false, undefined, lifecycle.check, lifecycle.token, lifecycle.signal));
  }
  if (themes.length && !plugin.runtime && !configuration) return actions;
  if (canEditParameters) {
    if (configuration) {
      action('plugin.settings', t('plugins.openSettings'), () => commands.executeCommand('backyard.settings.openTarget',
        { ...managementGateway('extensions', target.gateway_id), ...target },
        { source_scope: scope, workspace_id: workspace?.workspace_id },
        { settingsCategory: 'plugins', query: `@ext:${manifest.package_id}/${plugin.id}` }), false);
    }
    action('plugin.parameters', t('plugins.editParametersJson'), () => configure(null, true));
    for (const field of writeOnlyFields(configuration)) {
      action(`plugin.secret.${field.pointer}`, field.pointer ? t('plugins.manageSecret', field.pointer) : t('plugins.manageSecretLocation'), () => configure(null, false, field));
    }
    if (status?.state === 'ready' && status.instance && plugin.runtime && binding?.enabled
      && status.binding?.package_version === manifest.version) {
      action('plugin.restart', t('plugins.restartInstance'), () => restart());
    } else if (status?.state === 'failed' && status.attempt_id && plugin.runtime && binding?.enabled
      && status.binding?.package_version === manifest.version) {
      action('plugin.recover', t('plugins.retryStart'), () => restart({
        operation_id: generateUuid(), expected_attempt_id: status.attempt_id!,
      }), false);
    }
  }
  if (status?.error || state.error) actions.push(new Action('plugin.copyDiagnostic', t('shell.copyDiagnostic'), undefined, true, async () => {
    const diagnostic = [`Gateway: ${target.gateway_id}`, `Plugin: ${manifest.package_id}/${plugin.id}`,
      ...(workspace ? [`Workspace: ${workspace.workspace_id}`] : []),
      ...(status?.instance ? [`Instance: ${status.instance.instance_id}`] : []),
      ...[status?.error, state.error].filter(error => error !== undefined).map(error => errorDiagnostic(error))].join('\n');
    try { await copyTextToClipboard(diagnostic); }
    catch (error) { notifications.error(error instanceof Error ? error : errorMessage(error)); }
  }));
  return actions;
}
