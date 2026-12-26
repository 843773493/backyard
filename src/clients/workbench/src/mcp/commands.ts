import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { t } from '../../../shared/core/i18n/index.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IInstantiationService, type ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IMcpService } from '../../upstream/src/vs/workbench/contrib/mcp/common/mcpTypes.js';
import { openWorkspaceMcpServerCommand, WorkspaceMcpService } from './service.js';
import { WorkspaceMcpServer } from './server.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { requestJson, gatewayWorkspaceRequestHeaders, unwrapApiData } from '../../../web/src/api/http.js';
import { managementGateway, managementWorkspace, managementTargetDisplayName, selectManagementTarget } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { RegistrationInput } from './registrationEditor.js';
import { changeRegistration, registrationActions } from './configuration.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { workspaceFileSource } from '../workspace/workspaceFiles.js';
import type { APIResponse } from '../../../web/src/types/backend.js';
import type { WorkspaceFileRootsDTO } from '@backyard/protocol/json/workspace/v2/public';
import { errorMessage, ReportedError } from '../../../web/src/utils/errorMessage.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import type { IView } from '../../upstream/src/vs/workbench/common/views.js';
import { PluginEditorInput } from '../extensions/packages/pluginEditor.js';
import { IExtensionsWorkbenchService } from '../../upstream/src/vs/workbench/contrib/extensions/common/extensions.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { McpWorkspaceRequestTarget } from './catalog.js';


/** 原详情和菜单共用同一精确对象；配置及插件参数继续交各自原 owner。 */
export async function configureWorkspaceMcpServer(accessor: ServicesAccessor, server: WorkspaceMcpServer, pluginParameters = false): Promise<void> {
  const service = accessor.get(IMcpService), commands = accessor.get(ICommandService);
  if (!(service instanceof WorkspaceMcpService) || !service.servers.get().includes(server) || !server.data) {
    throw new Error(t('workbench.mcp.serverRemoved'));
  }
  const target = { ...server.catalog.target };
  if (pluginParameters) {
    const plugin = server.data.service;
    if (!plugin) throw new Error(t('workbench.mcp.pluginParametersUnavailable'));
    await commands.executeCommand('backyard.settings.pluginParameters', { gateway_id: plugin.gateway_id,
      gateway_connection_id: target.gateway_connection_id, workspace_id: plugin.workspace_id ?? undefined,
      package_id: plugin.package_id, package_version: plugin.package_version, plugin_id: plugin.plugin_id });
  } else {
    await commands.executeCommand('backyard.settings.openTarget', { gateway_id: target.gateway_id,
      gateway_connection_id: target.gateway_connection_id, name: target.gateway_id,
      connection_kind: target.gateway_id === workspaceContext.getSnapshot().gatewayId ? 'local' : 'remote_gateway' },
    { workspace_id: target.workspace_id, source_scope: 'workspace' }, { settingsCategory: 'agents', settingsGroup: 'mcp' });
  }
}

/** 跳转原插件详情，插件生命周期继续由原配置及 Gateway owner 管理。 */
export async function manageWorkspaceMcpPlugin(accessor: ServicesAccessor, server: WorkspaceMcpServer): Promise<void> {
  const plugin = server.data?.service;
  if (!plugin) throw new Error(t('workbench.mcp.pluginParametersUnavailable'));
  const target = { gateway_id: plugin.gateway_id, gateway_connection_id: server.catalog.target.gateway_connection_id };
  const workspace = plugin.workspace_id ? { ...target, workspace_id: plugin.workspace_id, backend_id: server.catalog.target.backend_id } : undefined;
  await accessor.get(IEditorService).openEditor(new PluginEditorInput(target, workspace, workspace ? 'workspace' : 'gateway',
    plugin.package_id, plugin.package_version, plugin.plugin_id, plugin.plugin_id), { pinned: true });
}

registerAction2(class extends Action2 {
  constructor() { super({ id: "backyard.mcp.fromTemplate", title: t("workbench.mcp.addService") }); }
  async run(accessor: ServicesAccessor, target: McpWorkspaceRequestTarget, name: string): Promise<void> {
    const entry = workspaceContext.getSnapshot().gatewayId;
    if (!entry) throw new Error(t("workbench.mcp.gatewayNotInitialized"));
    await accessor.get(IEditorService).openEditor(new RegistrationInput({ ...target }, entry,
      target.gateway_id + " · " + target.workspace_id, undefined, name), { pinned: true });
  }
});

