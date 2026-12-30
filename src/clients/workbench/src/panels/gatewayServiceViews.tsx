import GatewayChannelsPanel from '../../../web/src/components/workspace/gateway/channels/GatewayChannelsPanel.js';
import WarmConfirmProvider from '../../../web/src/components/shell/WarmConfirmProvider.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import ListFeedback from '../../../web/src/components/feedback/ListFeedback.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { toAction } from '../../upstream/src/vs/base/common/actions.js';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService, type IContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { IInstantiationService, type ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { INotificationService, Severity } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { ViewPane, type IViewPaneOptions } from '../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { ViewPaneContainer } from '../../upstream/src/vs/workbench/browser/parts/views/viewPaneContainer.js';
import { Extensions, IViewDescriptorService, type IViewContainersRegistry, type IViewsRegistry, ViewContainerLocation } from '../../upstream/src/vs/workbench/common/views.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { t } from '../../../shared/core/i18n/index.js';
import messages from '../../../shared/core/i18n/messages/en.json';
import { gatewayWorkspaceKey, requireGatewayWorkspaceRequestTarget, workspaceOwnerFromKey } from '../../../web/src/api/workspaceIdentity.js';
import GatewayBackendRuntimePanel from '../../../web/src/components/workspace/gateway/GatewayBackendRuntimePanel.js';
import GatewayDiagnosticsPanel from '../../../web/src/components/workspace/gateway/GatewayDiagnosticsPanel.js';
import { errorMessage, errorSummary } from '../../../web/src/utils/errorMessage.js';
import { productStyles } from '../react/productStyles.js';
import { ReactSurface } from '../react/surface.js';
import { managedBackendCommands } from '../workspace/managedBackendCommands.js';
import { gatewayDiagnosticsWorkspaceScoped, gatewayServicePanels } from './gatewayServiceScope.js';
import { createManagementTargetLifecycle, listManagementTargets, managementGateway, managementTargetDisplayName, managementWorkspace,
  onDidChangePanelManagementTarget, selectManagementTarget, type ManagementTarget } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import styles from './gatewayServiceViews.css?text';

const channelsViewId = gatewayServicePanels.channels + '.view';
const runtimeViewId = gatewayServicePanels.runtime + '.view';
// 只保存诊断的展示方式，目标及工作区仍由原面板选择持有。
let workspaceDiagnostics = false;

class GatewayServiceView extends ViewPane {
  private surface?: ReactSurface;
  private readonly diagnosticsWorkspaceKey?: IContextKey<boolean>;
  constructor(options: IViewPaneOptions,
    @IKeybindingService keybindings: IKeybindingService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IConfigurationService configuration: IConfigurationService,
    @IContextKeyService contexts: IContextKeyService,
    @IViewDescriptorService views: IViewDescriptorService,
    @IInstantiationService instantiation: IInstantiationService,
    @IOpenerService opener: IOpenerService,
    @IThemeService themes: IThemeService,
    @IHoverService hover: IHoverService,
    @ICommandService private readonly commands: ICommandService,
    @ILayoutService private readonly workbenchLayout: ILayoutService,
    @ILogService private readonly log: ILogService,
    @INotificationService private readonly notifications: INotificationService,
  ) {
    super(options, keybindings, menus, configuration, contexts, views, instantiation, opener, themes, hover);
    if (options.id === gatewayServicePanels.diagnostics + '.view') this.diagnosticsWorkspaceKey = gatewayDiagnosticsWorkspaceScoped.bindTo(contexts);
    this._register(this.onDidChangeBodyVisibility(() => this.renderContent()));
    this._register(onDidChangePanelManagementTarget(() => this.renderContent()));
    this._register({ dispose: workspaceContext.subscribe(() => this.renderContent()) });
  }

  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    container.style.height = '100%';
    this.surface = this._register(new ReactSurface(container, [...productStyles, styles], message => this.log.error(message), this.workbenchLayout));
    this.renderContent();
  }

  override focus(): void {
    super.focus();
    this.surface?.focus('button:not(:disabled), input:not(:disabled), summary');
  }

  private renderContent(): void {
    if (!this.surface) return;
    const visible = this.isBodyVisible();
    this.diagnosticsWorkspaceKey?.set(workspaceDiagnostics);
    const snapshot = workspaceContext.getSnapshot();
    let body;
    let directoryProblem: string | undefined;
    if (!snapshot.gatewayId) body = snapshot.error
      ? <ListFeedback kind="error" message={snapshot.error} />
      : <ListFeedback kind="loading" message={t('gateway.control.loadingPage')} />;
    else {
      const target = managementGateway('panel');
      let workspace;
      let selectionError: string | undefined;
      if (this.id === runtimeViewId || this.id !== channelsViewId && workspaceDiagnostics) {
        if (!snapshot.loading) {
          try { workspace = managementWorkspace('panel', target); }
          catch (error) { selectionError = snapshot.error ?? errorSummary(error); }
        }
        if (workspace) directoryProblem = snapshot.error ?? undefined;
      }
      const workspaceUnavailable = selectionError ? <ListFeedback kind="error" message={selectionError} />
        : <ListFeedback kind="loading" message={t('gateway.control.loadingPage')} />;
      const scopeKey = JSON.stringify([target.gateway_id, target.gateway_connection_id]);
      if (this.id === channelsViewId) {
        body = visible && <WarmConfirmProvider><GatewayChannelsPanel key={scopeKey}
          target={{ gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id }}
          revision={0} workspaces={snapshot.workspaces}
          onOpenAccount={id => void this.commands.executeCommand('backyard.settings.channels', target, id)
            .catch(error => this.notifications.error(error))}
          onInstallPlugins={() => void this.commands.executeCommand('backyard.plugins.openGateway', target)
            .catch(error => this.notifications.error(error))}
          onShowActions={(anchor, items) => this.menus.showContextMenu({ getAnchor: () => anchor,
            getActions: () => items.map(item => toAction({ id: item.id, label: item.label, enabled: item.enabled,
              run: () => anchor.isConnected ? item.run() : undefined })) })}
          onOpenThread={owner => this.commands.executeCommand<void>('backyard.channels.openThread', owner, target.gateway_connection_id)}
        /></WarmConfirmProvider>;
      } else if (this.id === runtimeViewId) {
        const runBackendCommand = async (kind: keyof typeof managedBackendCommands, workspaceKey: string) => {
          const command = managedBackendCommands[kind], owner = workspaceOwnerFromKey(workspaceKey);
          const initiatingWorkspace = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === workspaceKey);
          const workspaceLabel = initiatingWorkspace ? `${initiatingWorkspace.name} (${owner.workspaceId})` : owner.workspaceId;
          const gatewayName = managementTargetDisplayName(target);
          const gatewayLabel = gatewayName === owner.gatewayId ? gatewayName : `${gatewayName} (${owner.gatewayId})`;
          try { await this.commands.executeCommand<void>(command.id, {
            gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, gateway_connection_id: target.gateway_connection_id,
          }); }
          catch (error) {
            this.notifications.notify({
              severity: Severity.Error,
              message: new Error(`${t(command.label)}：${errorMessage(error)}`, { cause: error }),
              source: t('gateway.runtime.actionSource', gatewayLabel, workspaceLabel),
            });
          }
        };
        body = workspace ? <GatewayBackendRuntimePanel key={JSON.stringify([scopeKey, workspace.workspace_id])}
          workspaces={snapshot.workspaces} workspaceKey={gatewayWorkspaceKey(workspace)} gatewayConnectionId={target.gateway_connection_id}
          onLoadWorkspace={key => runBackendCommand('loadWorkspace', key)} onUnloadWorkspace={key => runBackendCommand('unloadWorkspace', key)}
          onSafeRestartBackend={key => runBackendCommand('safeRestart', key)} onForceRestartBackend={key => runBackendCommand('forceRestart', key)}
          onViewLogs={() => void this.commands.executeCommand('backyard.gateway.diagnostics', target, workspace.workspace_id)
            .catch(error => this.notifications.error(error))}
          onShowForceRestart={(anchor, run) => this.menus.showContextMenu({
            getAnchor: () => anchor,
            getActions: () => [toAction({ id: managedBackendCommands.forceRestart.id, label: t('gateway.workspace.forceRestartAction'),
              run: () => anchor.isConnected ? run() : undefined })],
          })} /> : workspaceUnavailable;
      } else {
        const scopeControl = <label className="gateway-service-diagnostics-scope">
            <input type="checkbox" checked={workspaceDiagnostics} onChange={event => {
              workspaceDiagnostics = event.currentTarget.checked; this.renderContent();
              if (workspaceDiagnostics && (snapshot.loading || snapshot.error)) {
                void workspaceContext.refresh().catch(error => this.notifications.error(error));
              }
            }} />
            {t('gateway.diagnostics.workspaceOnly')}
          </label>;
        body = workspaceDiagnostics && !workspace ? <>{scopeControl}{workspaceUnavailable}</>
            : <GatewayDiagnosticsPanel scopeControl={scopeControl} key={JSON.stringify([scopeKey, workspaceDiagnostics ? workspace?.workspace_id : undefined])}
              apiPort={0} visible={visible} target={{ ...target, workspace_id: workspaceDiagnostics ? workspace?.workspace_id : undefined }}
              onOpenRetention={owner => void this.commands.executeCommand('backyard.settings.openTarget', { ...target, ...owner },
                { source_scope: 'gateway' }, { settingsCategory: 'observability' })
                .catch(error => this.notifications.error(t('gateway.diagnostics.openRetentionFailed', errorSummary(error))))}
              onOpenLog={owner => void this.commands.executeCommand('backyard.output.openLog', owner)
                .catch(error => this.notifications.error(t('gateway.diagnostics.openOutputFailed', errorSummary(error))))} />;
      }
    }
    this.surface.render(<div className="gateway-service-view" data-testid={this.id.slice(0, -'.view'.length)}>{body}{directoryProblem && <div className="gateway-service-problem">
      <PanelFeedback message={directoryProblem} retry={() => void workspaceContext.refresh().catch(error => this.notifications.error(error))} />
    </div>}</div>);
  }
}

