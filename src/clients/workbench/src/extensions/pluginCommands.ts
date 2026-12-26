import { t } from '../../../shared/core/i18n/index.js';
import { Disposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { watchGatewayManagementTargets } from '../../../web/src/gatewayApi.js';
import { onConnectionInvalidated } from '../../../web/src/api/gateway/connectionDirectory.js';
import type { GatewayManagementDirectoryDTO } from '@backyard/protocol/json/gateway/v2/public';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IProgressService, ProgressLocation } from '../../upstream/src/vs/platform/progress/common/progress.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { onGatewayTokenInvalidated, DEFAULT_API_REQUEST_TIMEOUT_MS } from '../../../web/src/api/http.js';
import type { PluginContributionTarget } from '@backyard/protocol/json/gateway/v2/plugin_commands';
import { gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { captureSearchOwner, pluginCommandRoute } from '../search/target.js';
import { PluginCommandContributions, pluginGatewayContextKey, pluginWorkspaceContextKey, pluginRouteContextKey, pluginTargetKey,
  type FrozenPluginCommand, type PluginCommandOwner } from './pluginCommandRegistry.js';
import { callPluginCommand, watchPluginCommands } from '../../../web/src/api/pluginCommands.js';

interface CommandStream {
  generation?: number;
  target: PluginContributionTarget;
  gatewayTarget?: PluginContributionTarget;
  abort: AbortController;
}

/** 与搜索共用发起编辑器归属；空窗口允许明确的入口 Gateway。 */
export function capturePluginCommandOwner(editors: IEditorService,
  input: IEditorService['activeEditor'] | null = editors.activeEditor): PluginCommandOwner {
  const snapshot = workspaceContext.getSnapshot();
  if (!input && !snapshot.activeId && snapshot.gatewayId && !snapshot.loading && !snapshot.error) return { gatewayId: snapshot.gatewayId };
  return pluginCommandRoute(captureSearchOwner(editors, input));
}

export class PluginCommands extends Disposable {
  private readonly contributions: PluginCommandContributions;
  private readonly streams = new Map<string, CommandStream>();
  private readonly calls = new Set<AbortController>();

  constructor(@IEditorService editors: IEditorService, @IEditorGroupsService groups: IEditorGroupsService, @IContextKeyService context: IContextKeyService,
    @INotificationService notifications: INotificationService) {
    super();
    this.contributions = this._register(new PluginCommandContributions(accessor => capturePluginCommandOwner(accessor.get(IEditorService)),
      (accessor, source, args) => this.execute(accessor, source, args)));
    const gatewayKey = context.createKey<string>(pluginGatewayContextKey, ''), workspaceKey = context.createKey<string>(pluginWorkspaceContextKey, '');
    const routeKey = context.createKey<string>(pluginRouteContextKey, '');
    const scoped = new Map<IContextKeyService, { gateway: ReturnType<typeof context.createKey<string>>; workspace: ReturnType<typeof context.createKey<string>>; route: ReturnType<typeof context.createKey<string>> }>();
    const removeStream = (key: string, stream: CommandStream) => {
      stream.abort.abort();
      this.contributions.remove(stream.target);
      if (stream.gatewayTarget) this.contributions.remove(stream.gatewayTarget);
      this.streams.delete(key);
    };
    let directory: GatewayManagementDirectoryDTO | undefined;
    const update = () => {
      let owner: PluginCommandOwner | undefined;
      try { owner = capturePluginCommandOwner(editors); } catch { /* 未明确归属时不显示其它目标的贡献。 */ }
      gatewayKey.set(owner?.gatewayId ?? ''); workspaceKey.set(owner?.workspaceId ?? ''); routeKey.set(owner?.gatewayConnectionId ?? '');
      for (const group of groups.groups) {
        const service = group.scopedContextKeyService;
        let keys = scoped.get(service);
        if (!keys) { keys = { gateway: service.createKey<string>(pluginGatewayContextKey, ''), workspace: service.createKey<string>(pluginWorkspaceContextKey, ''), route: service.createKey<string>(pluginRouteContextKey, '') }; scoped.set(service, keys); }
        let groupOwner: PluginCommandOwner | undefined;
        try { groupOwner = capturePluginCommandOwner(editors, group.activeEditor); } catch { /* 没有合法归属时清除该组投影。 */ }
        keys.gateway.set(groupOwner?.gatewayId ?? ''); keys.workspace.set(groupOwner?.workspaceId ?? ''); keys.route.set(groupOwner?.gatewayConnectionId ?? '');
      }
      for (const [service, keys] of scoped) if (!groups.groups.some(group => group.scopedContextKeyService === service)) {
        keys.gateway.reset(); keys.workspace.reset(); keys.route.reset(); scoped.delete(service);
      }
      const snapshot = workspaceContext.getSnapshot(), targets = new Map<string, PluginContributionTarget>();
      if (!snapshot.loading && !snapshot.error && snapshot.gatewayId) {
        const addTarget = (target: PluginContributionTarget) => targets.set(pluginTargetKey(target), target);
        addTarget({ gateway_id: snapshot.gatewayId });
        const owners = new Map<string, PluginCommandOwner>();
        const addOwner = (owner: PluginCommandOwner) =>
          owners.set(JSON.stringify([owner.gatewayId, owner.workspaceId ?? null, owner.gatewayConnectionId ?? null]), owner);
        try { addOwner(capturePluginCommandOwner(editors)); } catch { /* 没有当前明确 owner 时仅订阅入口 Gateway。 */ }
        const visibleEditors = new Set<NonNullable<IEditorService['activeEditor']>>();
        if (editors.activeEditor) visibleEditors.add(editors.activeEditor);
        for (const group of groups.groups) if (group.activeEditor) visibleEditors.add(group.activeEditor);
        for (const input of visibleEditors) {
          try { addOwner(capturePluginCommandOwner(editors, input)); } catch { /* 无法确定来源时不发起订阅。 */ }
        }
        for (const owner of owners.values()) {
          if (!owner.workspaceId) continue;
          const matches = snapshot.workspaces.filter(workspace => workspace.gateway_id === owner.gatewayId
            && workspace.workspace_id === owner.workspaceId);
          if (matches.length !== 1) continue;
          const workspace = matches[0];
          const routeOwner = gatewayWorkspaceOwner(workspace);
          let route: PluginContributionTarget;
          if (workspace.connection_kind === 'local' && routeOwner.gatewayId === snapshot.gatewayId) {
            route = { gateway_id: routeOwner.gatewayId };
          } else if (workspace.connection_kind === 'remote_gateway' && owner.gatewayConnectionId) {
            route = { gateway_id: routeOwner.gatewayId, gateway_connection_id: owner.gatewayConnectionId };
          } else continue;
          const target = { ...route, workspace_id: routeOwner.workspaceId };
          addTarget(route); addTarget(target);
        }
      }
      // 同一连接离线或换代后，旧命令立即失效。目录恢复时由同一次对齐重新取得完整贡献。
      const generations = new Map<string, number>();
      for (const [key, target] of targets) {
        if (!target.gateway_connection_id) continue;
        const route = directory?.items.find(item => item.gateway_id === target.gateway_id
          && item.gateway_connection_id === target.gateway_connection_id);
        if (route && (route.status === 'connected' || route.failure_scope === 'rpc')) generations.set(key, route.generation);
        else targets.delete(key);
      }
      // 工作区完整快照已包含 Gateway 贡献，选一个稳定来源发布。
      const gatewaySnapshots = new Map<string, PluginContributionTarget>();
      for (const [key, target] of targets) {
        if (target.workspace_id) continue;
        const source = [...targets.values()].filter(candidate => candidate.workspace_id
          && candidate.gateway_id === target.gateway_id && candidate.gateway_connection_id === target.gateway_connection_id)
          .sort((a, b) => a.workspace_id!.localeCompare(b.workspace_id!))[0];
        if (source) { targets.delete(key); gatewaySnapshots.set(pluginTargetKey(source), target); }
      }
      for (const [key, stream] of this.streams) {
        if (!targets.has(key) || generations.get(key) !== stream.generation
          || JSON.stringify(gatewaySnapshots.get(key)) !== JSON.stringify(stream.gatewayTarget)) {
          removeStream(key, stream);
        }
      }
      for (const [key, target] of targets) if (!this.streams.has(key)) {
        const abort = new AbortController(), gatewayTarget = gatewaySnapshots.get(key), stream = { target, gatewayTarget, abort, generation: generations.get(key) };
        this.streams.set(key, stream);
        const clear = () => {
          if (abort.signal.aborted) return;
          this.contributions.remove(target);
          if (gatewayTarget) this.contributions.remove(gatewayTarget);
        };
        void watchPluginCommands(target, abort.signal, snapshot => {
          if (this.streams.get(key) !== stream || abort.signal.aborted) return;
          try {
            this.contributions.replace(target, snapshot);
            if (gatewayTarget) this.contributions.replace(gatewayTarget, { ...snapshot, workspace_id: undefined });
          } catch (error) { notifications.error(error); }
        }, clear).catch(error => {
          if (abort.signal.aborted) return;
          clear();
          notifications.error(error);
        });
      }
    };
    this._register(toDisposable(workspaceContext.subscribe(update)));
    this._register(editors.onDidActiveEditorChange(update));
    this._register(editors.onDidVisibleEditorsChange(update));
    this._register(groups.onDidAddGroup(update));
    this._register(groups.onDidRemoveGroup(update));
    const lifetime = new AbortController();
    this._register(toDisposable(() => lifetime.abort()));
    void watchGatewayManagementTargets(0, next => {
      directory = next;
      update();
    }, lifetime.signal).catch(error => {
      if (lifetime.signal.aborted) return;
      directory = undefined;
      update();
      notifications.error(error);
    });
    this._register(toDisposable(onGatewayTokenInvalidated(0, reason => {
      if (reason === 'refresh') return;
      directory = undefined;
      for (const [key, stream] of this.streams) removeStream(key, stream);
      for (const call of this.calls) call.abort(new Error(t('plugins.commandIdentityChanged')));
      update();
    })));
    this._register(toDisposable(() => {
      for (const [key, stream] of this.streams) removeStream(key, stream);
      for (const call of this.calls) call.abort(new Error(t('plugins.commandWindowClosed')));
      gatewayKey.reset(); workspaceKey.reset(); routeKey.reset();
      for (const keys of scoped.values()) { keys.gateway.reset(); keys.workspace.reset(); keys.route.reset(); } scoped.clear();
    }));
    update();
  }

  private execute(accessor: ServicesAccessor, source: FrozenPluginCommand, args: unknown[]): Promise<unknown> {
    const progress = accessor.get(IProgressService), notifications = accessor.get(INotificationService);
    const abort = new AbortController(); this.calls.add(abort);
    const release = onConnectionInvalidated(0, source.target,
      () => abort.abort(new Error(t('plugins.commandIdentityChanged'))));
    const timer = setTimeout(() => abort.abort(new Error(t('plugins.commandDeadline'))), DEFAULT_API_REQUEST_TIMEOUT_MS);
    let cancel: (() => Promise<void>) | undefined, cancelled = false;
    const sendCancel = () => {
      cancelled = true;
      void cancel?.().catch(error => notifications.error(error));
    };
    return progress.withProgress({ location: ProgressLocation.Notification, title: source.command.title, cancellable: true }, reporter =>
      callPluginCommand({ ...source.target, package_id: source.publication.binding!.package_id,
        package_version: source.publication.binding!.package_version, plugin_id: source.publication.binding!.plugin_id,
        instance_id: source.publication.instance_id!, registration_id: source.registration!.registration_id,
        command_id: source.command.id }, args, { signal: abort.signal,
        onStarted: handle => { cancel = handle; if (cancelled) sendCancel(); },
        onProgress: (_completed, _total, message) => reporter.report({ message }),
      }), sendCancel)
      .finally(() => { clearTimeout(timer); release(); this.calls.delete(abort); });
  }
}
registerWorkbenchContribution2('backyard.pluginCommands', PluginCommands, WorkbenchPhase.AfterRestored);
