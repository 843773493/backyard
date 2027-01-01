import { t } from '../../../../shared/core/i18n/index.js';
import { settingsGroupLabel, type SettingsScope } from '../categories.js';
import { CancellationToken, CancellationTokenSource } from '../../../upstream/src/vs/base/common/cancellation.js';
import { CancellationError } from '../../../upstream/src/vs/base/common/errors.js';
import { Emitter } from '../../../upstream/src/vs/base/common/event.js';
import { parse, parseTree, findNodeAtLocation, type ParseError } from '../../../upstream/src/vs/base/common/json.js';
import { applyEdits, setProperty } from '../../../upstream/src/vs/base/common/jsonEdit.js';
import { Disposable, DisposableStore, MutableDisposable, type IDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../../upstream/src/vs/base/common/uri.js';
import { ConfigurationTarget, IConfigurationService, type IConfigurationValue } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import { ConfigurationScope } from '../../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import { IFileService } from '../../../upstream/src/vs/platform/files/common/files.js';
import { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ServiceCollection } from '../../../upstream/src/vs/platform/instantiation/common/serviceCollection.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { ITextModelService } from '../../../upstream/src/vs/editor/common/services/resolverService.js';
import { DefaultSettings, Settings2EditorModel, nullRange } from '../../../upstream/src/vs/workbench/services/preferences/common/preferencesModels.js';
import type { ISetting, ISettingsGroup } from '../../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { createValidator } from '../../../upstream/src/vs/workbench/services/preferences/common/preferencesValidation.js';
import { ITextFileService, type ITextFileEditorModel, type ITextFileEditorModelManager } from '../../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { onGatewayTokenInvalidated } from '../../../../web/src/api/http.js';
import { requireGatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { PluginConfigurationSchemasDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { ConfigDefinitionSyncRequest, ConfigSourceDocumentDTO } from '@backyard/protocol/json/workspace/v2/public';
import { managementGateway, type ManagementTarget } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { configSourceFiles, configSourceEditorUri } from './sourceEditor.js';
import { ConfigurationSourceOwner, settingsSourceScope, sourceDocumentPath, sourceEditorChoice, workspaceSourceInfo, type SourceDocument } from './sourceOwner.js';
import { ITargetSettingsContext, type TargetSettingsLocation } from '../scope.js';
import { inspectActiveConfigOptions } from '../../../../web/src/api/configSources.js';
import { comparePluginVersionsNewestFirst } from '../../extensions/packages/pluginInventory.js';

type Schema = Record<string, unknown>;
const fieldMessages: Record<string, string> = {
  'plugins.configuration.values': 'settings.plugin.configuration.values',
  'plugins.sharing.entries': 'settings.plugin.sharing.entries',
  'plugins.sources.entries': 'settings.plugin.sources.entries',
  'plugins.runtime.entries': 'settings.plugin.runtime.entries',
  'plugins.workspace_defaults.entries': 'settings.plugin.workspace_defaults.entries',
  'session_history.loading.initial.turns': 'settings.history.initialTurns',
  'session_history.loading.initial.include': 'settings.history.initialInclude',
  'session_history.loading.anchor.before_turns': 'settings.history.beforeTurns',
  'session_history.loading.anchor.after_turns': 'settings.history.afterTurns',
  'session_history.loading.anchor.include': 'settings.history.anchorInclude',
  'context.compaction.apply_fraction': 'settings.compaction.applyFraction',
};
interface SourceSetting { path: string[]; schema: Schema }
function object(value: unknown): Schema { return value && typeof value === 'object' && !Array.isArray(value) ? value as Schema : {}; }
function at(value: unknown, path: readonly (string | number)[]): unknown {
  for (const key of path) { if (!value || typeof value !== 'object') return undefined; value = (value as Schema)[key]; }
  return value;
}
function requestLogBaseLimit(path: string[]): string[] | undefined {
  if (path[0] !== 'logging' || path[1] !== 'llm_requests' || path[2] !== 'retention') return;
  return path[3] === 'by_task_type' && path.length === 6 ? [...path.slice(0, 3), path[5]]
    : path.length === 4 ? path : undefined;
}

export function settingsEditorIdentity(location: TargetSettingsLocation): string {
  return JSON.stringify([location.gateway_id, location.workspace_id, location.source_key]);
}
export interface SettingsSourceSelection {
  settingsSource?: { location: TargetSettingsLocation; document: SourceDocument };
}
export function settingsHistoryLocation(location: TargetSettingsLocation): Omit<TargetSettingsLocation, 'gateway_connection_id'> {
  const { gateway_connection_id: _route, ...stable } = location;
  return stable;
}
export function parseSettingsLocation(value: unknown): TargetSettingsLocation {
  const location = object(value);
  if (location.version !== 2 || !['gateway_id', 'source_key', 'name'].every(key => typeof location[key] === 'string' && location[key])
    || location.workspace_id !== undefined && (typeof location.workspace_id !== 'string' || !location.workspace_id)
    || location.gateway_connection_id !== undefined && typeof location.gateway_connection_id !== 'string') throw new Error(t('settings.editor.historyMissingTarget'));
  return { version: 2, gateway_id: location.gateway_id as string, source_key: location.source_key as string, name: location.name as string,
    workspace_id: location.workspace_id as string | undefined, gateway_connection_id: location.gateway_connection_id as string | undefined };
}

/** 原目标选择只读来源目录，不再发现或准备 Extension Host 的 profile/view。 */
export async function captureSettingsLocation(parent: IInstantiationService, token: CancellationToken, target: Pick<ManagementTarget, 'gateway_id' | 'gateway_connection_id' | 'name'> = managementGateway('settings'),
  explicit?: { workspace_id?: string; source_key?: string; source_scope?: SettingsScope | 'default' }):
Promise<{ location: TargetSettingsLocation; document: SourceDocument } | undefined> {
  const quick = parent.invokeFunction(accessor => accessor.get(IQuickInputService));
  const frozen = { ...target };
  const controller = new AbortController(), cancellation = new CancellationTokenSource(token);
  const cancelled = cancellation.token.onCancellationRequested(() => controller.abort(new CancellationError()));
  const invalidate = () => { controller.abort(new Error(t('settings.editor.sourceTargetChanged'))); cancellation.cancel(); };
  const release = onGatewayTokenInvalidated(0, invalidate);
  const initial = workspaceContext.getSnapshot();
  const releaseContext = workspaceContext.subscribe(() => { if (workspaceContext.getSnapshot().gatewayId !== initial.gatewayId) invalidate(); });
  try {
    if (token.isCancellationRequested) throw new CancellationError();
    await workspaceContext.refresh();
    controller.signal.throwIfAborted();
    const refreshed = workspaceContext.getSnapshot();
    if (refreshed.error) throw new Error(refreshed.error);
    if (refreshed.loading || !refreshed.gatewayId) throw new Error(t('settings.editor.targetsNotRefreshed'));
    const workspaces = refreshed.workspaces;
    const scopes = [{ label: t('settings.editor.gatewayConfiguration'), description: frozen.name, detail: frozen.gateway_id, workspaceId: undefined as string | undefined },
      ...workspaces.filter(workspace => workspace.gateway_id === frozen.gateway_id).map(workspace => ({ label: workspace.name,
        description: t('settings.editor.workspacePrefix') + workspace.status, detail: workspace.workspace_id, workspaceId: workspace.workspace_id }))];
    const scope = explicit ? scopes.find(scope => scope.workspaceId === explicit.workspace_id) : await quick.pick(scopes,
      { title: t('settings.editor.chooseTarget'), prompt: `Gateway ${frozen.gateway_id}`, placeHolder: t('settings.editor.readSourceBoundary') }, cancellation.token);
    controller.signal.throwIfAborted();
    if (explicit && !scope) throw new Error(t('workbench.settings.targetOffline'));
    if (!scope) return;
    if (scope.workspaceId) {
      const workspace = requireGatewayWorkspaceRequestTarget(workspaces, { gatewayId: frozen.gateway_id, workspaceId: scope.workspaceId });
      if (!frozen.gateway_connection_id && !workspace.starting && workspace.status !== 'ready') throw new Error(t('settings.editor.workspaceUnavailable', workspace.name, workspace.status));
    }
    const owner = new ConfigurationSourceOwner({ gateway_id: frozen.gateway_id, gateway_connection_id: frozen.gateway_connection_id, workspace_id: scope.workspaceId });
    let sourceKey = explicit?.source_key;
    if (!sourceKey) {
      const listed = await owner.list(controller.signal);
      controller.signal.throwIfAborted();
      const sources = listed.sources.filter(source => source.source_key).map(source => ({
        ...sourceEditorChoice(owner.target, source),
        layer: source.layer, scope: settingsSourceScope(owner.target, source) }));
      // 仅按实际父链选择。临时补丁和自定义文件始终由用户显式指定。
      const layer = explicit?.source_scope === 'workspace' ? 'workspace' : 'user_local';
      const preferred = explicit?.source_scope === 'default'
        ? sources.find(source => source.layer === 'user_local') ?? sources.find(source => source.layer === 'workspace')
        : sources.find(source => source.scope === explicit?.source_scope && source.layer === layer);
      const selected = explicit?.source_scope ? preferred : await quick.pick(sources,
        { title: t('settings.editor.chooseFormalSource'), prompt: `${frozen.gateway_id} · ${scope.label}`,
          matchOnDescription: true, matchOnDetail: true, placeHolder: t('settings.editor.sourceAccessBoundary') }, cancellation.token);
      controller.signal.throwIfAborted();
      if (explicit?.source_scope && !selected) throw new Error(t('settings.editor.selectedSourceIdentityMissing', explicit.source_scope));
      if (!selected) return;
      sourceKey = selected.sourceKey;
    }
    // 精确身份和来源 JSONC 使用同一读取入口，合法的只读父来源不依赖 active 目录是否列出它。
    const document = await owner.read(sourceKey, undefined, controller.signal);
    controller.signal.throwIfAborted();
    const uri = 'source_baseline' in document ? document.source_baseline[sourceKey]?.uri : undefined;
    return { location: { ...owner.target, version: 2, source_key: sourceKey,
      name: (scope.workspaceId ? workspaceSourceInfo(document.layer)?.label : undefined)
        ?? (document.layer === 'inline' ? t('workbench.settings.builtInSource')
        : document.layer === 'user_local' ? t('workbench.settings.localSource')
        : document.layer === 'runtime_override' ? t('workbench.settings.runtimeSource')
        : settingsSourceScope(owner.target, { layer: document.layer, uri }) === 'backend' && explicit?.source_scope
          ? t('workbench.settings.backendSettings') : scope.label) }, document };
  } finally { release(); releaseContext(); cancelled.dispose(); cancellation.dispose(); controller.abort(); }
}

/** 原 Settings2EditorModel 的目标局部 schema 投影；不注册全局业务配置。 */
class SourceDefaults extends DefaultSettings {
  constructor(private readonly source: SourceSettings, ...args: ConstructorParameters<typeof DefaultSettings>) { super(...args); }
  override getSettingsGroups(): ISettingsGroup[] { return [{ id: 'mostCommonlyUsed', title: t('settings.editor.commonlyUsed'), sections: [], range: nullRange, titleRange: nullRange }, ...this.source.groups]; }
  override getRegisteredGroups(): ISettingsGroup[] { return this.source.groups; }
}

export class SourceSettings extends Disposable {
  saveFailed = false;
  private schemaObservation?: { subscription: MutableDisposable<IDisposable>; observe: () => IDisposable };
  private readonly changed = this._register(new Emitter<boolean>());
  readonly onDidChange = this.changed.event;
  private readonly fields = new Map<string, SourceSetting>();
  readonly groups: ISettingsGroup[] = [];
  readonly resource: URI;
  constructor(readonly location: TargetSettingsLocation, readonly model: ITextFileEditorModel, private readonly files: IFileService,
    private schemas: PluginConfigurationSchemasDTO | undefined, textFiles: ITextFileEditorModelManager) {
    super();
    this.resource = configSourceEditorUri(location, location.source_key);
    this.buildFields();
    this._register(configSourceFiles(files).onDidChangeSource(resource => { if (resource.toString() === this.resource.toString()) this.changed.fire(false); }));
    this._register(model.onDidChangeContent(() => this.changed.fire(false)));
    const reload = () => { this.saveFailed = false; this.buildFields(); this.changed.fire(true); };
    // 声明由安装事件更新；正式保存／还原只重建当前绑定的字段，不再补读库存。
    this._register(model.onDidSave(reload));
    this._register(model.onDidSaveError(() => {
      // 未确认的提交单独查询，不能在查到成功回执后仍沿用文本模型的写入错误。
      this.saveFailed = !this.pendingSubmission;
      this.changed.fire(false);
    }));
    this._register(textFiles.onDidRevert(reverted => { if (reverted === model) reload(); }));
    this._register(model.onDidChangeDirty(() => { this.saveFailed = false; this.changed.fire(false); }));
  }
  replaceSchemas(schemas: PluginConfigurationSchemasDTO | undefined): void {
    this.schemas = schemas;
    this.buildFields();
    this.changed.fire(true);
  }
  bindSchemaObservation(subscription: MutableDisposable<IDisposable>, observe: () => IDisposable): void {
    this.schemaObservation = { subscription, observe };
  }
  setVisible(visible: boolean): void {
    const observation = this.schemaObservation;
    if (!observation || this._store.isDisposed) return;
    if (!visible) observation.subscription.clear();
    else if (!observation.subscription.value) observation.subscription.value = observation.observe();
  }
  invalidateSchemas(): void {
    this.schemaObservation?.subscription.dispose();
    this.schemaObservation = undefined;
    this.replaceSchemas(undefined);
  }
  get document(): SourceDocument { return configSourceFiles(this.files).currentDocument(this.resource); }
  get saving(): boolean { return configSourceFiles(this.files).isSaving(this.resource); }
  get unconfirmedSubmission(): string | undefined { return this.saving ? undefined : this.pendingSubmission; }
  get pendingSubmission(): string | undefined { return configSourceFiles(this.files).pendingSubmission(this.resource); }
  workspaceDraftKey(document: ConfigSourceDocumentDTO): string {
    const baseline = Object.keys(document.source_baseline).sort().map(key => [key, document.source_baseline[key]]);
    return JSON.stringify([this.model.textEditorModel!.getVersionId(), document.writable, document.file_digest, baseline]);
  }
  inspectSourcePlanModels(planId: string, signal?: AbortSignal) {
    const jsonc = this.model.isDirty() && this.document.writable ? this.model.textEditorModel!.getValue() : undefined;
    return configSourceFiles(this.files).inspectPlanModels(this.resource, planId, jsonc, signal);
  }
  prepareDefinitionCopy(providerId: string, modelId: string | undefined, name: string, signal: AbortSignal) {
    return configSourceFiles(this.files).prepareDefinitionCopy(this.resource, this.model.textEditorModel!.getValue(), providerId, modelId, name, signal);
  }
  preflightDraft(signal?: AbortSignal, options?: { modelRef?: { provider_id: string; model_id?: string }; jsonc?: string }) {
    return configSourceFiles(this.files).preflight(this.resource, options?.jsonc ?? this.model.textEditorModel!.getValue(), signal, options?.modelRef);
  }
  previewDefinitionSync(definitions: ConfigDefinitionSyncRequest['definitions'], signal: AbortSignal) {
    return configSourceFiles(this.files).previewDefinitionSync(this.resource, this.model.textEditorModel!.getValue(), definitions, signal);
  }
  async inspectOptions(signal: AbortSignal, selector: { provider_id: string; model_id?: string }) {
    if (!this.location.workspace_id) throw new Error(t('configuration.entities.workspaceRequired'));
    const source = this.document;
    if (!('source_baseline' in source)) throw new Error(t('configuration.entities.workspaceRequired'));
    const providers = object(at(source.effective, ['llm', 'providers']));
    const models = object(at(providers, [selector.provider_id, 'models']));
    // 已保存但尚未发布的定义不能通过 active 入口检查；直接预检原来源。
    if (this.model.isDirty() || !Object.hasOwn(providers, selector.provider_id)
      || selector.model_id !== undefined && !Object.hasOwn(models, selector.model_id)) {
      return this.preflightDraft(signal, { modelRef: selector });
    }
    const version = this.model.textEditorModel!.getVersionId();
    const result = await inspectActiveConfigOptions({ ...this.location, workspace_id: this.location.workspace_id }, selector, signal);
    signal.throwIfAborted();
    if (version !== this.model.textEditorModel!.getVersionId()) throw new Error(t('configuration.entities.definitionChanged', selector.provider_id));
    const document = this.document;
    if (!('source_baseline' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    const keys = ['uri', 'presence', 'layer_revision', 'layer_digest', 'source_generation'] as const;
    const baselineMatches = Object.keys(document.source_baseline).length === Object.keys(result.source_baseline).length
      && Object.entries(document.source_baseline).every(([key, source]) => {
        const active = result.source_baseline[key];
        return active && keys.every(field => source[field] === active[field]);
      });
    // 来源已保存但尚未生效时仍检查真实来源草稿，不能用 active 冒充其选项。
    return !this.model.isDirty() && result.active_revision === document.active_revision && result.active_digest === document.active_digest && baselineMatches
      ? result : this.preflightDraft(signal, { modelRef: selector });
  }
  /** 用真实 JSON 路径定位来源字段，不能把展示用的点分键当作 JSON 属性。 */
  settingSelection(key: string, edit: boolean) {
    const text = this.model.textEditorModel;
    const field = this.fields.get(key);
    if (!text || !field) return undefined;
    const value = findNodeAtLocation(parseTree(text.getValue()), sourceDocumentPath(this.location, field.path));
    if (!value) return undefined;
    const node = edit ? value : value.parent?.children?.[0] ?? value;
    const start = text.getPositionAt(node.offset), end = text.getPositionAt(node.offset + node.length);
    return { startLineNumber: start.lineNumber, startColumn: start.column, endLineNumber: end.lineNumber, endColumn: end.column };
  }
  querying = false;
  async saveOrQuery(): Promise<void> {
    if (this.saving || this.querying) return;
    if (!this.pendingSubmission) {
      await this.model.save();
      return;
    }
    this.querying = true;
    try {
      this.changed.fire(false);
      const version = this.model.textEditorModel!.getVersionId();
      const document = await configSourceFiles(this.files).query(this.resource, { acknowledge: true });
      if (this.pendingSubmission) throw new Error(t('settings.editor.originalSaveUnknown', this.pendingSubmission));
      this.saveFailed = !document.edit?.source_saved;
      if (!this.model.isDirty() && this.model.textEditorModel!.getVersionId() === version) await this.model.revert();
    } finally {
      this.querying = false;
      this.changed.fire(false);
    }
  }
  unboundPluginParameters(): { packageId: string; pluginId: string; installation: 'declared' | 'unavailable' | 'unknown' }[] | undefined {
    const errors: ParseError[] = [];
    const payload: unknown = parse(this.model.textEditorModel!.getValue(), errors);
    if (errors.length) return undefined;
    const values = object(at(payload, sourceDocumentPath(this.location, ['plugins', 'configuration', 'values'])));
    const bindings = at(this.document.source_effective, ['plugins', 'runtime', 'entries']);
    const bound = new Set(Array.isArray(bindings) ? bindings.flatMap(binding => {
      const entry = object(binding);
      return typeof entry.package_id === 'string' && typeof entry.plugin_id === 'string'
        ? [JSON.stringify([entry.package_id, entry.plugin_id])] : [];
    }) : []);
    return Object.entries(values).flatMap(([packageId, plugins]) => Object.entries(object(plugins)).flatMap(([pluginId, parameters]) => {
      if (!Object.keys(object(parameters)).length || bound.has(JSON.stringify([packageId, pluginId]))) return [];
      const installation = this.schemas === undefined ? 'unknown'
        : this.schemas.plugins.some(plugin => plugin.package_id === packageId && plugin.plugin_id === pluginId) ? 'declared' : 'unavailable';
      return [{ packageId, pluginId, installation }];
    }));
  }
  createModel(parent: IInstantiationService): Settings2EditorModel {
    const defaults = parent.invokeFunction(accessor => new SourceDefaults(this, [], ConfigurationTarget.USER_REMOTE, accessor.get(IConfigurationService)));
    this._register(defaults);
    const model = parent.createInstance(Settings2EditorModel, defaults);
    return model;
  }
  inspect(key: string, language?: string): IConfigurationValue<unknown> {
    const field = this.fields.get(key);
    if (!field || language) return {};
    const errors: ParseError[] = [], payload: unknown = parse(this.model.textEditorModel!.getValue(), errors);
    if (errors.length) throw new Error(t('settings.editor.invalidDraftForForm'));
    const document = this.document;
    const local = at(payload, sourceDocumentPath(this.location, field.path)), effective = at(document.source_effective, field.path);
    let inherited = field.schema.default;
    if (!document.source_inherited) throw new Error(t('settings.editor.inheritedMissing'));
    const baseLimit = field.path[3] === 'by_task_type' ? requestLogBaseLimit(field.path) : undefined;
    const inheritedValue = at(document.source_inherited, field.path)
      ?? (baseLimit ? at(document.source_effective, baseLimit) : undefined);
    if (inheritedValue !== undefined) inherited = inheritedValue;
    return { defaultValue: inherited, userRemoteValue: local, userRemote: { value: local },
      value: local !== undefined ? local : baseLimit && effective === undefined ? inherited : effective,
      default: { value: inherited } };
  }
  edit(key: string, value: unknown, language?: string): void {
    if (language) throw new Error(t('settings.editor.noLanguageOverride'));
    const field = this.fields.get(key);
    if (!field) throw new Error(t('settings.editor.fieldOutsideSchema'));
    if (!this.document.writable) throw new Error(t('settings.editor.currentSourceReadOnly'));
    if (field.schema.writeOnly === true) throw new Error(t('settings.editor.useProtectedSecretInput'));
    this.editPath(field.path, value);
  }
  readDraft(): Record<string, unknown> {
    const errors: ParseError[] = [], payload: unknown = parse(this.model.textEditorModel!.getValue(), errors);
    if (errors.length || !payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error(t('settings.editor.invalidDraftForForm'));
    return payload as Record<string, unknown>;
  }
  /** 实体表单与原设置控件只修改同一 JSONC 文本模型，保存继续交原来源 writer。 */
  editPath(path: (string | number)[], value: unknown): void {
    this.editDocumentPaths([{ path: sourceDocumentPath(this.location, path), value }]);
  }
  /** 目录与 profile 同时修改完整来源正文，作为一次可撤销编辑，不创建第二份草稿。 */
  editDocumentPaths(edits: { path: (string | number)[]; value: unknown }[]): void {
    if (!this.document.writable) throw new Error(t('settings.editor.currentSourceReadOnly'));
    this.readDraft();
    const text = this.model.textEditorModel!;
    let source = text.getValue();
    const options = { insertSpaces: true, tabSize: 2, eol: source.includes('\r\n') ? '\r\n' : '\n' };
    for (const edit of edits) source = applyEdits(source, setProperty(source, edit.path, edit.value, options));
    this.applyDocumentDraft(source);
  }
  applyDocumentDraft(jsonc: string): void {
    if (!this.document.writable) throw new Error(t('settings.editor.currentSourceReadOnly'));
    const text = this.model.textEditorModel!;
    text.pushStackElement();
    text.pushEditOperations(null, [{ range: text.getFullModelRange(), text: jsonc }], () => null);
    text.pushStackElement();
  }
  private buildFields(): void {
    this.fields.clear();
    this.groups.length = 0;
    const schema = this.document.json_schema;
    if (!schema) throw new Error(t('settings.editor.schemaMissing'));
    const businessSchema = at(schema, ['$defs', this.location.workspace_id ? 'workspacePayload' : 'gatewayPayload']);
    if (!businessSchema) throw new Error(t('settings.editor.schemaMissing'));
    const root = object(businessSchema);
    const visit = (schema: Schema, path: string[], fields: ISetting[], schemaRoot: Schema, groupTitle?: string) => {
      // Gateway 通道账号由通道页按账号身份和凭据合同编辑。
      if (!this.location.workspace_id && path.length === 8 && path.slice(0, 3).join('.') === 'plugins.configuration.values'
        && path.slice(5).join('.') === 'channels.accounts.entries') return;
      // 代理作为整体由「网络」页编辑。
      if (path.length === 2 && ((path[0] === 'network' && path[1] === 'proxy')
        || (path[0] === 'tooling' && path[1] === 'network'))) return;
      if (typeof schema.$ref === 'string' && schema.$ref.startsWith('#/')) schema = { ...object(at(schemaRoot, schema.$ref.slice(2).split('/').map(part => part.replace(/~1/g, '/').replace(/~0/g, '~')))), ...schema };
      const properties = object(schema.properties);
      if (schema.writeOnly !== true && Object.keys(properties).length) {
        for (const [name, child] of Object.entries(properties)) visit(object(child), [...path, name], fields, schemaRoot, path[0] === 'logging' && path[3] === 'by_task_type' && typeof schema.title === 'string' ? schema.title : groupTitle);
        return;
      }
      if (!path.length || schema.const !== undefined) return;
      // 点分键只作原设置树身份；保留真实 JSON 路径，避免包 ID 中的点与层级碰撞。
      const key = path.map(part => encodeURIComponent(part).replaceAll('.', '%2E')).join('.'), secret = schema.writeOnly === true;
      const message = fieldMessages[key];
      const title = message ? t(message) : typeof schema.title === 'string' ? schema.title : path.at(-1);
      const description = message ? t(message + '.description') : typeof schema.description === 'string' ? schema.description : '';
      const descriptions = [description, ...(secret ? [t('settings.editor.secretInputDescription')] : [])];
      const basePath = requestLogBaseLimit(path);
      const currentDescription = () => {
        if (!basePath) return descriptions;
        const document = this.document;
        if (!('active_origins' in document)) return descriptions;
        const activePath = at(document.effective, path) === undefined ? basePath : path;
        const source = document.active_origins.find(origin => origin.path === '/' + activePath.join('/'));
        const value = at(document.effective, activePath);
        return [...descriptions, t('settings.logging.activeLimit', value === undefined ? t('plugins.none') : String(value),
          source?.source_key ?? t('plugins.none'), document.active_revision ?? t('plugins.none'))];
      };
      const setting: ISetting = { key, title: groupTitle && title ? `${groupTitle} · ${title}` : title, value: schema.default,
        // 原来源事件重新渲染字段时，读取最新的活动值和来源。
        get description() { return currentDescription(); },
        validator: basePath ? createValidator(schema) : undefined,
        descriptionRanges: [], range: nullRange, keyRange: nullRange, valueRange: nullRange, overrides: [], scope: ConfigurationScope.MACHINE,
        type: secret ? undefined : schema.type as string | string[] | undefined, enum: schema.enum as string[] | undefined,
        enumItemLabels: Array.isArray(schema.enumItemLabels) ? schema.enumItemLabels as string[] : undefined,
        enumDescriptions: Array.isArray(schema.enumDescriptions) ? schema.enumDescriptions as string[] : undefined,
        arrayItemType: typeof object(schema.items).type === 'string' ? object(schema.items).type as string : undefined };
      this.fields.set(key, { path, schema }); fields.push(setting);
    };
    for (const [name, candidate] of Object.entries(object(root.properties))) {
      if (['$schema', 'config_version'].includes(name)) continue;
      // 专用表单按业务约束整体编辑，避免在搜索结果中拆开来源与连接。
      if (this.location.workspace_id ? name === 'llm' : name === 'user_data') continue;
      const settings: ISetting[] = []; visit(object(candidate), [name], settings, schema);
      if (settings.length) this.groups.push({ id: name,
        title: settingsGroupLabel(name),
        sections: [{ settings }], range: nullRange, titleRange: nullRange });
    }
    const bindings = at(this.document.source_effective, ['plugins', 'runtime', 'entries']);
    const schemas = [...this.schemas?.plugins ?? []].sort((a, b) => comparePluginVersionsNewestFirst(a.package_version, b.package_version));
    const projected = new Set<string>();
    for (const plugin of schemas) {
      const id = `${plugin.package_id}/${plugin.plugin_id}`;
      const binding = Array.isArray(bindings) ? bindings.find(item => item?.package_id === plugin.package_id && item?.plugin_id === plugin.plugin_id) : undefined;
      if (projected.has(id) || binding && binding.package_version !== plugin.package_version) continue;
      if (!plugin.configuration_schema) throw new Error(t('settings.editor.manifestSchemaMissing'));
      const settings: ISetting[] = [];
      visit(plugin.configuration_schema, ['plugins', 'configuration', 'values', plugin.package_id, plugin.plugin_id], settings, plugin.configuration_schema);
      projected.add(id);
      if (!settings.length) continue;
      const extensionInfo = { id, displayName: plugin.name };
      for (const setting of settings) setting.extensionInfo = extensionInfo;
      this.groups.push({ id, title: plugin.name, sections: [{ settings }], range: nullRange, titleRange: nullRange, extensionInfo });
    }
  }
}


export async function prepareSettingsPane(parent: IInstantiationService, location: TargetSettingsLocation,
  document: SourceDocument | undefined, lifetime: DisposableStore, token: CancellationToken): Promise<IInstantiationService> {
  if (token.isCancellationRequested) throw new CancellationError();
  const { gatewayId: entry } = await workspaceContext.ensureReady();
  if (token.isCancellationRequested) throw new CancellationError();
  const controller = new AbortController(), cancel = token.onCancellationRequested(() => controller.abort(new CancellationError()));
  const invalidate = () => controller.abort(new CancellationError());
  const auth = onGatewayTokenInvalidated(0, invalidate), context = workspaceContext.subscribe(() => { if (workspaceContext.getSnapshot().gatewayId !== entry) invalidate(); });
  try {
    const files = parent.invokeFunction(accessor => accessor.get(IFileService));
    const owner = new ConfigurationSourceOwner(location);
    const loaded = document ?? await owner.read(location.source_key, undefined, controller.signal);
    controller.signal.throwIfAborted();
    const resource = configSourceFiles(files).prepareEditor(location, location.source_key, loaded);
    const reference = await parent.invokeFunction(accessor => accessor.get(ITextModelService)).createModelReference(resource);
    lifetime.add(reference);
    controller.signal.throwIfAborted();
    const textFiles = parent.invokeFunction(accessor => accessor.get(ITextFileService)).files;
    const model = textFiles.get(resource);
    if (!model) throw new Error(t('settings.editor.textModelMissing'));
    const notifications = parent.invokeFunction(accessor => accessor.get(INotificationService));
    const initial = Promise.withResolvers<void>();
    let source: SourceSettings | undefined, schemas: PluginConfigurationSchemasDTO | undefined;
    const subscription = lifetime.add(new MutableDisposable<IDisposable>());
    const observe = () => configSourceFiles(files).observeConfigurationSchemas(resource, owner, {
      next: value => { schemas = value; source?.replaceSchemas(value); initial.resolve(); },
      error: error => { if (source) { source.replaceSchemas(undefined); notifications.error(error); } else initial.reject(error); },
    });
    subscription.value = observe();
    const aborted = () => { subscription.dispose(); initial.reject(new CancellationError()); };
    controller.signal.addEventListener('abort', aborted, { once: true });
    try {
      await initial.promise;
      controller.signal.throwIfAborted();
      source = lifetime.add(new SourceSettings(location, model, files, schemas, textFiles));
      // 原生 Pane 隐藏后释放长连接；恢复时沿同一 owner 取得完整声明快照。
      source.bindSchemaObservation(subscription, observe);
    } finally { controller.signal.removeEventListener('abort', aborted); }
    lifetime.add({ dispose: onGatewayTokenInvalidated(0, () => source?.invalidateSchemas()) });
    return parent.createChild(new ServiceCollection([ITargetSettingsContext, { _serviceBrand: undefined, target: source }]), lifetime);
  } finally { auth(); context(); cancel.dispose(); controller.abort(); }
}