const mcpPanel = ContextKeyExpr.equals('view', 'backyard.mcp.view');
for (const kind of ['add', 'refresh'] as const) registerAction2(class extends Action2 {
  constructor() { super({ id: `backyard.mcp.${kind}`, title: { value: t(kind === 'add' ? 'workbench.mcp.addService' : 'workbench.mcp.refreshStatus'),
    original: kind === 'add' ? 'Add MCP Service' : 'Refresh MCP Services' }, icon: kind === 'add' ? Codicon.add : Codicon.refresh,
    menu: { id: MenuId.ViewTitle, when: mcpPanel, group: 'navigation', order: kind === 'add' ? 1 : 2 } }); }
  async run(accessor: ServicesAccessor): Promise<void> {
    if (kind === 'add') { await addWorkspaceMcpConfiguration(accessor); return; }
    const service = accessor.get(IMcpService);
    if (!(service instanceof WorkspaceMcpService)) throw new Error(t('workbench.mcp.commandOwnerMissing'));
    await service.queryLocal({ refresh: true });
  }
});
for (const kind of ['configure', 'plugins'] as const) registerAction2(class extends Action2 {
  constructor() { super({ id: `backyard.mcp.${kind}`, title: { value: t(kind === 'configure' ? 'workbench.mcp.configureServices' : 'workbench.mcp.managePlugins'),
    original: kind === 'configure' ? 'View Configuration' : 'Manage Service Plugins' },
    icon: kind === 'configure' ? Codicon.gear : Codicon.extensions,
    menu: { id: MenuId.ViewTitle, when: mcpPanel, group: '2_management', order: kind === 'configure' ? 1 : 2 } }); }
  async run(accessor: ServicesAccessor, route?: McpWorkspaceRequestTarget): Promise<void> {
    if (kind === 'plugins') {
      const target = route ? { gateway_id: route.gateway_id, gateway_connection_id: route.gateway_connection_id,
        name: route.gateway_id, connection_kind: route.gateway_id === workspaceContext.getSnapshot().gatewayId ? 'local' : 'remote_gateway' }
        : managementGateway('panel');
      selectManagementTarget('extensions', target, route?.workspace_id);
      await accessor.get(IExtensionsWorkbenchService).openSearch(''); return;
    }
    const target = managementGateway('panel'), workspace = managementWorkspace('panel', target);
    await accessor.get(ICommandService).executeCommand('backyard.settings.openTarget', target,
      { workspace_id: workspace.workspace_id, source_scope: 'workspace' }, { settingsCategory: 'agents', settingsGroup: 'mcp' });
  }
});

registerAction2(class extends Action2 {
  constructor() { super({ id: openWorkspaceMcpServerCommand, title: { value: t('workbench.mcp.openServer'), original: actionTitles['workbench.mcp.openServer'] }, f1: false }); }
  async run(accessor: ServicesAccessor, supplied: { target: McpWorkspaceRequestTarget; serverId: string; registrationId?: string; showOptions?: boolean; referenceAction?: 'view' | 'retain' }): Promise<void> {
    const service = accessor.get(IMcpService), commands = accessor.get(ICommandService);
    if (!(service instanceof WorkspaceMcpService)) throw new Error(t('workbench.mcp.commandOwnerMissing'));
    const dialogs = accessor.get(IDialogService), views = accessor.get(IViewsService);
    const target = { ...supplied.target }, serverId = supplied.serverId, showOptions = supplied.showOptions;
    const servers = await service.queryWorkspace(target);
    const server = servers.find(item => item.name === serverId);
    if (!server || (supplied.registrationId && server.data?.registration_id !== supplied.registrationId)) throw new Error(t('workbench.mcp.workspaceServerRemoved', serverId));
    if (supplied.referenceAction) {
      const entry = workspaceContext.getSnapshot().gatewayId;
      if (!entry || !supplied.registrationId) throw new Error(t('workbench.mcp.serverRemoved'));
      if (supplied.referenceAction === 'retain') {
        if (!server.data?.available_actions.includes('retain')) throw new Error(t('workbench.mcp.serverRemoved'));
        const saved = await changeRegistration(target, entry, dialogs, 'retain',
          { server_id: serverId, registration_id: supplied.registrationId });
        if (saved) await server.catalog.refresh();
        return;
      }
      selectManagementTarget('panel', { ...managementGateway('panel', target.gateway_id),
        gateway_connection_id: target.gateway_connection_id }, target.workspace_id);
      const panel = await views.openView<IView & { revealServer(id: string): Promise<boolean> }>('backyard.mcp.view', false);
      if (!await panel?.revealServer(server.id)) throw new Error(t('workbench.mcp.workspaceServerRemoved', serverId));
    }
    if (showOptions) await commands.executeCommand('workbench.mcp.serverOptions', server.id);
    else await service.open(server);
  }
});

