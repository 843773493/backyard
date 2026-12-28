import { t, formatDate, formatNumber } from '../../../shared/core/i18n/index.js';
import { CancellationToken, CancellationTokenSource } from '../../upstream/src/vs/base/common/cancellation.js';
import { MarkdownString } from '../../upstream/src/vs/base/common/htmlContent.js';
import { CancellationError } from '../../upstream/src/vs/base/common/errors.js';
import type { IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { derived, observableValue, waitForState } from '../../upstream/src/vs/base/common/observable.js';
import Severity from '../../upstream/src/vs/base/common/severity.js';
import { ContributionEnablementState } from '../../upstream/src/vs/workbench/contrib/chat/common/enablement.js';
import {
  IMcpServer, IMcpTool, IMcpPrompt, IMcpServerConnection, IMcpResource, IMcpResourceTemplate,
  IWorkbenchMcpServer, McpConnectionState, McpServerCacheState, McpServerEnablementState,
  McpServerInstallState,
} from '../../upstream/src/vs/workbench/contrib/mcp/common/mcpTypes.js';
import { WorkspaceMcpCatalog, pendingMcpOperation } from './catalog.js';
import { pluginStateLabel } from '../extensions/packages/pluginScope.js';
import { failureSummary } from '../../../shared/core/failurePresentation.js';
import { errorDiagnostic, errorSummary } from '../../../web/src/utils/errorMessage.js';

const statusLabels: Readonly<Record<string, string>> = {
  ready: t('workbench.mcp.status.ready'), disabled: t('workbench.mcp.status.disabled'), failed: t('workbench.mcp.status.failed'), authorization_required: t('workbench.mcp.status.authorizationRequired'), unavailable: t('workbench.mcp.status.unavailable'),
  pending: t('workbench.mcp.status.pending'), waiting_user: t('workbench.mcp.status.waitingUser'), verifying: t('workbench.mcp.status.verifying'),
  succeeded: t('workbench.mcp.status.succeeded'), expired: t('workbench.mcp.status.expired'), cancelled: t('workbench.mcp.status.cancelled'),
};

/** 原列表、详情与生命周期命令共享此对象；全部业务状态从同一后端快照派生。 */
export class WorkspaceMcpServer implements IMcpServer, IWorkbenchMcpServer {
  readonly local = undefined;
  readonly gallery = undefined;
  readonly installable = undefined;
  readonly config = undefined;
  readonly readmeUrl = undefined;
  readonly installState = McpServerInstallState.Uninstalled;
  readonly codicon = 'plug';
  private readonly revision = observableValue(this, 0);
  private fingerprint = '';
  readonly connection = observableValue<IMcpServerConnection | undefined>(this, undefined);
  // 管理合同只公布工具摘要；Workbench 不注册可执行工具，Agent 仍消费 McpCatalogOwner 的完整目录。
  readonly tools = observableValue<readonly IMcpTool[]>(this, []);
  readonly prompts = observableValue<readonly IMcpPrompt[]>(this, []);
  readonly capabilities = observableValue(this, 0);
  readonly serverMetadata: IMcpServer['serverMetadata'] = observableValue(this, undefined);
  readonly enablement = derived(this, reader => {
    this.revision.read(reader);
    return this.data?.enabled ? ContributionEnablementState.EnabledWorkspace : ContributionEnablementState.DisabledWorkspace;
  });
  readonly connectionState = derived<McpConnectionState>(this, reader => {
    this.revision.read(reader);
    if (this.catalog.snapshot.error || !this.data) return { state: McpConnectionState.Kind.Error, message: errorSummary(this.catalog.snapshot.error ?? t('workbench.mcp.missingService')) };
    if (pendingMcpOperation(this.operation)) return { state: McpConnectionState.Kind.Starting };
    if (this.data.status === 'ready') return { state: McpConnectionState.Kind.Running };
    if (this.data.status === 'failed') return { state: McpConnectionState.Kind.Error, message: failureSummary(this.operation?.error_message ?? this.statusLabel) };
    return { state: McpConnectionState.Kind.Stopped, reason: this.data.status === 'authorization_required' ? 'needs-user-interaction' : undefined };
  });
  readonly cacheState = derived(this, reader => this.connectionState.read(reader).state === McpConnectionState.Kind.Running ? McpServerCacheState.Live : McpServerCacheState.Unknown);
  readonly registrationId: string;
  readonly definition: IMcpServer['definition'];
  readonly collection: IMcpServer['collection'];

  constructor(readonly catalog: WorkspaceMcpCatalog, readonly name: string,
    private readonly openDetails: (server: WorkspaceMcpServer) => Promise<void>, private readonly watch: () => IDisposable,
    private readonly reportFailure?: (error: unknown) => Error) {
    const current = catalog.server(name);
    if (!current) throw new Error(t('workbench.mcp.serverRemoved'));
    this.registrationId = current.registration_id;
    this.definition = { id: JSON.stringify([catalog.key, name, this.registrationId]), label: current.display_name };
    this.collection = { id: catalog.key, label: `${catalog.label} · ${catalog.target.gateway_id}`, order: 0 };
  }

  get id(): string { return this.definition.id; }
  get label(): string { return this.data?.display_name ?? this.definition.label; }
  get data() {
    const current = this.catalog.server(this.name);
    return current?.registration_id === this.registrationId ? current : undefined;
  }
  get operation() { return this.data && this.catalog.operation(this.name); }
  get isPending(): boolean { return pendingMcpOperation(this.operation); }
  get statusLabel(): string {
    if (this.catalog.snapshot.error) return t('workbench.mcp.catalogUnavailable');
    const status = this.operation && (pendingMcpOperation(this.operation) || ['cancelled', 'expired', 'failed'].includes(this.operation.status)) ? this.operation.status : this.data?.status;
    return status ? statusLabels[status] ?? status : t('workbench.mcp.removed');
  }
  get sourceLabel(): string {
    const source = this.data?.service;
    return source ? t(source.workspace_id ? 'workbench.mcp.workspacePlugin' : 'workbench.mcp.sharedPlugin', source.plugin_id)
      : t('workbench.mcp.externalService');
  }
  get pluginSlot() {
    const source = this.data?.service;
    return source && this.catalog.pluginRuntime?.snapshot?.plugins.find(slot => slot.gateway_id === source.gateway_id
      && slot.binding?.package_id === source.package_id && slot.binding.plugin_id === source.plugin_id
      && (slot.binding.workspace_id ?? undefined) === (source.workspace_id ?? undefined));
  }
  get serviceStatusLabel(): string {
    if (!this.data?.service) return t('workbench.mcp.externallyManaged');
    const runtime = this.catalog.pluginRuntime, slot = this.pluginSlot, source = this.data.service;
    if (source.gateway_id !== this.catalog.target.gateway_id) return source.gateway_id;
    if (runtime?.error) return errorSummary(runtime.error);
    if (!runtime?.snapshot) return t('workbench.mcp.runtimeNotRead');
    if (!slot) return t('workbench.mcp.pluginNotRunning');
    if (slot.binding?.package_version !== source.package_version
      || (slot.instance && slot.instance.package_version !== source.package_version)) return t('workbench.mcp.pluginVersionMismatch', source.package_version);
    return failureSummary(`${pluginStateLabel(slot.state)}${slot.error ? ' · ' + slot.error : ''}`);
  }
  get description(): string {
    const data = this.data;
    if (!data) return t('workbench.mcp.removed');
    const connection = data.status === 'ready' || data.tools.length
      ? t('workbench.mcp.connectionSummary', this.statusLabel, formatNumber(data.tools.length))
      : `${this.statusLabel} · ${t('workbench.mcp.toolsUnknown')}`;
    return `${connection} · ${t(data.persistent ? 'workbench.mcp.persistent' : 'workbench.mcp.temporary')} · ${this.sourceLabel} · ${data.service ? this.serviceStatusLabel + ' · ' : ''}${this.catalog.label}`;
  }
  get runtimeStatus() {
    return { state: this.data?.enabled ? McpServerEnablementState.Enabled : McpServerEnablementState.DisabledWorkspace,
      message: { severity: this.catalog.snapshot.error || this.catalog.snapshot.actionError || this.operation?.error_code || this.catalog.pluginRuntime?.error || this.pluginSlot?.error ? Severity.Error : Severity.Info,
        text: new MarkdownString().appendText(errorSummary(this.catalog.snapshot.actionError ?? this.catalog.snapshot.error ?? this.operation?.error_message ?? this.description)) } };
  }
  get canConnect(): boolean { return !this.catalog.isBusy && Boolean(this.data?.available_actions.includes('connect')) && !this.catalog.snapshot.error && !this.isPending && this.data?.status !== 'ready'; }
  get canStop(): boolean { return !this.catalog.isBusy && !this.catalog.snapshot.error && (this.isPending || Boolean(this.data?.available_actions.includes('disconnect'))); }
  get canAuthorize(): boolean { return !this.catalog.isBusy && !this.catalog.snapshot.error && this.operation?.status === 'waiting_user'; }
  changed(): boolean {
    const fingerprint = JSON.stringify([this.data, this.operation, this.catalog.isBusy,
      this.catalog.snapshot.error === undefined ? undefined : errorDiagnostic(this.catalog.snapshot.error),
      this.catalog.snapshot.actionError === undefined ? undefined : errorDiagnostic(this.catalog.snapshot.actionError),
      this.catalog.snapshot.catalog?.catalog_revision, this.catalog.snapshot.catalog?.catalog_generation, this.serviceStatusLabel]);
    if (fingerprint === this.fingerprint) return false;
    this.fingerprint = fingerprint;
    this.revision.set(this.revision.get() + 1, undefined);
    return true;
  }
  readDefinitions(): ReturnType<IMcpServer['readDefinitions']> { return observableValue(this, { server: undefined, collection: undefined }); }
  async start(): Promise<McpConnectionState> {
    if (!this.catalog.snapshot.error && this.data?.enabled && (this.isPending || this.data.status === 'ready')) return this.connectionState.get();
    if (!this.canConnect) throw new Error(t('workbench.mcp.cannotConnect'));
    await this.act('connect');
    return this.connectionState.get();
  }
  async stop(): Promise<void> {
    if (!this.canStop) throw new Error(t('workbench.mcp.cannotStop'));
    await this.act(pendingMcpOperation(this.operation) ? 'cancel' : 'disconnect');
  }
  async authorize(): Promise<void> {
    if (!this.canAuthorize) throw new Error(t('workbench.mcp.authorizationNoPending'));
    await this.act('authorize');
  }
  async reconnect(): Promise<void> {
    if (!this.canStop || this.isPending) throw new Error(t('workbench.mcp.cannotStop'));
    const observation = this.observe();
    const cancellation = new CancellationTokenSource();
    let timeout: ReturnType<typeof setTimeout> | undefined;
    try {
      const receipt = await this.act('disconnect');
      timeout = setTimeout(() => cancellation.cancel(), Math.max(0, receipt.deadline * 1000 - Date.now()));
      // 操作终态与目录分别到达，同名替换或其它操作接手时不得继续连接。
      await waitForState(this.revision, () => this.operation?.status === 'succeeded' && this.canConnect,
        () => this.catalog.snapshot.error || (this.operation?.operation_id !== receipt.operation_id ||
          (!this.isPending && this.operation.status !== 'succeeded') ? new Error(this.operation?.error_message || t('workbench.mcp.cannotConnect')) : undefined),
        cancellation.token);
      clearTimeout(timeout);
      if (!this.canConnect || this.operation?.operation_id !== receipt.operation_id) throw new Error(t('workbench.mcp.cannotConnect'));
      await this.start();
    } catch (cause) {
      if (cancellation.token.isCancellationRequested) throw new Error(t('workbench.mcp.disconnectUnconfirmed'));
      throw cause;
    } finally {
      clearTimeout(timeout);
      cancellation.dispose();
      observation.dispose();
    }
  }
  private async act(action: 'connect' | 'disconnect' | 'authorize' | 'cancel') {
    if (!this.data) throw new Error(t('workbench.mcp.serverRemoved'));
    try { return await this.catalog.act(this.name, action); }
    catch (error) {
      if (error instanceof CancellationError) throw error;
      throw this.reportFailure?.(error) ?? error;
    }
  }
  observe(): IDisposable { return this.watch(); }
  showOutput(): Promise<void> { return this.openDetails(this); }
  async *resources(): AsyncIterable<IMcpResource[]> { throw new Error(t('workbench.mcp.resourcesUnavailable')); }
  async resourceTemplates(): Promise<IMcpResourceTemplate[]> { throw new Error(t('workbench.mcp.templatesUnavailable')); }
  async getManifest(): Promise<never> { throw new Error(t('workbench.mcp.manifestUnavailable')); }
  sectionText(tab: string): string {
    const data = this.data;
    if (!data) return t('workbench.mcp.removed');
    if (tab === 'tools') return data.tools.map(tool => `${tool.remote_name}\n${tool.description}`).join('\n\n')
      || (data.status === 'ready' ? t('workbench.mcp.noTools') : t('workbench.mcp.toolsUnknown'));
    if (tab === 'logs') {
      const records = this.catalog.snapshot.operations.filter(operation => operation.server_id === this.name);
      return records.map(item => `${formatDate(item.updated_at * 1000)} · ${item.action} · ${item.status} · ${item.stage}\n${item.operation_id}\n${item.error_code ?? ''}`)
        .join('\n\n') || t('workbench.mcp.noOperations');
    }
    const definition = data.definition;
    return JSON.stringify({ server_id: this.name, enabled: data.enabled, persistent: data.persistent,
      transport: definition?.transport ?? data.transport, service: data.service,
      command: definition?.command, cwd: definition?.cwd, header_names: Object.keys(definition?.headers ?? {}),
      environment_keys: Object.keys(definition?.env ?? {}),
    }, null, 2);
  }
  async getReadme(token: CancellationToken): Promise<string> {
    if (token.isCancellationRequested) throw new CancellationError();
    const document = new MarkdownString();
    const line = (label: string, value: string) => { document.appendText(t('workbench.mcp.detailLine', label, value)); document.appendMarkdown('\n\n'); };
    document.appendMarkdown(t('workbench.mcp.detailsHeading'));
    line(t('workbench.mcp.serviceLabel'), this.label);
    line('Server ID', this.name);
    if (this.data) line(t('workbench.mcp.createdBy'), this.data.created_by);
    line(t('workbench.mcp.sourceLabel'), this.sourceLabel);
    line(t('workbench.mcp.serviceStatusLabel'), this.serviceStatusLabel);
    line('Gateway', this.catalog.target.gateway_id);
    line(t('workbench.mcp.workspaceLabel'), this.catalog.target.workspace_id);
    if (this.catalog.target.backend_id) line('Backend', this.catalog.target.backend_id);
    if (this.catalog.target.gateway_connection_id) line(t('workbench.mcp.gatewayConnectionLabel'), this.catalog.target.gateway_connection_id);
    line(t('workbench.mcp.statusLabel'), this.statusLabel);
    line(t('workbench.mcp.transportLabel'), this.data?.transport ?? t('workbench.mcp.removed'));
    const snapshot = this.catalog.snapshot;
    if (snapshot.error) line(t('workbench.mcp.catalogErrorLabel'), errorDiagnostic(snapshot.error));
    if (snapshot.actionError) line(t('workbench.mcp.managementErrorLabel'), errorDiagnostic(snapshot.actionError));
    if (this.catalog.pluginRuntime?.error) line(t('workbench.mcp.serviceStatusLabel'), errorDiagnostic(this.catalog.pluginRuntime.error));
    if (snapshot.catalog) { line(t('workbench.mcp.catalogRevisionLabel'), snapshot.catalog.catalog_revision); line(t('workbench.mcp.catalogGenerationLabel'), String(snapshot.catalog.catalog_generation)); }
    if (this.data?.connection_ref) line(t('workbench.mcp.connectionLabel'), this.data.connection_ref);
    if (this.data?.service) {
      const source = this.data.service;
      line(t('workbench.mcp.pluginServiceLabel'), `${source.package_id}@${source.package_version} · ${source.plugin_id} · ${source.service_id}`);
      line('Gateway', source.gateway_id);
      line(t('workbench.mcp.pluginScopeLabel'), source.workspace_id ? t('workbench.mcp.workspaceScope', source.workspace_id) : 'Gateway');
      if (this.pluginSlot?.instance) line(t('workbench.mcp.instanceLabel'), this.pluginSlot.instance.instance_id);
    }
    if (this.data?.unavailable_reason) line(t('workbench.mcp.sourceUnavailableLabel'), this.data.unavailable_reason);
    if (this.operation) {
      line(t('workbench.mcp.operationLabel'), `${this.operation.action} · ${statusLabels[this.operation.status] ?? this.operation.status} · ${this.operation.stage}`);
      line(t('workbench.mcp.operationIdLabel'), this.operation.operation_id);
      if (this.operation.error_code || this.operation.error_message) line(t('workbench.mcp.errorLabel'), [this.operation.error_code, this.operation.error_message].filter(Boolean).join(' · '));
      if (pendingMcpOperation(this.operation)) line(t('workbench.mcp.deadlineLabel'), formatDate(this.operation.deadline * 1000, { dateStyle: 'short', timeStyle: 'medium' }));
    }
    document.appendMarkdown(t('workbench.mcp.toolsHeading'));
    for (const tool of this.data?.tools ?? []) line(tool.remote_name, tool.description);
    document.appendText(t('workbench.mcp.toolsNote'));
    document.appendMarkdown('\n\n');
    document.appendText(t('workbench.mcp.managementSupport'));
    return document.value;
  }
  dispose(): void { /* 对象只是后端镜像；关闭详情不关闭目标连接。 */ }
}
