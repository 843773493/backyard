import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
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
import { fromScope, scriptDebugger, selectBreakpointConfiguration } from './breakpoints.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { DebugModel } from '../../upstream/src/vs/workbench/contrib/debug/common/debugModel.js';
import { IDebugService, VIEWLET_ID, type IDebugAdapterFactory } from '../../upstream/src/vs/workbench/contrib/debug/common/debug.js';
import type { NodeDebugCapabilitiesDTO, NodeDebugConfigurationDTO, NodeDebugDebuggerContributionsDTO, NodeDebugStartRequest, NodeDebugStateDTO, NodeDebugRunReferenceDTO, NodeDebugConfigurationDraftRequest, WorkspaceFileRootsDTO } from '@backyard/protocol/json/workspace/v2/public';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { gateway, type ThreadOwner } from '../workspace/agentApi.js';
import { ThreadPane } from '../sessions/threadPane.js';
import { PluginDebugAdapter, launchContext, type DebugSelection, type DebugTarget, type PluginDebugConfiguration } from './adapter.js';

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

const manageDebugId = 'backyard.debug.manage';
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
    const owner = await pickDebugWorkspace(quick);
    if (!owner) return;
    const { configurations, runs } = await listWorkspaceConfigurations(owner);
    const chosen = await quick.pick(configurations.map(configuration => ({ configuration, label: configuration.name,
      detail: configuration.script_path ?? undefined, run: runs.get(configuration.configuration_id),
    })), { title: owner.title, matchOnDetail: true, sortByLabel: false });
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
  { id: 'import', key: 'debug.config.importJson', icon: Codicon.cloudDownload },
  { id: 'refresh', key: 'workbench.debug.refreshConfigurations', icon: Codicon.refresh },
] as const) {
  registerAction2(class extends Action2 {
    constructor() {
      super({ id: CONFIGURATION_VIEW_ID + '.' + action.id, title: t(action.key), icon: action.icon,
        menu: { id: MenuId.ViewTitle, when: ContextKeyExpr.equals('view', CONFIGURATION_VIEW_ID), group: 'navigation', order: action.id === 'create' ? 0 : action.id === 'import' ? 1 : 2 } });
    }
    async run(accessor: ServicesAccessor): Promise<void> {
      await accessor.get(IViewsService).getActiveViewWithId<DebugConfigurationPane>(CONFIGURATION_VIEW_ID)?.[action.id]();
    }
  });
}

function debugServices(accessor: ServicesAccessor) {
  return { debug: accessor.get(IDebugService), notification: accessor.get(INotificationService),
    progress: accessor.get(IProgressService), dialogs: accessor.get(IDialogService),
    transfer: { dialogs: accessor.get(IFileDialogService), files: accessor.get(IFileService) } };
}

function reportProgress<T>(progress: IProgressService, title: string, task: () => Promise<T>): Promise<T> {
  return progress.withProgress({ location: ProgressLocation.Notification, title }, task);
}

registerAction2(class StartPluginDebug extends Action2 {
  constructor() { super({ id: 'backyard.debug.start', title: { value: t('workbench.debug.startScript'), original: actionTitles['workbench.debug.startScript'] }, f1: true }); }

  run(accessor: ServicesAccessor): Promise<void> { return openPluginDebug(accessor, 'launch'); }
});