/** 面板、命令和文件夹入口都在打开编辑器前冻结目标。 */
export async function addWorkspaceMcpConfiguration(accessor: ServicesAccessor, configUri?: URI | string): Promise<void> {
  const editors = accessor.get(IEditorService), notifications = accessor.get(INotificationService);
  try {
    if (workspaceContext.getSnapshot().loading) await workspaceContext.refresh();
    const initial = workspaceContext.getSnapshot();
    if (initial.error) throw new Error(initial.error);
    if (!initial.gatewayId) throw new Error(t('workbench.mcp.gatewayNotInitialized'));
    const selected = managementGateway('panel');
    let workspace = managementWorkspace('panel', selected);
    let folder: ReturnType<typeof workspaceFileSource> | undefined;
    if (configUri !== undefined) {
      const resource = typeof configUri === 'string' ? URI.parse(configUri, true) : configUri;
      if (!URI.isUri(resource)) throw new Error(t('workbench.mcp.rootUriRequired'));
      if (/(?:^|[/\\])(?:\.mcp\.json|\.vscode[/\\]mcp\.json)$/.test(resource.path)) throw new Error(t('workbench.mcp.unsupportedConfigSource'));
      folder = workspaceFileSource(resource);
      if (folder.gatewayId !== selected.gateway_id || folder.path !== folder.root) throw new Error(t('workbench.mcp.exactRootRequired'));
      const found = initial.workspaces.find(item => item.gateway_id === selected.gateway_id && item.workspace_id === folder?.workspaceId);
      if (!found) throw new Error(t('workbench.mcp.folderNotReady'));
      workspace = found;
    }
    if (!selected.gateway_connection_id && workspace.status !== 'ready') throw new Error(t('workbench.mcp.noReadyWorkspace'));
    const route = { gateway_id: workspace.gateway_id, workspace_id: workspace.workspace_id, backend_id: workspace.backend_id,
      gateway_connection_id: selected.gateway_connection_id };
    if (folder) {
      const roots = unwrapApiData(await requestJson<APIResponse<WorkspaceFileRootsDTO>>(0, '/api/v1/workspace/files/roots', {
        headers: gatewayWorkspaceRequestHeaders(route), cache: 'no-store',
      }));
      if (folder.root !== roots.workspace_uri) throw new Error(t('workbench.mcp.rootMismatch'));
    }
    await editors.openEditor(new RegistrationInput(route, initial.gatewayId,
      `${managementTargetDisplayName(selected)} · ${workspace.name}`), { pinned: true });
  } catch (cause) {
    notifications.error(cause instanceof Error ? cause : errorMessage(cause));
    throw new ReportedError(errorMessage(cause), cause);
  }
}