const containers = Registry.as<IViewContainersRegistry>(Extensions.ViewContainersRegistry);
const views = Registry.as<IViewsRegistry>(Extensions.ViewsRegistry);
for (const [kind, key, icon, order] of [
  ['channels', 'channels.title', Codicon.commentDiscussion, 11],
  ['runtime', 'gateway.control.runtime', Codicon.pulse, 9],
  ['diagnostics', 'gateway.control.diagnostics', Codicon.inspect, 10],
] as const) {
  const id = gatewayServicePanels[kind], viewId = id + '.view';
  const title = { value: t(key), original: messages[key] };
  const container = containers.registerViewContainer({
    id, title, icon, order, storageId: id, hideIfEmpty: true,
    ctorDescriptor: new SyncDescriptor(ViewPaneContainer, [id, { mergeViewWithContainerWhenSingleView: true }]),
  }, ViewContainerLocation.Panel);
  views.registerViews([{ id: viewId, name: title, ctorDescriptor: new SyncDescriptor(GatewayServiceView) }], container);
  registerAction2(class extends Action2 {
    constructor() { super({ id: 'backyard.gateway.' + kind, title, f1: true }); }
    async run(accessor: ServicesAccessor, explicit?: ManagementTarget | string, workspaceId?: string): Promise<void> {
      const views = accessor.get(IViewsService), quick = accessor.get(IQuickInputService);
      const requested = typeof explicit === 'object' ? { ...explicit } : explicit;
      if (kind === 'runtime' || workspaceId !== undefined) await workspaceContext.ensureReady();
      else await workspaceContext.ensureGatewayReady();
      const lifetime = createManagementTargetLifecycle(t('workbench.managementTarget.accessChanged'));
      try {
        let target = typeof requested === 'object' ? requested : managementGateway('panel', requested);
        if (target.gateway_id !== lifetime.entryGatewayId && !target.gateway_connection_id) {
          const routes = (await listManagementTargets(lifetime.signal)).filter(route => route.gateway_id === target.gateway_id);
          lifetime.check();
          if (!routes.length) throw new Error(t('gateway.connections.ownerUnavailable'));
          const route = routes.length === 1 ? routes[0] : (await quick.pick(routes.map(route => ({
            label: route.name, description: route.ssh_config_host ?? route.host, detail: route.connection_error, route,
          })), { title: title.value }, lifetime.token))?.route;
          lifetime.check();
          if (!route) return;
          target = route;
        }
        if (workspaceId !== undefined) requireGatewayWorkspaceRequestTarget(workspaceContext.getSnapshot().workspaces,
          { gatewayId: target.gateway_id, workspaceId });
        const explicitScope = requested !== undefined || workspaceId !== undefined;
        if (kind === 'diagnostics' && explicitScope) workspaceDiagnostics = workspaceId !== undefined;
        if (explicitScope || target.gateway_connection_id !== managementGateway('panel').gateway_connection_id) {
          selectManagementTarget('panel', target, workspaceId);
        }
        if (!await views.openView(viewId, true)) throw new Error(t('workbench.resource.panelUnavailable'));
      } finally { lifetime.dispose(); }
    }
  });
}
