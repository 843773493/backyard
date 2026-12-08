import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { t } from '../../../shared/core/i18n/index.js';
import { triggerDownload } from '../../upstream/src/vs/base/browser/dom.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IDialogService, IFileDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IProgressService, ProgressLocation } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { Extensions, type IViewContainersRegistry, type IViewsRegistry } from '../../upstream/src/vs/workbench/common/views.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { CONFIGURATION_ACTION, CONFIGURATION_VIEW_ID, DebugConfigurationPane, listWorkspaceConfigurations, pickDebugWorkspace, workspaceConfigurations,
  type ConfigurationAction } from './configurationPane.js';
import { fromScope, selectBreakpointConfiguration } from './breakpoints.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { DebugModel } from '../../upstream/src/vs/workbench/contrib/debug/common/debugModel.js';
import { IDebugService, VIEWLET_ID, type IDebugAdapterFactory } from '../../upstream/src/vs/workbench/contrib/debug/common/debug.js';
import type { NodeDebugCapabilitiesDTO, NodeDebugConfigurationDTO, NodeDebugDebuggerContributionsDTO, NodeDebugStartRequest, NodeDebugStateDTO, NodeDebugRunReferenceDTO, NodeDebugConfigurationDraftRequest, WorkspaceFileRootsDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { gateway, type ThreadOwner } from '../workspace/agentApi.js';
import { ThreadPane } from '../sessions/threadPane.js';
import type { SearchInvocationOptions } from '../search/target.js';
import type { ResourcePick } from '../search/quickAccess/quickAccessPicks.js';
import { PluginDebugAdapter, launchContext, type DebugSelection, type DebugTarget, type PluginDebugConfiguration } from './adapter.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';

/** 每窗口的同一调试服务只保留一个 dispatcher，配置与实例身份来自各自原生 session。 */
const adapterFactories = new WeakMap<IDebugService, IDebugAdapterFactory>();
function factoryFor(debug: IDebugService): IDebugAdapterFactory {
  let factory = adapterFactories.get(debug);
  if (!factory) {
    factory = {
      async substituteVariables(_folder, config) { launchContext(config); return config; },
      async runInTerminal() { throw new Error(t('workbench.debug.terminalUnavailable')); },
      createDebugAdapter: session => new PluginDebugAdapter(session, debug.getModel() as DebugModel),
    };
    adapterFactories.set(debug, factory);
  }
  return factory;
}

const manageDebugId = 'boxteam.debug.manage';
registerAction2(class ManagePluginDebug extends Action2 {
  constructor() {
    super({
      id: manageDebugId,
      title: { value: t('workbench.debug.manage'), original: actionTitles['workbench.debug.manage'] },
      icon: Codicon.debug,
      f1: true,
      menu: { id: MenuId.ViewContainerTitle, when: ContextKeyExpr.equals('viewContainer', VIEWLET_ID),
        group: 'navigation', order: 5 },
    });
  }

  async run(accessor: ServicesAccessor): Promise<void> {
    const quick = accessor.get(IQuickInputService);
    const services = debugServices(accessor);
    const { editors, transfer } = services;
    const scope = await quick.pick([
      { label: t('workbench.debug.workspace'), description: t('workbench.debug.workspaceScopeHint'), thread: false },
      { label: t('workbench.debug.threadConfigurations'), description: t('workbench.debug.threadScopeHint'), thread: true },
    ], { title: t('workbench.debug.manage') });
    if (!scope) return;
    if (scope.thread) {
      const owner = await chooseThread(editors, quick);
      if (owner) await manageThreadConfiguration(quick, services, { owner, ...transfer });
      return;
    }
    const owner = await pickDebugWorkspace(quick);
    if (!owner) return;
    const { configurations, runs } = await listWorkspaceConfigurations(owner);
    const chosen = await quick.pick(configurations.map(configuration => ({ configuration, label: configuration.name,
      detail: configuration.script_path ?? undefined, run: runs.get(configuration.configuration_id),
    })), { title: owner.title, matchOnDetail: true });
    if (chosen) await runConfiguration(services, { ...owner, source: 'workspace', configurationId: chosen.configuration.configuration_id },
      chosen.configuration, chosen.run ? 'attach' : 'start', chosen.run);
  }
});

const debugContainer = Registry.as<IViewContainersRegistry>(Extensions.ViewContainersRegistry).get(VIEWLET_ID);
if (!debugContainer) throw new Error(t('workbench.view.upstreamPanelMissing', VIEWLET_ID));
Registry.as<IViewsRegistry>(Extensions.ViewsRegistry).registerViews([{
  id: CONFIGURATION_VIEW_ID,
  name: { value: t('workbench.debug.workspace'), original: actionTitles['workbench.debug.workspace'] },
  ctorDescriptor: new SyncDescriptor(DebugConfigurationPane),
  order: 0, weight: 45, canToggleVisibility: true, canMoveView: true,
}], debugContainer);

for (const action of [
  { id: 'create', key: 'workbench.debug.createConfiguration', icon: Codicon.add },
  { id: 'refresh', key: 'workbench.debug.refreshConfigurations', icon: Codicon.refresh },
] as const) {
  registerAction2(class extends Action2 {
    constructor() {
      super({ id: CONFIGURATION_VIEW_ID + '.' + action.id, title: t(action.key), icon: action.icon,
        menu: { id: MenuId.ViewTitle, when: ContextKeyExpr.equals('view', CONFIGURATION_VIEW_ID), group: 'navigation', order: action.id === 'create' ? 0 : 1 } });
    }
    async run(accessor: ServicesAccessor): Promise<void> {
      await accessor.get(IViewsService).getActiveViewWithId<DebugConfigurationPane>(CONFIGURATION_VIEW_ID)?.[action.id]();
    }
  });
}

function debugServices(accessor: ServicesAccessor) {
  return { debug: accessor.get(IDebugService), notification: accessor.get(INotificationService),
    editors: accessor.get(IEditorService), progress: accessor.get(IProgressService), dialogs: accessor.get(IDialogService),
    transfer: { dialogs: accessor.get(IFileDialogService), files: accessor.get(IFileService) } };
}

function reportProgress<T>(progress: IProgressService, title: string, task: () => Promise<T>): Promise<T> {
  return progress.withProgress({ location: ProgressLocation.Notification, title }, task);
}

registerAction2(class StartPluginDebug extends Action2 {
  constructor() { super({ id: 'boxteam.debug.start', title: { value: t('workbench.debug.startScript'), original: actionTitles['workbench.debug.startScript'] }, f1: true }); }

  run(accessor: ServicesAccessor): Promise<void> { return openPluginDebug(accessor, 'launch'); }
});

registerAction2(class AttachPluginDebug extends Action2 {
  constructor() {
    super({ id: 'boxteam.debug.attach', title: { value: t('workbench.debug.attachRun'), original: actionTitles['workbench.debug.attachRun'] },
      f1: true });
  }

  run(accessor: ServicesAccessor, explicit?: Readonly<ThreadOwner>, runId?: string): Promise<void> {
    return openPluginDebug(accessor, 'attach', explicit, runId);
  }
});

async function chooseThread(editors: IEditorService, quick: IQuickInputService): Promise<Readonly<ThreadOwner> | undefined> {
  const active = editors.activeEditorPane;
  const threads = editors.visibleEditorPanes.filter(pane => pane instanceof ThreadPane)
    .flatMap(pane => {
      const target = pane.threadTarget;
      return target ? [{ pane, owner: Object.freeze({ ...target.input.owner }) }] : [];
    });
  const originating = active instanceof ThreadPane ? threads.find(item => item.pane === active) : undefined;
  if (active instanceof ThreadPane && !originating) throw new Error(t('workbench.debug.originNotReady'));
  if (!threads.length) throw new Error(t('workbench.debug.openThreadFirst'));
  const selected = originating ?? await quick.pick(threads.map(item => ({ ...item, label: item.owner.title,
    description: `${item.owner.gatewayId} · ${item.owner.workspaceId}`, detail: `${item.owner.sessionId} / ${item.owner.threadId}` })), { title: t('workbench.debug.chooseThread') });
  return selected?.owner;
}

async function openPluginDebug(accessor: ServicesAccessor, request: 'launch' | 'attach',
  explicit?: Readonly<ThreadOwner>, expectedRunId?: string): Promise<void> {
    const editors = accessor.get(IEditorService), quick = accessor.get(IQuickInputService), debug = accessor.get(IDebugService);
    const notification = accessor.get(INotificationService);
    let invalidated = false;
    const releaseToken = onGatewayTokenInvalidated(0, () => { invalidated = true; });
    try {
      const owner = explicit ?? await chooseThread(editors, quick);
      if (!owner) return;
      const assertOwner = () => {
        if (invalidated || !editors.visibleEditorPanes.some(pane => pane instanceof ThreadPane
          && pane.threadTarget?.input.owner.threadId === owner.threadId
          && pane.threadTarget.input.owner.sessionId === owner.sessionId
          && pane.threadTarget.input.owner.workspaceKey === owner.workspaceKey)) throw new Error(t('workbench.debug.originExpired'));
      };
      assertOwner();
      const query = new URLSearchParams({ session_id: owner.sessionId, thread_id: owner.threadId });
      const selection = { ...owner, source: 'thread' } as const;
      if (request === 'attach') {
        const run = await gateway.request<NodeDebugRunReferenceDTO | null>(
          `/api/v1/debug/node/runs/current?${query}`, {}, owner.workspaceKey);
        if (!run || (expectedRunId && run.run_id !== expectedRunId) || !['paused', 'running'].includes(run.status)) throw new Error(t('workbench.debug.noAttachableRun'));
        const configuration = await gateway.request<NodeDebugConfigurationDTO>(
          `/api/v1/debug/node/configurations/${encodeURIComponent(run.configuration_id)}?${query}`, {}, owner.workspaceKey);
        if (!expectedRunId && !await quick.pick([{ label: configuration.name, description: run.status }], { title: t('workbench.debug.attachRun') })) return;
        assertOwner();
        await selectAndAttach(debug, notification, selection, run, configuration.name, { assertOwner });
        return;
      }
      const binding = await readyDebugger(owner);
      const configurations = await gateway.request<NodeDebugConfigurationDTO[]>(`/api/v1/debug/node/configurations?${query}`, {}, owner.workspaceKey);
      const picked = await quick.pick([
        ...configurations.map(configuration => ({ label: configuration.name, description: configuration.script_path, configuration })),
        { label: t('workbench.debug.enterScript'), description: t('workbench.debug.scriptInputDescription'), configuration: undefined },
      ], { title: `${binding.label} · ${owner.title}`, placeHolder: t('workbench.debug.configurationHint') });
      if (!picked) return;
      const configuration = picked?.configuration;
      const path = configuration?.script_path ?? await quick.input({ title: t('workbench.debug.targetScript'), prompt: `${owner.gatewayId} · ${owner.workspaceId}`, placeHolder: t('workbench.debug.scriptPathHint'), validateInput: async value => value.trim() ? undefined : t('workbench.debug.scriptPathRequired') });
      if (!path) return;
      assertOwner();
      const run = configuration
        ? await gateway.request<NodeDebugRunReferenceDTO>(
          `/api/v1/debug/node/configurations/${encodeURIComponent(configuration.configuration_id)}/start?${query}&expected_revision=${configuration.revision}&debugger_registration_id=${encodeURIComponent(binding.registration_id)}`,
          { method: 'POST' }, owner.workspaceKey)
        : await startThreadRun(owner, { session_id: owner.sessionId, thread_id: owner.threadId,
          path, args: [], breakpoints: [], debugger_registration_id: binding.registration_id,
        }, binding.registration_id);
      await selectAndAttach(debug, notification, selection, run, configuration?.name ?? path, { assertOwner });

    } finally { releaseToken(); }
}

async function startThreadRun(owner: Readonly<ThreadOwner>, start: NodeDebugStartRequest, registrationId: string): Promise<NodeDebugRunReferenceDTO> {
  const state = await gateway.request<NodeDebugStateDTO>('/api/v1/debug/node/start',
    { method: 'POST', body: JSON.stringify(start) }, owner.workspaceKey);
  if (!state.run_id || !state.active_configuration_id || !state.debugger_binding || state.debugger_binding.registration_id !== registrationId) {
    throw new Error(t('workbench.debug.launchReceiptMismatch'));
  }
  return { run_id: state.run_id, configuration_id: state.active_configuration_id, status: state.status,
    script_path: state.script_path ?? start.path, session_id: state.session_id,
    thread_id: state.thread_id, debugger_binding: state.debugger_binding, error_message: state.error_message };
}

async function readyDebugger(owner: DebugTarget) {
  const published = await gateway.request<NodeDebugDebuggerContributionsDTO>(
    `/api/v1/debug/node/debugger-contributions?workspace_id=${encodeURIComponent(owner.workspaceId)}`, {}, owner.workspaceKey);
  if (published.gateway_id !== owner.gatewayId || published.workspace_id !== owner.workspaceId) throw new Error(t('workbench.debug.declarationOwnerMismatch'));
  const candidates = published.debuggers.filter(item => item.type === 'node');
  if (candidates.length !== 1) throw new Error(t('workbench.debug.noDebugger'));
  return candidates[0];
}

async function selectAndAttach(debug: IDebugService, notification: INotificationService, owner: DebugSelection,
  run: NodeDebugRunReferenceDTO, name: string,
  options: { assertOwner?: () => void; keepBreakpointSelection?: boolean } = {}): Promise<void> {
  const binding = run.debugger_binding;
  const matchesScope = owner.source === 'thread' ? run.session_id === owner.sessionId && run.thread_id === owner.threadId
    : !run.session_id && !run.thread_id && run.configuration_id === owner.configurationId;
  if (!matchesScope || !binding || binding.gateway_id !== owner.gatewayId || binding.workspace_id !== owner.workspaceId) {
    throw new Error(t('workbench.debug.launchReceiptMismatch'));
  }
  if (!['paused', 'running'].includes(run.status)) throw new Error(run.error_message ?? t('workbench.debug.noAttachableRun'));
  const roots = await gateway.request<WorkspaceFileRootsDTO>('/api/v1/workspace/files/roots', {}, owner.workspaceKey);
  options.assertOwner?.();
  if (!options.keepBreakpointSelection
    && !await selectBreakpointConfiguration(debug, notification, owner, run.configuration_id, name, roots)) return;
  options.assertOwner?.();
  const existing = debug.getModel().getSessions().find(session => {
    const context = (session.configuration as Partial<PluginDebugConfiguration>).pluginDebug;
    return context?.owner.workspaceKey === owner.workspaceKey && context.runId === run.run_id;
  });
  if (existing) { await debug.focusStackFrame(undefined, undefined, existing, { explicit: true }); return; }
  const config: PluginDebugConfiguration = { type: `boxteam-plugin:${binding.package_id}/${binding.plugin_id}/${binding.type}`, request: 'attach',
    name: `${name} · ${owner.title}`, pluginDebuggerRegistration: binding.registration_id,
    pluginDebug: { launchId: crypto.randomUUID(), owner, debugger: binding, rootUris: [roots.workspace_uri, roots.filesystem_uri], runId: run.run_id, configurationId: run.configuration_id } };
  const resources = new DisposableStore();
  resources.add(debug.getAdapterManager().registerPluginDebugger(binding.registration_id, {
    type: config.type, label: 'Node.js', languages: ['javascript', 'javascriptreact'],
  }, factoryFor(debug)));
  resources.add(debug.onDidEndSession(event => {
    const ended = (event.session.configuration as Partial<PluginDebugConfiguration>).pluginDebug;
    if (ended?.launchId === config.pluginDebug.launchId && !event.restart) resources.dispose();
  }));
  try { if (!await debug.startDebugging(undefined, config)) resources.dispose(); }
  catch (error) { resources.dispose(); throw error; }
}

async function startSavedConfiguration(owner: DebugSelection, configuration: NodeDebugConfigurationDTO, replaceRunId?: string) {
  const query = fromScope(owner);
  query.set('expected_revision', String(configuration.revision));
  if (replaceRunId) query.set('replace_run_id', replaceRunId);
  return gateway.request<NodeDebugRunReferenceDTO>(
    `/api/v1/debug/node/configurations/${encodeURIComponent(configuration.configuration_id)}/start?${query}`,
    { method: 'POST' }, owner.workspaceKey);
}

CommandsRegistry.registerCommand('boxteam.debug.restartFocusedRun', async (accessor, config: PluginDebugConfiguration) => {
  const { debug, notification, progress } = debugServices(accessor);
  const { owner, configurationId, runId } = launchContext(config);
  await reportProgress(progress, t('workbench.debug.startingRun', config.name), async () => {
    const prefix = owner.source === 'workspace' ? '/workspace' : '';
    const configuration = await gateway.request<NodeDebugConfigurationDTO>(
      `/api/v1/debug/node${prefix}/configurations/${encodeURIComponent(configurationId)}?${fromScope(owner)}`,
      {}, owner.workspaceKey);
    const next = await startSavedConfiguration(owner, configuration, runId);
    await selectAndAttach(debug, notification, owner, next, configuration.name, { keepBreakpointSelection: true });
  });
});

registerAction2(class ManageWorkspaceDebug extends Action2 {
  constructor() {
    super({ id: 'boxteam.debug.workspace', title: { value: t('workbench.debug.workspace'), original: actionTitles['workbench.debug.workspace'] },
      f1: true });
  }

  async run(accessor: ServicesAccessor): Promise<void> {
    await accessor.get(IViewsService).openView(CONFIGURATION_VIEW_ID, true);
  }
});

async function runConfiguration(
  { debug, notification, progress }: ReturnType<typeof debugServices>, owner: DebugSelection,
  configuration: NodeDebugConfigurationDTO, action: 'start' | 'attach' | 'restart', visibleRun?: NodeDebugRunReferenceDTO,
): Promise<void> {
  await reportProgress(progress, t(action === 'attach' ? 'workbench.debug.attachingRun' : 'workbench.debug.startingRun', configuration.name), async () => {
    // 已展示的运行只可按精确身份附加或替换；未展示的活动运行可以按配置明确查询。
    let run = visibleRun;
    if (action === 'attach' && !run) {
      const query = fromScope(owner);
      if (owner.source === 'workspace') query.set('configuration_id', configuration.configuration_id);
      run = (await gateway.request<NodeDebugRunReferenceDTO | null>(
        `/api/v1/debug/node/runs/current?${query}`, {}, owner.workspaceKey)) ?? undefined;
    }
    if (action !== 'attach') run = await startSavedConfiguration(owner, configuration, action === 'restart' ? run?.run_id : undefined);
    if (!run || run.configuration_id !== configuration.configuration_id) throw new Error(t('workbench.debug.noAttachableRun'));
    await selectAndAttach(debug, notification, owner, run, configuration.name);
  });
}

CommandsRegistry.registerCommand(CONFIGURATION_ACTION, async (accessor, action: ConfigurationAction,
  owner: DebugTarget, configuration?: NodeDebugConfigurationDTO, run?: NodeDebugRunReferenceDTO): Promise<boolean> => {
  const services = debugServices(accessor);
  const quick = accessor.get(IQuickInputService);
  const dialog = services.dialogs;
  const resource = configuration && `${workspaceConfigurations}/${encodeURIComponent(configuration.configuration_id)}`;
  const revision = configuration && `expected_revision=${configuration.revision}`;
  if (action === 'create' || action === 'edit') {
    const draft = await editDebugConfiguration(quick, dialog, owner, configuration);
    if (!draft) return false;
    await gateway.request(action === 'edit' ? `${resource}?${revision}` : workspaceConfigurations,
      { method: action === 'edit' ? 'PUT' : 'POST', body: JSON.stringify(draft) }, owner.workspaceKey);
    return true;
  }
  if (!configuration) return false;
  if (action === 'copy') {
    const name = await quick.input({ title: t('workbench.debug.copyConfiguration'), value: configuration.name });
    if (!name?.trim()) return false;
    await gateway.request(`${resource}/copy?name=${encodeURIComponent(name.trim())}`, { method: 'POST' }, owner.workspaceKey);
  } else if (action === 'delete') {
    const { confirmed } = await dialog.confirm({
      type: 'warning', message: t('workbench.debug.deleteConfigurationConfirm', configuration.name, owner.title),
      primaryButton: t('workbench.debug.deleteConfiguration'),
    });
    if (!confirmed) return false;
    await gateway.request(`${resource}?${revision}`, { method: 'DELETE' }, owner.workspaceKey);
  } else {
    const selection: DebugSelection = { ...owner, source: 'workspace', configurationId: configuration.configuration_id };
    if (action === 'breakpoints') {
      await reportProgress(services.progress, t('workbench.debug.selectingBreakpoints', configuration.name),
        () => selectBreakpointConfiguration(services.debug, services.notification, selection, configuration.configuration_id, configuration.name));
      return false;
    }
    await runConfiguration(services, selection, configuration, action, run);
  }
  return true;
});

registerAction2(class ManageThreadDebug extends Action2 {
  constructor() {
    super({ id: 'boxteam.debug.threadConfiguration', title: { value: t('workbench.debug.threadConfigurations'),
      original: actionTitles['workbench.debug.threadConfigurations'] }, f1: true });
  }

  async run(accessor: ServicesAccessor, explicit?: Readonly<ThreadOwner>): Promise<void> {
    const quick = accessor.get(IQuickInputService);
    const services = debugServices(accessor);
    const thread = explicit ?? await chooseThread(services.editors, quick);
    if (thread) await manageThreadConfiguration(quick, services, { owner: thread, ...services.transfer });
  }
});

interface ThreadConfigurationActions {
  owner: Readonly<ThreadOwner>;
  dialogs: IFileDialogService;
  files: IFileService;
}

async function manageThreadConfiguration(quick: IQuickInputService, services: ReturnType<typeof debugServices>,
  threadActions: ThreadConfigurationActions): Promise<void> {
  const { debug, notification, progress } = services;
  const { owner } = threadActions;
  const url = '/api/v1/debug/node/configurations';
  const scope = { session_id: owner.sessionId, thread_id: owner.threadId };
  const query = new URLSearchParams(scope);
  const [configurations, runs] = await Promise.all([
    gateway.request<NodeDebugConfigurationDTO[]>(`${url}?${query}`, {}, owner.workspaceKey),
    gateway.request<NodeDebugRunReferenceDTO | null>(`/api/v1/debug/node/runs/current?${query}`, {}, owner.workspaceKey)
      .then(run => run ? [run] : []),
  ]);
  const visibleRuns = new Map(runs.filter(run => run.status === 'paused' || run.status === 'running')
    .map(run => [run.configuration_id, run]));
  const scopeLabel = t('workbench.debug.threadConfigurations');
  const selected = await quick.pick([
    ...configurations.map(configuration => {
      const run = visibleRuns.get(configuration.configuration_id);
      return { label: configuration.name, description: run ? t(run.status === 'paused'
        ? 'workbench.debug.runPaused' : 'workbench.debug.runRunning') : undefined,
        detail: configuration.script_path ?? undefined, op: 'select' as const, configuration };
    }),
    { label: t('workbench.debug.createConfiguration'), op: 'create' as const, configuration: undefined },
    { label: t('debug.config.importJson'), op: 'import' as const, configuration: undefined },
  ], { title: `${scopeLabel} · ${owner.title}` });
  if (!selected) return;
  if (selected.op === 'import') {
    const picked = await threadActions.dialogs.showOpenDialog({
      title: t('debug.config.importOperation'), canSelectFiles: true, canSelectMany: false,
      availableFileSystems: ['file'], filters: [{ name: 'JSON', extensions: ['json'] }],
    });
    if (!picked?.length) return;
    const configuration: unknown = JSON.parse((await threadActions.files.readFile(picked[0])).value.toString());
    await gateway.request(`${url}/import`, { method: 'POST', body: JSON.stringify({
      ...scope, activate: false, configuration,
    }) }, owner.workspaceKey);
    notification.info(t('workbench.debug.configurationSaved', scopeLabel));
    return;
  }
  const current = selected.configuration;
  if (!current) {
    const draft = await editDebugConfiguration(quick, services.dialogs, owner);
    if (draft) {
      await gateway.request(url, { method: 'POST', body: JSON.stringify({ ...draft, ...scope }) }, owner.workspaceKey);
      notification.info(t('workbench.debug.configurationSaved', draft.name));
    }
    return;
  }
  const resource = `${url}/${encodeURIComponent(current.configuration_id)}`;
  const visibleRun = visibleRuns.get(current.configuration_id);
  const action = await quick.pick([
    ...(visibleRun ? [
      { label: t('workbench.debug.attachExisting'), id: 'attach' },
      { label: t('workbench.debug.restartRun'), id: 'restart' },
    ] : [
      { label: t('workbench.debug.launchOrAttach'), id: 'start' },
      { label: t('workbench.debug.attachExisting'), id: 'attach' },
    ]),
    { label: t('workbench.debug.chooseBreakpoints'), id: 'breakpoints' },
    { label: t('workbench.debug.editConfiguration'), id: 'edit' },
    { label: t('workbench.debug.copyConfiguration'), id: 'copy' },
    { label: t('workbench.debug.useForThread'), id: 'activate' },
    { label: t('debug.config.copyTo'), id: 'copyThread' },
    { label: t('debug.config.exportJson'), id: 'export' },
    { label: t('workbench.debug.deleteConfiguration'), id: 'delete' },
  ], { title: current.name });
  if (!action) return;
  const selection: DebugSelection = { ...owner, source: 'thread' };
  if (action.id === 'breakpoints') {
    await reportProgress(progress, t('workbench.debug.selectingBreakpoints', current.name),
      () => selectBreakpointConfiguration(debug, notification, selection, current.configuration_id, current.name));
  } else if (action.id === 'start' || action.id === 'attach' || action.id === 'restart') {
    await runConfiguration(services, selection, current, action.id, visibleRun);
  } else if (action.id === 'edit') {
    const draft = await editDebugConfiguration(quick, services.dialogs, owner, current);
    query.set('expected_revision', String(current.revision));
    if (draft) {
      await gateway.request(`${resource}?${query}`, { method: 'PUT', body: JSON.stringify({ ...draft, ...scope }) }, owner.workspaceKey);
      notification.info(t('workbench.debug.configurationSaved', draft.name));
    }
  } else if (action.id === 'activate') {
    await gateway.request(`${resource}/activate`, { method: 'POST', body: JSON.stringify(scope) }, owner.workspaceKey);
    notification.info(t('workbench.debug.threadDefaultSaved', current.name));
  } else if (action.id === 'export') {
    const data = await gateway.request<NodeDebugConfigurationDTO>(`${resource}?${query}`, {}, owner.workspaceKey);
    triggerDownload(new TextEncoder().encode(JSON.stringify(data, null, 2) + '\n'), `${data.configuration_id}.json`);
  } else if (action.id === 'copy' || action.id === 'copyThread') {
    let targetSessionId = owner.sessionId, targetThreadId = owner.threadId;
    if (action.id === 'copyThread') {
      const providerOptions: SearchInvocationOptions = { searchOwners: [owner], resourceSelection: 'session' };
      const selectedSession = await quick.quickAccess.pick('session ', {
        preserveValue: true, enabledProviderPrefixes: ['session '], providerOptions,
        placeholder: t('debug.config.copyTo'),
      });
      if (!selectedSession?.length) return;
      const target = (selectedSession[0] as ResourcePick).sessionTarget;
      if (!target || gatewayWorkspaceKey(target.owner) !== owner.workspaceKey) throw new Error(t('workbench.debug.breakpointOwnerMismatch'));
      targetSessionId = target.sessionId;
      targetThreadId = (await gateway.mainThread(owner.workspaceKey, target.sessionId)).thread_id;
    }
    const name = await quick.input({ title: t('workbench.debug.copyConfiguration'), value: current.name });
    if (!name?.trim()) return;
    await gateway.request(`${resource}/copy`, { method: 'POST', body: JSON.stringify({
      name: name.trim(), source_session_id: owner.sessionId, source_thread_id: owner.threadId,
      target_session_id: targetSessionId, target_thread_id: targetThreadId, activate: false,
    }) }, owner.workspaceKey);
    notification.info(t('workbench.debug.configurationSaved', name.trim()));
  } else if (action.id === 'delete' && await quick.pick([{ label: t('workbench.debug.deleteConfiguration') }], { title: current.name })) {
    query.set('expected_revision', String(current.revision));
    await gateway.request(`${resource}?${query}`, { method: 'DELETE' }, owner.workspaceKey);
  }
}

async function editDebugConfiguration(quick: IQuickInputService, dialog: IDialogService, owner: DebugTarget, current?: NodeDebugConfigurationDTO): Promise<Omit<NodeDebugConfigurationDraftRequest, 'breakpoints'> | undefined> {
  const { launch_profiles } = await gateway.request<NodeDebugCapabilitiesDTO>('/api/v1/debug/node/capabilities', {}, owner.workspaceKey);
  const supported = launch_profiles.filter(profile => profile.supported);
  let profile = supported.find(item => item.name === current?.launch_profile_name) ?? supported[0];
  if (supported.length > 1 || (current?.launch_profile_name && current.launch_profile_name !== profile?.name)) {
    const options = supported.map(item => ({ label: item.name, description: item.runtime, item }));
    const picked = await quick.pick(options,
      { title: t('debug.config.profile'), activeItem: options.find(option => option.item === profile) });
    if (!picked) return;
    profile = picked.item;
  }
  const labels = [t('workbench.debug.configurationName'), t('workbench.debug.targetScript'),
    t('workbench.debug.workingDirectory'), t('workbench.debug.arguments')];
  let values = [current?.name ?? '', current?.script_path ?? profile?.program ?? '',
    (current?.working_directory ?? profile?.working_directory) || '.', JSON.stringify(current?.args ?? profile?.args ?? [])];
  let error = '';
  for (;;) {
    const result = await dialog.input({
      message: t(current ? 'workbench.debug.editConfiguration' : 'workbench.debug.createConfiguration'),
      detail: [owner.title, labels.join(' · '), error].filter(Boolean).join('\n'),
      inputs: labels.map((placeholder, index) => ({ placeholder, value: values[index] })),
      primaryButton: t('debug.breakpoint.save'),
    });
    if (!result.confirmed || !result.values) return;
    values = result.values;
    const [name, script, directory, args] = values.map(value => value.trim());
    if (!name || !script) { error = t('workbench.debug.configurationRequired'); continue; }
    let parsed: unknown;
    try { parsed = JSON.parse(args); } catch { /* 无效 JSON 与错误类型使用同一提示。 */ }
    if (!Array.isArray(parsed) || !parsed.every(item => typeof item === 'string')) {
      error = t('workbench.debug.argumentsInvalid');
      continue;
    }
    return { name, script_path: script, working_directory: directory || '.', args: parsed,
      launch_profile_name: profile?.name ?? current?.launch_profile_name };
  }
}