/** 原命令只操作明确选中对象；通配启动也冻结本次所选工作区的对象集合。 */
export async function runWorkspaceMcpCommand(accessor: ServicesAccessor, id: unknown, action: 'start' | 'stop' | 'restart' | 'output', options?: { waitForLiveTools?: boolean }): Promise<void> {
  const service = accessor.get(IMcpService);
  if (!(service instanceof WorkspaceMcpService)) throw new Error(t('workbench.mcp.commandOwnerMissing'));
  if (typeof id !== 'string') throw new Error(t('workbench.mcp.exactServerRequired'));
  if (options?.waitForLiveTools) throw new Error(t('workbench.mcp.useAgentTools'));
  const servers = id === '*' && action === 'start' ? [...service.local] : service.servers.get().filter(server => server.id === id);
  if (!servers.length) throw new Error(t('workbench.mcp.serverRemoved'));
  for (const server of servers) {
    if (action === 'start') await server.start();
    else if (action === 'stop') await server.stop();
    else if (action === 'output') await server.showOutput();
    else await server.reconnect();
  }
}

/** 原 Server Options 命令只对选中对象携带的目标操作，不再进入浏览器的 OAuth／enablement owner。 */
export async function showWorkspaceMcpOptions(accessor: ServicesAccessor, id: string): Promise<void> {
  const service = accessor.get(IMcpService);
  if (!(service instanceof WorkspaceMcpService)) throw new Error(t('workbench.mcp.commandOwnerMissing'));
  const server = service.servers.get().find(server => server.id === id);
  if (!(server instanceof WorkspaceMcpServer)) throw new Error(t('workbench.mcp.serverRemoved'));
  const items = workspaceMcpActions(accessor, server);
  const pick = await accessor.get(IQuickInputService).pick(items, { placeHolder: `${server.label} · ${server.catalog.label} · ${server.statusLabel}` });
  await pick?.run();
}

/** 详情、面板上下文菜单和快速访问使用同一组动作。 */
export function workspaceMcpActions(accessor: ServicesAccessor, server: WorkspaceMcpServer) {
  const service = accessor.get(IMcpService), instantiation = accessor.get(IInstantiationService);
  if (!(service instanceof WorkspaceMcpService) || !service.servers.get().includes(server)) throw new Error(t('workbench.mcp.serverRemoved'));
  const items: (IQuickPickItem & { run: () => Promise<void> })[] = [];
  if (server.canConnect) items.push({ label: t('workbench.mcp.startServer'), run: async () => { await server.start(); } });
  if (server.canAuthorize) items.push({ label: t('workbench.mcp.authorize'), run: () => server.authorize() });
  if (server.canStop) items.push({ label: server.isPending ? t('workbench.mcp.cancelConnection') : t('workbench.mcp.stopServer'), run: () => server.stop() });
  if (server.canStop && !server.isPending) items.push({ label: t('workbench.mcp.reconnect'), run: () => server.reconnect() });
  items.push({ label: t('workbench.mcp.showDetails'), run: () => service.open(server) }, { label: t('workbench.mcp.refreshStatus'), run: () => server.catalog.refresh({ refresh: true }) });
  const configure = (pluginParameters = false) => instantiation.invokeFunction(configureWorkspaceMcpServer, server, pluginParameters);
  items.push({ label: t('workbench.mcp.configurationSource'), run: () => configure() });
  if (server.data?.service) items.push({ label: t('workbench.mcp.managePlugin'), run: () => instantiation.invokeFunction(manageWorkspaceMcpPlugin, server) },
    { label: t('workbench.mcp.pluginParameters'), run: () => configure(true) });
  const dialogs = accessor.get(IDialogService), editors = accessor.get(IEditorService), clipboard = accessor.get(IClipboardService);
  const data = server.data, entry = workspaceContext.getSnapshot().gatewayId;
  items.push({ label: t('workbench.mcp.copyId'), run: () => clipboard.writeText(server.name) });
  if (data && entry && !server.catalog.snapshot.error) {
    const route = server.catalog.target;
    for (const action of ['edit', 'retain', 'enable', 'disable', 'stop', 'remove'] as const) {
      if (!data.available_actions.includes(action)) continue;
      items.push({ label: registrationActions[action], run: async () => {
        if (action === 'edit') {
          if (!data.definition) throw new Error(t('workbench.mcp.sourceReadonly'));
          await editors.openEditor(new RegistrationInput(route, entry, server.catalog.label, data), { pinned: true });
          return;
        }
        const saved = await changeRegistration(route, entry, dialogs, action,
          { server_id: data.server_id, registration_id: data.registration_id });
        if (saved) await server.catalog.refresh();
      } });
    }
  }
  return items;
}