registerAction2(class AttachPluginDebug extends Action2 {
  constructor() {
    super({ id: 'backyard.debug.attach', title: { value: t('workbench.debug.attachRun'), original: actionTitles['workbench.debug.attachRun'] },
      f1: true });
  }

  async run(accessor: ServicesAccessor, explicit?: Readonly<ThreadOwner>, runId?: string, configurationId?: string): Promise<void> {
    if (explicit) return openPluginDebug(accessor, 'attach', explicit, runId, configurationId);
    const quick = accessor.get(IQuickInputService);
    const debug = accessor.get(IDebugService);
    const notification = accessor.get(INotificationService);
    const editor = accessor.get(IEditorService).activeEditorPane;
    const thread = editor instanceof ThreadPane ? editor.threadTarget?.input.owner : undefined;
    const owner = thread ?? await pickDebugWorkspace(quick);
    if (!owner) return;
    const [{ configurations, runs }, temporary] = await Promise.all([
      listWorkspaceConfigurations(owner),
      thread && gateway.request<NodeDebugRunReferenceDTO | null>(
        `/api/v1/debug/node/runs/current?${fromScope({ ...thread, source: 'thread' })}`, {}, workspaceRequestKey(thread)),
    ]);
    type AttachOption = { label: string; description?: string; run: NodeDebugRunReferenceDTO; selection: DebugSelection };
    const options: AttachOption[] = configurations.flatMap(configuration => {
      const run = runs.get(configuration.configuration_id);
      const selection = { ...owner, source: 'workspace' as const, configurationId: configuration.configuration_id };
      return run ? [{ label: configuration.name, description: configuration.script_path ?? undefined, run, selection }] : [];
    });
    if (thread && temporary && (temporary.status === 'running' || temporary.status === 'paused')) {
      options.unshift({ label: temporary.script_path, description: thread.title, run: temporary,
        selection: { ...thread, source: 'thread' } });
    }
    if (!options.length) throw new Error(t('workbench.debug.noAttachableRun'));
    const chosen = await quick.pick(options, { title: t('workbench.debug.attachRun'), matchOnDescription: true, sortByLabel: false });
    if (chosen) await selectAndAttach(debug, notification, chosen.selection, chosen.run, chosen.label);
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
  explicit?: Readonly<ThreadOwner>, expectedRunId?: string, configurationId?: string): Promise<void> {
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
      if (request === 'attach') {
        const selection: DebugSelection = configurationId
          ? { ...owner, source: 'workspace', configurationId } : { ...owner, source: 'thread' };
        const run = await gateway.request<NodeDebugRunReferenceDTO | null>(
          `/api/v1/debug/node/runs/current?${fromScope(selection)}`, {}, workspaceRequestKey(owner));
        if (!run || (expectedRunId && run.run_id !== expectedRunId) || !['paused', 'running'].includes(run.status)) throw new Error(t('workbench.debug.noAttachableRun'));
        const name = configurationId ? (await gateway.request<NodeDebugConfigurationDTO>(
          `${workspaceConfigurations}/${encodeURIComponent(configurationId)}`, {}, workspaceRequestKey(owner))).name : run.script_path;
        if (!expectedRunId && !await quick.pick([{ label: name, description: run.status }], { title: t('workbench.debug.attachRun') })) return;
        assertOwner();
        await selectAndAttach(debug, notification, selection, run, name, { assertOwner });
        return;
      }
      const choice = await pickLaunchProfile(quick, owner, 'launch');
      if (!choice) return;
      const { profile, binding } = choice;
      if (!binding) throw new Error(choice.detail);
      const path = profile.program || await quick.input({
        title: t('workbench.debug.targetScript'), prompt: owner.title + ' · ' + binding.label,
        placeHolder: t('workbench.debug.scriptPathHint'),
        validateInput: async value => scriptDebugger(value.trim()) === binding.type ? undefined : t('workbench.debug.scriptPathRequired', binding.label),
      });
      if (!path) return;
      assertOwner();
      const run = await startThreadRun(owner, { session_id: owner.sessionId, thread_id: owner.threadId,
        path: path.trim(), launch_profile_name: profile.name, args: [], breakpoints: [], debugger_registration_id: binding.registration_id });
      await selectAndAttach(debug, notification, { ...owner, source: 'thread' }, run, run.script_path, { assertOwner });
    } finally { releaseToken(); }
}

async function startThreadRun(owner: Readonly<ThreadOwner>, start: NodeDebugStartRequest): Promise<NodeDebugRunReferenceDTO> {
  const state = await gateway.request<NodeDebugStateDTO>('/api/v1/debug/node/start',
    { method: 'POST', body: JSON.stringify(start) }, workspaceRequestKey(owner));
  return threadRunReference(state, start.debugger_registration_id);
}

function threadRunReference(state: NodeDebugStateDTO, registrationId?: string): NodeDebugRunReferenceDTO {
  if (!state.run_id || !state.script_path || !state.debugger_binding || state.debugger_binding.registration_id !== registrationId) {
    throw new Error(t('workbench.debug.launchReceiptMismatch'));
  }
  return { run_id: state.run_id, status: state.status,
    script_path: state.script_path, session_id: state.session_id,
    thread_id: state.thread_id, debugger_binding: state.debugger_binding, error_message: state.error_message };
}

async function pickLaunchProfile(quick: IQuickInputService, owner: DebugTarget, purpose: 'launch' | 'configure',
  current?: NodeDebugConfigurationDTO) {
  const key = workspaceRequestKey(owner);
  const [published, capabilities] = await Promise.all([
    gateway.request<NodeDebugDebuggerContributionsDTO>(
      `/api/v1/debug/node/debugger-contributions?workspace_id=${encodeURIComponent(owner.workspaceId)}`,
      { method: purpose === 'launch' ? 'POST' : 'GET' }, key),
    gateway.request<NodeDebugCapabilitiesDTO>('/api/v1/debug/node/capabilities', {}, key),
  ]);
  if (published.gateway_id !== owner.gatewayId || published.workspace_id !== owner.workspaceId) throw new Error(t('workbench.debug.declarationOwnerMismatch'));
  const options = capabilities.launch_profiles.map(profile => {
    const type = profile.adapter === 'node_inspector' ? 'node' : profile.adapter;
    const candidates = published.debuggers.filter(item => item.type === type);
    const supported = capabilities.enabled && profile.supported && capabilities.supported_adapters.includes(profile.adapter);
    const binding = candidates.length === 1 ? candidates[0] : undefined;
    // 编辑只需要工作区声明的方案，显式启动才需要本次唤醒后取得的实际注册。
    const available = supported && (purpose === 'configure' || Boolean(binding));
    return { label: profile.name, description: binding?.label ?? profile.runtime, profile, binding, debuggerType: type, available,
      detail: available ? profile.program : t('workbench.debug.noDebugger', owner.title, profile.runtime) };
  });
  if (!options.length) throw new Error(t('workbench.debug.noDebugger', owner.title, capabilities.default_adapter));
  const activeItem = options.find(option => option.label === current?.launch_profile_name)
    ?? options.find(option => option.available && (current?.script_path
      ? option.debuggerType === scriptDebugger(current.script_path) : option.profile.adapter === capabilities.default_adapter));
  const picked = await quick.pick(options, { title: owner.title + ' · ' + t('debug.config.profile'), activeItem });
  if (!picked) return;
  if (!picked.available) throw new Error(picked.detail);
  return picked;
}

async function selectAndAttach(debug: IDebugService, notification: INotificationService, owner: DebugSelection,
  run: NodeDebugRunReferenceDTO, name: string,
  options: { assertOwner?: () => void; keepBreakpointSelection?: boolean } = {}): Promise<void> {
  const binding = run.debugger_binding;
  const matchesScope = owner.source === 'thread' ? run.session_id === owner.sessionId && run.thread_id === owner.threadId
    : !run.session_id && !run.thread_id && run.configuration_id === owner.configurationId;
  if (!matchesScope || !binding || binding.type !== scriptDebugger(run.script_path) || binding.gateway_id !== owner.gatewayId || binding.workspace_id !== owner.workspaceId) {
    throw new Error(t('workbench.debug.launchReceiptMismatch'));
  }
  if (!['paused', 'running'].includes(run.status)) throw new Error(run.error_message ?? t('workbench.debug.noAttachableRun'));
  const roots = await gateway.request<WorkspaceFileRootsDTO>('/api/v1/workspace/files/roots', {}, workspaceRequestKey(owner));
  options.assertOwner?.();
  if (owner.source === 'workspace' && !options.keepBreakpointSelection
    && !await selectBreakpointConfiguration(debug, notification, owner, owner.configurationId, name, roots)) return;
  options.assertOwner?.();
  const existing = debug.getModel().getSessions().find(session => {
    const context = (session.configuration as Partial<PluginDebugConfiguration>).pluginDebug;
    return context?.owner.workspaceKey === owner.workspaceKey && context.runId === run.run_id;
  });
  if (existing) { await debug.focusStackFrame(undefined, undefined, existing, { explicit: true }); return; }
  const config: PluginDebugConfiguration = { type: `backyard-plugin:${binding.package_id}/${binding.plugin_id}/${binding.type}`, request: 'attach',
    name: `${name} · ${owner.title}`, pluginDebuggerRegistration: binding.registration_id,
    pluginDebug: { launchId: crypto.randomUUID(), owner, debugger: binding, rootUris: [roots.workspace_uri, roots.filesystem_uri], runId: run.run_id } };
  const resources = new DisposableStore();
  resources.add(debug.getAdapterManager().registerPluginDebugger(binding.registration_id, {
    type: config.type, ...(binding.type === 'debugpy' ? { label: 'Python', languages: ['python'] }
      : { label: 'Node.js', languages: ['javascript', 'javascriptreact'] }),
  }, factoryFor(debug)));
  resources.add(debug.onDidEndSession(event => {
    const ended = (event.session.configuration as Partial<PluginDebugConfiguration>).pluginDebug;
    if (ended?.launchId === config.pluginDebug.launchId && !event.restart) resources.dispose();
  }));
  try { if (!await debug.startDebugging(undefined, config)) resources.dispose(); }
  catch (error) { resources.dispose(); throw error; }
}

async function startSavedConfiguration(owner: DebugTarget, configuration: NodeDebugConfigurationDTO, replaceRunId?: string) {
  const query = new URLSearchParams({ expected_revision: String(configuration.revision) });
  if (replaceRunId) query.set('replace_run_id', replaceRunId);
  return gateway.request<NodeDebugRunReferenceDTO>(
    `${workspaceConfigurations}/${encodeURIComponent(configuration.configuration_id)}/start?${query}`,
    { method: 'POST' }, workspaceRequestKey(owner));
}

CommandsRegistry.registerCommand('backyard.debug.restartFocusedRun', async (accessor, config: PluginDebugConfiguration) => {
  const { debug, notification, progress } = debugServices(accessor);
  const { owner, debugger: binding, runId } = launchContext(config);
  await reportProgress(progress, t('workbench.debug.startingRun', config.name), async () => {
    if (owner.source === 'thread') {
      const query = new URLSearchParams({ run_id: runId, ...Object.fromEntries(fromScope(owner)) });
      const state = await gateway.request<NodeDebugStateDTO>(`/api/v1/debug/node/runs/restart?${query}`,
        { method: 'POST' }, workspaceRequestKey(owner));
      const next = threadRunReference(state, binding.registration_id);
      await selectAndAttach(debug, notification, owner, next, next.script_path);
      return;
    }
    const configuration = await gateway.request<NodeDebugConfigurationDTO>(
      `${workspaceConfigurations}/${encodeURIComponent(owner.configurationId)}`, {}, workspaceRequestKey(owner));
    const next = await startSavedConfiguration(owner, configuration, runId);
    await selectAndAttach(debug, notification, owner, next, configuration.name, { keepBreakpointSelection: true });
  });
});

registerAction2(class ManageWorkspaceDebug extends Action2 {
  constructor() {
    super({ id: 'backyard.debug.workspace', title: { value: t('workbench.debug.workspace'), original: actionTitles['workbench.debug.workspace'] },
      f1: true });
  }

  async run(accessor: ServicesAccessor, owner?: DebugTarget, configurationId?: string): Promise<void> {
    const pane = await accessor.get(IViewsService).openView<DebugConfigurationPane>(CONFIGURATION_VIEW_ID, true);
    if (owner) await pane?.showWorkspace(owner, configurationId);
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
      run = (await gateway.request<NodeDebugRunReferenceDTO | null>(
        `/api/v1/debug/node/runs/current?${query}`, {}, workspaceRequestKey(owner))) ?? undefined;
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
      { method: action === 'edit' ? 'PUT' : 'POST', body: JSON.stringify(draft) }, workspaceRequestKey(owner));
    return true;
  }
  if (action === 'import') {
    const picked = await services.transfer.dialogs.showOpenDialog({
      title: t('debug.config.importOperation'), canSelectFiles: true, canSelectMany: false,
      availableFileSystems: ['file'], filters: [{ name: 'JSON', extensions: ['json'] }],
    });
    if (!picked?.length) return false;
    const body = JSON.parse((await services.transfer.files.readFile(picked[0])).value.toString());
    await gateway.request(`${workspaceConfigurations}/import`, { method: 'POST', body: JSON.stringify(body) }, workspaceRequestKey(owner));
    return true;
  }
  if (!configuration) return false;
  if (action === 'export') {
    const data = await gateway.request<NodeDebugConfigurationDTO>(resource!, {}, workspaceRequestKey(owner));
    triggerDownload(new TextEncoder().encode(JSON.stringify(data, null, 2) + '\n'), `${data.configuration_id}.json`);
    return false;
  }
  if (action === 'copy') {
    const name = await quick.input({ title: t('workbench.debug.copyConfiguration'), value: configuration.name });
    if (!name?.trim()) return false;
    await gateway.request(`${resource}/copy?name=${encodeURIComponent(name.trim())}`, { method: 'POST' }, workspaceRequestKey(owner));
  } else if (action === 'delete') {
    const { confirmed } = await dialog.confirm({
      type: 'warning', message: t('workbench.debug.deleteConfigurationConfirm', configuration.name, owner.title),
      primaryButton: t('workbench.debug.deleteConfiguration'),
    });
    if (!confirmed) return false;
    await gateway.request(`${resource}?${revision}`, { method: 'DELETE' }, workspaceRequestKey(owner));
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

async function editDebugConfiguration(quick: IQuickInputService, dialog: IDialogService, owner: DebugTarget, current?: NodeDebugConfigurationDTO): Promise<Omit<NodeDebugConfigurationDraftRequest, 'breakpoints'> | undefined> {
  const choice = await pickLaunchProfile(quick, owner, 'configure', current);
  if (!choice) return;
  const { profile, description, debuggerType } = choice;
  const labels = [t('workbench.debug.configurationName'), t('workbench.debug.targetScript'),
    t('workbench.debug.workingDirectory'), t('workbench.debug.arguments')];
  let values = [current?.name ?? '', current?.script_path ?? profile.program ?? '',
    (current?.working_directory ?? profile.working_directory) || '.', JSON.stringify(current?.args ?? profile.args ?? [])];
  let error = '';
  for (;;) {
    const result = await dialog.input({
      message: t(current ? 'workbench.debug.editConfiguration' : 'workbench.debug.createConfiguration'),
      detail: [owner.title, description + ' · ' + profile.name, labels.join(' · '), error].filter(Boolean).join('\n'),
      inputs: labels.map((placeholder, index) => ({ placeholder, value: values[index] })),
      primaryButton: t('debug.breakpoint.save'),
    });
    if (!result.confirmed || !result.values) return;
    values = result.values;
    const [name, script, directory, args] = values.map(value => value.trim());
    if (!name || !script) { error = t('workbench.debug.configurationRequired'); continue; }
    if (scriptDebugger(script) !== debuggerType) { error = t('workbench.debug.scriptPathRequired', description); continue; }
    let parsed: unknown;
    try { parsed = JSON.parse(args); } catch { /* 无效 JSON 与错误类型使用同一提示。 */ }
    if (!Array.isArray(parsed) || !parsed.every(item => typeof item === 'string')) {
      error = t('workbench.debug.argumentsInvalid');
      continue;
    }
    return { name, script_path: script, working_directory: directory || '.', args: parsed,
      launch_profile_name: profile.name };
  }
}
