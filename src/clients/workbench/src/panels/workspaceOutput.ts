import { Disposable, DisposableStore, MutableDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { joinPath } from '../../upstream/src/vs/base/common/resources.js';
import type { URI } from '../../upstream/src/vs/base/common/uri.js';
import { VSBuffer } from '../../upstream/src/vs/base/common/buffer.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { MenuId, MenuRegistry } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr, IContextKeyService, type IContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { CancellationTokenSource } from '../../upstream/src/vs/base/common/cancellation.js';
import { MouseTargetType } from '../../upstream/src/vs/editor/browser/editorBrowser.js';
import { ScrollType } from '../../upstream/src/vs/editor/common/editorCommon.js';
import { EndOfLinePreference } from '../../upstream/src/vs/editor/common/model.js';
import { ITextModelService } from '../../upstream/src/vs/editor/common/services/resolverService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { Extensions, IOutputChannelRegistry, IOutputService, OUTPUT_VIEW_ID, OutputChannelUpdateMode } from '../../upstream/src/vs/workbench/services/output/common/output.js';
import { IWorkbenchEnvironmentService } from '../../upstream/src/vs/workbench/services/environment/common/environmentService.js';
import { getWorkbenchContribution, registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import type { OutputViewPane } from '../../upstream/src/vs/workbench/contrib/output/browser/outputView.js';
import { isOutputLogEntryStart } from '../../upstream/src/vs/workbench/contrib/output/common/outputChannelModel.js';
import { listGatewayDiagnosticLogs, watchGatewayDiagnosticLog, locateGatewayDiagnosticLog, queryGatewayDiagnosticLogs, readGatewayDiagnosticLogHistory, type GatewayLogTarget } from '../../../web/src/gatewayApi.js';
import { watchPluginRuntimeStatus } from '../../../web/src/api/pluginRuntimeStatus.js';
import { DEFAULT_API_REQUEST_TIMEOUT_MS, HttpRequestError, onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import type { GatewayDiagnosticLog } from '../../../web/src/types/backend.js';
import type { GatewayDiagnosticLogLocateRequest, GatewayDiagnosticLogQueryScopeDTO, GatewayDiagnosticLogRangeDTO } from '../../../web/src/types/protocol_generated/backyard/gateway/v2/public.js';
import { t } from '../../../shared/core/i18n/index.js';
import { managementGateway, managementWorkspace, selectManagementTarget, createManagementTargetLifecycle, onDidChangePanelManagementTarget } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { WorkspaceLogHistory, type LogReadDirection } from './workspaceLogHistory.js';

interface LogSource {
  id: string;
  resource: URI;
  label: string;
  target: GatewayLogTarget;
  descriptor: GatewayDiagnosticLog;
  queryScope?: GatewayDiagnosticLogQueryScopeDTO;
  text?: string;
  status?: string;
  history: WorkspaceLogHistory;
  registration: Promise<void>;
  render?: Promise<void>;
  paging?: AbortController;
  failedPage?: LogReadDirection;
  plugin?: boolean;
  workspaceScoped?: boolean;
}

/** Gateway 返回码点；仅在已核验的原行内转换为 Monaco 的 UTF-16 列。 */
export function diagnosticLogSelection(text: string, start: number, end: number) {
  const points = Array.from(text);
  if (start < 0 || end <= start || end > points.length) throw new Error(t('plugins.logOwnerMismatch'));
  const position = (offset: number) => {
    const lines = points.slice(0, offset).join('').split(/\r\n|\r|\n/);
    return [lines.length, lines.at(-1)!.length + 1];
  };
  const [startLineNumber, startColumn] = position(start);
  const [endLineNumber, endColumn] = position(end);
  return { startLineNumber, startColumn, endLineNumber, endColumn };
}

/** 只消费原诊断能力；原生 OutputService 管理通道、模型和展示态。 */
class WorkspaceOutput extends Disposable {
  static readonly ID = 'backyard.workspaceOutput';
  private readonly registry = Registry.as<IOutputChannelRegistry>(Extensions.OutputChannels);
  private readonly sources = new Map<string, LogSource>();
  private readonly statusAction = this._register(new MutableDisposable());
  private readonly scrollListeners = this._register(new MutableDisposable<DisposableStore>());
  private statusLabel?: string;
  private scope?: { key: string; abort: AbortController };
  private reading?: AbortController;
  private observed?: LogSource;
  private ready?: Promise<void>;
  private navigation?: { abort: AbortController; channelId?: string; target: GatewayLogTarget; opening: boolean };
  private loading?: Promise<void>;
  private useInitialDiagnosticChannel = true;
  private readonly workspaceScopedContext: IContextKey<boolean>;
  private readonly earlierContext: IContextKey<boolean>;
  private readonly laterContext: IContextKey<boolean>;

  constructor(
    @IOutputService private readonly output: IOutputService,
    @IViewsService private readonly views: IViewsService,
    @INotificationService private readonly notifications: INotificationService,
    @IFileService private readonly files: IFileService,
    @IWorkbenchEnvironmentService private readonly environment: IWorkbenchEnvironmentService,
    @IContextKeyService contexts: IContextKeyService,
    @IQuickInputService private readonly quickInput: IQuickInputService,
    @ITextModelService private readonly models: ITextModelService,
    @ICommandService commands: ICommandService,
  ) {
    super();
    this.workspaceScopedContext = contexts.createKey('backyardOutputWorkspaceScoped', false);
    this.earlierContext = contexts.createKey('backyardOutputCanPageEarlier', false);
    this.laterContext = contexts.createKey('backyardOutputCanPageLater', false);
    this._register({ dispose: workspaceContext.subscribe(() => this.updateScope()) });
    this._register(onDidChangePanelManagementTarget(() => this.updateScope(true)));
    this._register({ dispose: onGatewayTokenInvalidated(0, () => this.clearScope()) });
    this._register(views.onDidChangeViewVisibility(event => { if (event.id === OUTPUT_VIEW_ID) this.updateScope(); }));
    this._register(output.onActiveOutputChannel(id => {
      if (!id.startsWith('backyard.log.')) this.useInitialDiagnosticChannel = false;
      if (this.navigation?.channelId && this.navigation.channelId !== id) this.navigation.abort.abort();
      if (this.observed?.id !== id) this.stopReading();
      if (!this.navigation) void this.readSelected();
      else this.updateActiveSource();
    }));
    this._register(CommandsRegistry.registerCommand('backyard.output.refresh', () => {
      const source = this.sources.get(this.output.getActiveChannel()?.id ?? '');
      if (source) return this.openLog(source.target, true);
      this.updateScope(true);
    }));
    for (const [direction, key, title, icon] of [
      ['before', 'backyardOutputCanPageEarlier', 'bottom.gatewayLog.loadEarlier', 'chevron-up'],
      ['after', 'backyardOutputCanPageLater', 'bottom.gatewayLog.loadLater', 'chevron-down'],
    ] as const) {
      const id = `backyard.output.history.${direction}`;
      this._register(CommandsRegistry.registerCommand(id, () => this.page(direction)));
      this._register(MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
        command: { id, title: t(title), icon: ThemeIcon.fromId(icon) },
        when: ContextKeyExpr.and(ContextKeyExpr.equals('view', OUTPUT_VIEW_ID), ContextKeyExpr.has(key)),
        group: direction === 'before' ? 'navigation' : '3_output', order: 1.2,
      }));
    }
    this._register(CommandsRegistry.registerCommand('backyard.output.problem', () => this.retry()));
    this._register(commands.onDidExecuteCommand(event => {
      const source = this.observed;
      if (!source) return;
      if (event.commandId === 'workbench.output.action.clearOutput') {
        this.cancelPage(source);
        this.navigation?.abort.abort();
        source.history.clear();
        this.lockView(false);
        void this.render(source).catch(error => this.report(source, error));
        this.updateActions(source);
      } else if (event.commandId === 'workbench.output.action.toggleAutoScroll') {
        if (this.view()?.scrollLock) source.history.lock();
        else this.follow(source);
        this.updateActions(source);
      }
    }));
    this._register(MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
      command: { id: 'backyard.output.refresh', title: t('bottom.gatewayLog.refreshOutput'), icon: ThemeIcon.fromId('refresh') },
      when: ContextKeyExpr.equals('view', OUTPUT_VIEW_ID), group: '3_output', order: 99,
    }));
    this._register({ dispose: () => this.clearScope() });
    this.updateScope();
  }

  private idFor(gatewayId: string, logId: string): string {
    return `backyard.log.${encodeURIComponent(gatewayId)}.${encodeURIComponent(logId)}`;
  }

  private showStatus(source?: LogSource): void {
    if (source && source.id !== this.output.getActiveChannel()?.id) return;
    const title = source?.status && this.views.isViewVisible(OUTPUT_VIEW_ID) ? `${source.label} · ${source.status}` : undefined;
    if (title === this.statusLabel) return;
    this.statusLabel = title;
    this.statusAction.value = title ? MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
      command: { id: 'backyard.output.problem', title, icon: ThemeIcon.fromId('warning') },
      when: ContextKeyExpr.equals('view', OUTPUT_VIEW_ID), group: 'navigation', order: 1.1,
    }) : undefined;
  }

  private setSourceStatus(source: LogSource, status?: string): void {
    source.status = status;
    this.showStatus(source);
  }

  private clearScope(): void {
    this.scope?.abort.abort(); this.scope = undefined;
    this.stopReading(false);
    this.navigation?.abort.abort();
    this.showStatus();
    for (const source of this.sources.values()) this.removeSource(source);
    this.workspaceScopedContext.reset();
  }

  private removeSource(source: LogSource): void {
    this.sources.delete(source.id);
    this.registry.removeChannel(source.id);
    const release = () => {
      if (!this.sources.has(source.id)) return this.files.writeFile(source.resource, VSBuffer.fromString(''));
    };
    // 渲染错误由发起操作处理，释放只处理自己的清理结果。
    void Promise.allSettled([source.registration, source.render]).then(release)
      .catch(error => this.notifications.error(error instanceof Error ? error : String(error)));
  }

  private updateScope(force = false): void {
    const snapshot = workspaceContext.getSnapshot();
    if (!this.views.isViewVisible(OUTPUT_VIEW_ID)) {
      this.scope?.abort.abort(); this.stopReading(false);
      if (this.navigation && !this.navigation.opening) this.navigation.abort.abort();
      this.showStatus(); return;
    }
    const openingLog = this.navigation?.target;
    const gatewayLog = openingLog ? !openingLog.workspace_id
      : this.sources.get(this.output.getActiveChannel()?.id ?? '')?.descriptor.source === 'gateway';
    if (!snapshot.gatewayId || (snapshot.loading && !gatewayLog)) return;
    if (snapshot.error && !gatewayLog) { this.clearScope(); if (!this.navigation) this.notifications.error(snapshot.error); return; }
    try {
      const target = managementGateway('panel');
      const workspace = !snapshot.loading && !snapshot.error && snapshot.workspaces.some(item => item.gateway_id === target.gateway_id)
        ? managementWorkspace('panel', target) : undefined;
      const diagnosticTarget = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id, workspace_id: workspace?.workspace_id };
      const key = JSON.stringify([snapshot.gatewayId, target.gateway_id, target.gateway_connection_id, workspace?.workspace_id]);
      if (!force && this.scope?.key === key && !this.scope.abort.signal.aborted) return;
      const previous = this.output.getActiveChannel()?.id;
      if (this.scope?.key !== key) {
        const navigation = this.navigation;
        if (navigation && !navigation.opening && (navigation.target.gateway_id !== target.gateway_id
          || navigation.target.gateway_connection_id && navigation.target.gateway_connection_id !== target.gateway_connection_id
          || navigation.target.workspace_id && navigation.target.workspace_id !== workspace?.workspace_id)) navigation.abort.abort();
        // 显式打开自身会更改面板目标；原操作继续核验冻结的目标。
        this.navigation = undefined; this.clearScope(); this.navigation = navigation;
      } else { this.scope.abort.abort(); this.stopReading(false); }
      const activeBeforeDiscovery = this.output.getActiveChannel()?.id;
      const scope = { key, abort: new AbortController() }; this.scope = scope;
      const register = async (log: GatewayDiagnosticLog, plugin = false, queryable = true) => {
        if (scope.abort.signal.aborted) return;
        const id = this.idFor(target.gateway_id, log.log_id);
        const existing = this.sources.get(id);
        if (existing) { existing.plugin ||= plugin; return existing.registration; }
        const logTarget = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id,
          workspace_id: log.source === 'workspace' ? log.workspace_id ?? workspace?.workspace_id : undefined, log_id: log.log_id };
        const resource = joinPath(this.environment.windowLogsPath, `${id}.log`);
        const source: LogSource = { id, resource, target: logTarget, descriptor: log, plugin, history: new WorkspaceLogHistory(),
          registration: this.files.writeFile(resource, VSBuffer.fromString('')).then(() => {
            if (this.sources.get(id) === source) {
              this.registry.registerChannel({ id, label: source.label, log: true, source: { resource } });
            }
          }).catch(error => {
            if (this.sources.get(id) === source) this.sources.delete(id);
            throw error;
          }),
          label: log.service === 'workspace_api' ? t('bottom.gatewayLog.workspaceBackend') : log.label,
          workspaceScoped: log.source === 'workspace',
          queryScope: !queryable ? undefined : log.source === 'gateway' ? { source: log.source, workspace_ids: [] }
            : log.source === 'workspace' && logTarget.workspace_id ? { source: log.source, workspace_ids: [logTarget.workspace_id] } : undefined,
        };
        this.sources.set(id, source);
        await source.registration;
      };
      const requestedLog = this.navigation?.target.location?.reference?.log_id ?? this.navigation?.target.log_id;
      const discoveryTarget = requestedLog ? { ...target, workspace_id: this.navigation?.target.workspace_id } : diagnosticTarget;
      this.loading = listGatewayDiagnosticLogs(0, { ...discoveryTarget, log_id: requestedLog }, scope.abort.signal).then(async logs => {
        if (scope.abort.signal.aborted) return;
        for (const log of logs) await register(log);
        const selectedLog = requestedLog ?? logs.find(log => log.source === 'workspace')?.log_id ?? logs[0]?.log_id;
        const initial = previous && this.sources.has(previous) ? previous
          : selectedLog ? this.idFor(target.gateway_id, selectedLog) : undefined;
        if (scope.abort.signal.aborted) return;
        if (this.navigation) {
          if (!this.navigation.target.log_id && !this.navigation.target.location && selectedLog)
            await this.output.showChannel(this.idFor(target.gateway_id, selectedLog), true);
        } else {
          // 日志发现期间显式选中的原生通道优先，例如 Git: 显示 Git 输出。
          const active = this.output.getActiveChannel()?.id;
          if (initial && active !== initial
            && (!active || active === activeBeforeDiscovery && (this.useInitialDiagnosticChannel
              || !previous || previous.startsWith('backyard.log.')))) await this.output.showChannel(initial, true);
          else await this.readSelected();
        }
        this.useInitialDiagnosticChannel = false;
      });
      void this.loading.catch(error => {
        if (scope.abort.signal.aborted) return;
        if (error instanceof HttpRequestError && (error.status === 401 || error.status === 403)) this.clearScope();
        if (!this.navigation) this.notifications.error(error instanceof Error ? error : String(error));
      });
      let runtimeVersion = 0;
      void watchPluginRuntimeStatus({ gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id }, scope.abort.signal, status => {
        if (scope.abort.signal.aborted) return;
        const version = ++runtimeVersion;
        const ids = new Set<string>();
        const registrations: Promise<void>[] = [];
        for (const plugin of status.plugins) {
          if (!plugin.log_id || !plugin.binding || (plugin.binding.workspace_id && plugin.binding.workspace_id !== workspace?.workspace_id)) continue;
          const id = this.idFor(target.gateway_id, plugin.log_id); ids.add(id);
          const existing = this.sources.get(id);
          if (existing) {
            if (existing.descriptor.source !== 'gateway') throw new Error(t('plugins.logOwnerMismatch'));
            existing.plugin = true; continue;
          }
          const logId = plugin.log_id;
          registrations.push(listGatewayDiagnosticLogs(0, { ...target, log_id: logId }, scope.abort.signal).then(async logs => {
            if (scope.abort.signal.aborted || version !== runtimeVersion) return;
            const log = logs.find(item => item.log_id === logId);
            if (!log || log.source !== 'gateway') throw new Error(t('plugins.logOwnerMismatch'));
            await register(log, true);
          }));
        }
        for (const [id, source] of this.sources) if (source.plugin && !ids.has(id)) {
          if (this.navigation?.channelId === id) this.navigation.abort.abort();
          if (this.output.getActiveChannel()?.id === id) { this.stopReading(); this.showStatus(); }
          this.removeSource(source);
        }
        void Promise.all(registrations).catch(error => { if (!scope.abort.signal.aborted) this.notifications.error(error instanceof Error ? error : String(error)); });
      }).catch(error => { if (!scope.abort.signal.aborted) this.notifications.error(error instanceof Error ? error : String(error)); });
    } catch (error) {
      this.loading = Promise.reject(error);
      void this.loading.catch(() => {}); // 命令 await 原失败；背景发现只在此交付一次。
      this.clearScope(); if (!this.navigation) this.notifications.error(error instanceof Error ? error : String(error));
    }
  }

  private async writeText(source: LogSource, text: string): Promise<void> {
    if (source.text === text) return;
    const channel = this.output.getChannel(source.id);
    if (!channel) throw new Error(t('plugins.logMissing'));
    const reference = await this.models.createModelReference(channel.uri);
    try {
      if (this.sources.get(source.id) !== source) return;
      const model = reference.object.textEditorModel;
      const previous = source.text;
      const added = previous && text.startsWith(previous) ? text.slice(previous.length) : '';
      const append = channel.getLogEntries().length > 0 && previous?.endsWith('\n') && isOutputLogEntryStart(added);
      const baseLength = append ? model.getValueLength(EndOfLinePreference.LF) : 0;
      const expected = (append ? added : text).replace(/\r\n|\r/g, '\n');
      await this.files.writeFile(source.resource, VSBuffer.fromString(append ? added : text), { append });
      if (this.sources.get(source.id) !== source) return;
      await new Promise<void>((resolve, reject) => {
        const resources = new DisposableStore();
        const finish = (error?: unknown) => {
          resources.dispose(); clearTimeout(deadline);
          error ? reject(error) : resolve();
        };
        const check = () => {
          if (model.getValueLength(EndOfLinePreference.LF) !== baseLength + expected.length) return;
          if (append || model.getValue(EndOfLinePreference.LF) === expected) finish();
        };
        const deadline = setTimeout(() => finish(new Error(t('bottom.gatewayLog.modelTimeout'))), DEFAULT_API_REQUEST_TIMEOUT_MS);
        resources.add(model.onDidChangeContent(check));
        resources.add(model.onWillDispose(() => finish(new Error(t('plugins.logMissing')))));
        channel.update(append ? OutputChannelUpdateMode.Append : OutputChannelUpdateMode.Replace, 0); check();
      });
      source.text = text;
    } finally { reference.dispose(); }
  }

  private updateActiveSource() {
    const source = this.sources.get(this.output.getActiveChannel()?.id ?? '');
    this.workspaceScopedContext.set(source?.workspaceScoped === true); this.updateActions(source);
    return source;
  }

  private view() { return this.views.getActiveViewWithId<OutputViewPane>(OUTPUT_VIEW_ID); }

  private lockView(locked: boolean): void {
    const view = this.view();
    if (view) view.scrollLock = locked;
  }

  private editor(source: LogSource) {
    const editor = this.view()?.outputCodeEditor;
    const uri = this.output.getChannel(source.id)?.uri.toString();
    return uri && editor?.getModel()?.uri.toString() === uri ? editor : undefined;
  }

  private updateActions(source?: LogSource): void {
    this.earlierContext.set(!!source?.history.boundary('before'));
    this.laterContext.set(!!source?.history.boundary('after'));
    this.showStatus(source);
  }

  private stopReading(release = true): void {
    const source = this.observed;
    this.reading?.abort();
    this.reading = undefined;
    this.observed = undefined;
    this.ready = undefined;
    this.scrollListeners.clear();
    if (source) {
      this.cancelPage(source);
      if (release) {
        source.history = new WorkspaceLogHistory();
        source.status = undefined;
        source.failedPage = undefined;
        void this.render(source).catch(error => this.report(source, error));
      }
    }
  }

  private cancelPage(source: LogSource): void {
    source.paging?.abort();
    source.paging = undefined;
  }

  private render(source: LogSource): Promise<void> {
    if (source.render) return source.render;
    source.render = (async () => {
      while (this.sources.get(source.id) === source) {
        const text = source.history.text;
        if (text === (source.text ?? '')) break;
        await this.writeText(source, text);
      }
    })().finally(() => { source.render = undefined; });
    return source.render;
  }

  private report(source: LogSource, error: unknown): void {
    if (source !== this.observed) return;
    if (error instanceof HttpRequestError && (error.status === 401 || error.status === 403)) {
      this.reading?.abort();
      this.cancelPage(source);
      if (this.navigation?.channelId === source.id) this.navigation.abort.abort(error);
      source.history = new WorkspaceLogHistory();
      source.failedPage = undefined;
      void this.render(source).catch(renderError => this.report(source, renderError));
      this.updateActions(source);
    }
    this.setSourceStatus(source, t(source.history.text ? 'gateway.diagnostics.refreshFailedWithSnapshot'
      : 'gateway.diagnostics.readFailed', errorSummary(error)));
  }

  private follow(source: LogSource): void {
    this.cancelPage(source);
    source.history.follow();
    this.lockView(false);
    this.setSourceStatus(source);
    this.updateActions(source);
    void this.render(source).then(() => {
      if (this.observed !== source || !source.history.following) return;
      const editor = this.editor(source);
      if (editor) editor.setScrollTop(editor.getScrollHeight(), ScrollType.Immediate);
    }).catch(error => this.report(source, error));
  }

  private watchScroll(source: LogSource): void {
    const editor = this.editor(source);
    if (!editor) return;
    const listeners = this.scrollListeners.value = new DisposableStore();
    let frame = 0;
    let dragging = false;
    let previousTop = editor.getScrollTop();
    const gesture = (direction: LogReadDirection) => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (this.observed !== source) return;
        const atTop = editor.getScrollTop() <= 1;
        const atBottom = editor.getScrollTop() + editor.getLayoutInfo().height >= editor.getScrollHeight() - 2;
        const filters = this.output.filters;
        const filtered = !!filters.text || filters.categories.includes(`,${source.id}:`)
          || !filters.trace || !filters.debug || !filters.info || !filters.warning || !filters.error;
        if (!atBottom || direction === 'before' && !!source.history.boundary('before')) {
          source.history.lock();
          this.lockView(true);
        } else if (direction === 'after' && !filtered && (source.history.following || source.history.atLiveEdge())) {
          this.follow(source);
          return;
        }
        if (direction === 'before' ? atTop : atBottom) void this.page(direction);
        this.updateActions(source);
      });
    };
    listeners.add(editor.onMouseWheel(event => {
      if (event.deltaY) gesture(event.deltaY > 0 ? 'before' : 'after');
    }));
    listeners.add(editor.onKeyDown(event => {
      if (event.browserEvent.shiftKey || event.browserEvent.altKey) return;
      const key = event.browserEvent.key;
      if (['ArrowUp', 'PageUp', 'Home'].includes(key)) gesture('before');
      if (['ArrowDown', 'PageDown', 'End'].includes(key)) gesture('after');
    }));
    listeners.add(editor.onMouseDown(event => {
      dragging = event.target.type === MouseTargetType.SCROLLBAR;
      previousTop = editor.getScrollTop();
    }));
    listeners.add(editor.onMouseUp(() => { dragging = false; }));
    listeners.add(editor.onDidScrollChange(event => {
      if (dragging && event.scrollTopChanged) {
        gesture(event.scrollTop < previousTop ? 'before' : 'after');
        previousTop = event.scrollTop;
      }
    }));
    listeners.add({ dispose: () => cancelAnimationFrame(frame) });
  }

  private async retry(): Promise<void> {
    const source = this.observed;
    if (!source || this.reading?.signal.aborted) { await this.readSelected(); return; }
    if (source.history.stale) this.follow(source);
    else if (source.failedPage) await this.page(source.failedPage);
  }

  private async page(direction: LogReadDirection, repair?: GatewayDiagnosticLogRangeDTO): Promise<void> {
    const source = this.observed;
    if (!source || source.paging) return;
    const boundary = repair ?? source.history.boundary(direction);
    if (!boundary) return;
    if (!repair) { source.history.lock(); this.lockView(true); }
    const paging = source.paging = new AbortController();
    try {
      const floor = source.history.floorOffset(boundary.file_id);
      const result = await readGatewayDiagnosticLogHistory(0, source.target, {
        log_id: source.descriptor.log_id, workspace_id: source.target.workspace_id, direction,
        cursor: direction === 'before' && !repair ? boundary.start_cursor : boundary.end_cursor,
        floor_offset: direction === 'before' && floor ? floor : undefined,
      }, paging.signal);
      await source.render;
      paging.signal.throwIfAborted();
      if (result.gateway_id !== source.target.gateway_id || result.log_id !== source.descriptor.log_id
        || (result.workspace_id ?? undefined) !== source.target.workspace_id) throw new Error(t('plugins.logOwnerMismatch'));
      const editor = this.editor(source);
      const model = editor?.getModel();
      const visible = !repair ? editor?.getVisibleRanges()[0]?.getStartPosition() : undefined;
      const anchor = model && visible ? source.history.anchorAt(model.getOffsetAt(visible), model.getEOL()) : undefined;
      const pixel = editor && visible ? editor.getTopForPosition(visible.lineNumber, visible.column) - editor.getScrollTop() : 0;
      if (source.history.merge(direction, result, !!repair)) {
        source.failedPage = undefined;
        this.setSourceStatus(source);
        await this.render(source);
        if (!paging.signal.aborted && model && editor && anchor && editor.getModel() === model) {
          const offset = source.history.offsetOf(anchor, model.getEOL());
          const position = offset === undefined
            ? (direction === 'before' ? model.getFullModelRange().getEndPosition() : { lineNumber: 1, column: 1 })
            : model.getPositionAt(offset);
          editor.setScrollTop(editor.getTopForPosition(position.lineNumber, position.column) - pixel, ScrollType.Immediate);
        }
      }
    } catch (error) {
      if (paging.signal.aborted) return;
      if (error instanceof HttpRequestError && error.status === 409) source.history.stale = true;
      else source.failedPage = direction;
      this.report(source, error);
    } finally {
      if (source.paging === paging) source.paging = undefined;
      if (this.observed === source) this.updateActions(source);
    }
  }

  private async readSelected(throwOnFailure = false): Promise<void> {
    const scope = this.scope;
    const source = this.updateActiveSource();
    if (!scope || scope.abort.signal.aborted || !source || !this.views.isViewVisible(OUTPUT_VIEW_ID)) return;
    if (this.observed === source && this.reading && !this.reading.signal.aborted) {
      if (throwOnFailure) await this.ready;
      return;
    }
    this.stopReading(this.observed !== source);
    const reading = this.reading = new AbortController();
    this.observed = source;
    this.lockView(!source.history.following);
    const cancel = () => reading.abort();
    scope.abort.signal.addEventListener('abort', cancel, { once: true });
    let ready = false;
    let resolve!: () => void;
    let reject!: (error: unknown) => void;
    const initial = this.ready = new Promise<void>((done, failed) => { resolve = done; reject = failed; });
    const failed = (error: unknown) => {
      if (reading.signal.aborted) return;
      if (!ready) { ready = true; reject(error); }
      this.report(source, error);
      reading.abort();
    };
    const aborted = () => { if (!ready) { ready = true; reject(reading.signal.reason); } };
    reading.signal.addEventListener('abort', aborted, { once: true });
    void watchGatewayDiagnosticLog(0, { ...source.target, log_id: source.descriptor.log_id }, (log, append, baseline) => {
      if (reading.signal.aborted) return;
      const repair = source.history.accept(log, append, baseline);
      if (source.history.stale) this.setSourceStatus(source, t('bottom.gatewayLog.historyChanged'));
      else if (baseline) this.setSourceStatus(source);
      this.updateActions(source);
      if (repair) void this.page('before', repair);
      void this.render(source).then(() => {
        if (!ready && !reading.signal.aborted) { this.watchScroll(source); ready = true; resolve(); }
      }).catch(failed);
    }, reading.signal, () => this.setSourceStatus(source, t('bottom.gatewayLog.reconnecting'))).catch(failed).finally(() => {
      scope.abort.signal.removeEventListener('abort', cancel);
      reading.signal.removeEventListener('abort', aborted);
    });
    try { await initial; }
    catch (error) {
      if (throwOnFailure && !scope.abort.signal.aborted) throw error;
    }
  }

  async openLog(request: GatewayLogTarget, refresh = false): Promise<void> {
    if (request.workspace_id) await workspaceContext.ensureReady();
    else await workspaceContext.ensureGatewayReady();
    this.navigation?.abort.abort();
    const navigation = { abort: new AbortController(), channelId: undefined as string | undefined, target: { ...request }, opening: true }; this.navigation = navigation;
    const lifetime = createManagementTargetLifecycle(t('workbench.settings.reopenSource'));
    const cancel = () => navigation.abort.abort(); lifetime.signal.addEventListener('abort', cancel, { once: true });
    const check = () => { lifetime.check(); navigation.abort.signal.throwIfAborted(); };
    try {
      check();
      if (request.location?.reference && (request.location.reference.gateway_id !== request.gateway_id
        || request.log_id && request.log_id !== request.location.reference.log_id)) throw new Error(t('plugins.logOwnerMismatch'));
      const { gateway_id, gateway_connection_id } = request;
      const snapshot = workspaceContext.getSnapshot();
      const isLocal = gateway_id === snapshot.gatewayId;
      const connection = snapshot.workspaces.find(workspace => workspace.gateway_id === gateway_id)?.remote_gateways
        .find(item => item.gateway_connection_id === gateway_connection_id);
      selectManagementTarget('panel', { gateway_id, gateway_connection_id, connection_kind: isLocal ? 'local' : 'remote_gateway',
        name: isLocal ? t('workbench.managementTarget.local') : connection?.name ?? gateway_id }, request.workspace_id);
      await this.views.openView(OUTPUT_VIEW_ID, true); check(); navigation.opening = false;
      this.updateScope();
      await this.loading; check();
      const logId = request.location?.reference?.log_id ?? request.log_id;
      const id = logId ? this.idFor(request.gateway_id, logId) : undefined;
      if (id && !this.sources.has(id)) {
        this.updateScope(true);
        await this.loading; check();
      }
      const scope = this.scope;
      if (!scope || scope.abort.signal.aborted) throw new Error(t('workbench.workspaceAction.identityChanged'));
      const source = id ? this.sources.get(id) : this.sources.get(this.output.getActiveChannel()?.id ?? '');
      if (!source) throw new Error(t('plugins.logMissing'));
      navigation.channelId = source.id;
      await this.output.showChannel(source.id, true); check();
      await this.readSelected(true); check();
      if (request.location) await this.locate(source, request.location, navigation.abort.signal);
      else {
        if (!refresh) { this.follow(source); await this.render(source); check(); }
        if (request.request_id) await this.findRequest(source, request.request_id, navigation.abort.signal);
      }
      check();
    } finally {
      lifetime.signal.removeEventListener('abort', cancel); lifetime.dispose();
      if (this.navigation === navigation) this.navigation = undefined;
    }
  }

  private async locate(source: LogSource, location: GatewayDiagnosticLogLocateRequest, signal: AbortSignal): Promise<void> {
    if (!source.queryScope || !location.scope || !location.reference || location.scope.source !== source.descriptor.source
      || source.descriptor.source === 'workspace' && !location.scope.workspace_ids.includes(source.target.workspace_id!)) throw new Error(t('plugins.logOwnerMismatch'));
    this.cancelPage(source);
    const result = await locateGatewayDiagnosticLog(0, {
      ...location, include_context: source.history.positioned || undefined,
    }, { gatewayConnectionId: source.target.gateway_connection_id, signal }).catch(error => {
      if (!signal.aborted && error instanceof HttpRequestError && (error.status === 401 || error.status === 403)) this.report(source, error);
      throw error;
    });
    signal.throwIfAborted();
    if (!result.reference || !result.source || (Object.keys(location.reference) as (keyof typeof location.reference)[])
      .some(key => result.reference![key] !== location.reference![key])
      || result.source.log_id !== source.descriptor.log_id || result.source.source !== source.descriptor.source) throw new Error(t('plugins.logOwnerMismatch'));
    const window = result.window;
    const text = window?.text ?? result.text;
    const selection = result.selection ?? result.reference;
    if (text === undefined || window && (window.gateway_id !== source.target.gateway_id
      || window.log_id !== source.descriptor.log_id || (window.workspace_id ?? undefined) !== source.target.workspace_id)) {
      throw new Error(t('plugins.logOwnerMismatch'));
    }
    source.history.locate(text, window);
    this.lockView(true);
    this.setSourceStatus(source);
    await this.render(source);
    this.reveal(source, diagnosticLogSelection(text, selection.start_codepoint, selection.end_codepoint), signal);
    this.updateActions(source);
  }

  private reveal(source: LogSource, selection: ReturnType<typeof diagnosticLogSelection>, signal: AbortSignal): void {
    signal.throwIfAborted();
    const editor = this.editor(source);
    if (!editor) throw new Error(t('plugins.logMissing'));
    editor.setSelection(selection); editor.revealRangeInCenter(selection);
  }

  private async findRequest(source: LogSource, query: string, signal: AbortSignal): Promise<void> {
    if (!query || query.includes('\n') || query.includes('\r') || query.length > 512) throw new Error(t('plugins.logOwnerMismatch'));
    const picks: (IQuickPickItem & { line: number; column: number })[] = [];
    for (const [line, text] of (source.text ?? '').split(/\r?\n/).entries()) {
      let offset = 0, index: number;
      while (picks.length < 100 && (index = text.indexOf(query, offset)) !== -1) {
        picks.push({ label: text.slice(0, 200), description: `${line + 1}:${index + 1}`, line: line + 1, column: index + 1 }); offset = index + query.length;
      }
      if (picks.length === 100) break;
    }
    const token = new CancellationTokenSource();
    const cancel = () => token.cancel(); signal.addEventListener('abort', cancel, { once: true });
    try {
      if (picks.length) {
        const wasFollowing = source.history.following;
        source.history.lock();
        this.lockView(true);
        const chosen = await this.quickInput.pick(picks, { title: t('bottom.gatewayLog.candidates'), matchOnDescription: true }, token.token);
        signal.throwIfAborted();
        if (chosen) {
          this.reveal(source, { startLineNumber: chosen.line, startColumn: chosen.column,
            endLineNumber: chosen.line, endColumn: chosen.column + query.length }, signal);
          this.updateActions(source);
        } else if (wasFollowing) this.follow(source);
        return;
      }
      if (!source.queryScope) return;
      let cursor: string | undefined;
      do {
        const page = await queryGatewayDiagnosticLogs(0, source.target, { scope: source.queryScope, query, cursor, limit: 50 }, signal);
        signal.throwIfAborted();
        if (page.gateway_id !== source.target.gateway_id || page.query !== query || page.scope?.source !== source.queryScope.source
          || page.scope.workspace_ids.length !== source.queryScope.workspace_ids.length
          || page.scope.workspace_ids.some(id => !source.queryScope!.workspace_ids.includes(id))) throw new Error(t('plugins.logOwnerMismatch'));
        const matches = page.items.filter(item => item.reference && item.reference.log_id === source.target.log_id && item.reference.gateway_id === source.target.gateway_id
          && item.source?.source === source.descriptor.source && item.source.log_id === source.target.log_id);
        const coverage = page.complete ? t('bottom.gatewayLog.queryComplete') : t('bottom.gatewayLog.queryIncomplete', page.limited_reason ?? '');
        const choices: (IQuickPickItem & { location?: GatewayDiagnosticLogLocateRequest; more?: boolean })[] = matches.map(item => ({
          label: item.preview, description: `${item.source!.label} · UTF-8 ${item.reference!.line_start} · ${item.reference!.start_codepoint}`,
          location: { scope: source.queryScope, reference: item.reference },
        }));
        if (!page.complete && page.cursor) choices.push({ label: t('bottom.gatewayLog.continueQuery'), more: true });
        if (!choices.length) return;
        const chosen = await this.quickInput.pick(choices, { title: t('bottom.gatewayLog.candidates'), placeHolder: coverage }, token.token);
        signal.throwIfAborted();
        if (!chosen) return;
        if (chosen.location) { await this.locate(source, chosen.location, signal); return; }
        cursor = chosen.more ? page.cursor : undefined;
      } while (cursor);
    } finally { signal.removeEventListener('abort', cancel); token.dispose(); }
  }
}
registerWorkbenchContribution2(WorkspaceOutput.ID, WorkspaceOutput, WorkbenchPhase.AfterRestored);
CommandsRegistry.registerCommand('backyard.output.openLog', (_accessor, request: GatewayLogTarget) =>
  getWorkbenchContribution<WorkspaceOutput>(WorkspaceOutput.ID).openLog(request));
