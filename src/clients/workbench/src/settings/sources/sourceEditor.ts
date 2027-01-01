import { RunOnceScheduler } from '../../../upstream/src/vs/base/common/async.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { VSBuffer } from '../../../upstream/src/vs/base/common/buffer.js';
import { Emitter, Event } from '../../../upstream/src/vs/base/common/event.js';
import { getErrorMessage } from '../../../upstream/src/vs/base/common/errors.js';
import { Disposable, DisposableStore, type IDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { parse, parseTree, findNodeAtLocation } from '../../../upstream/src/vs/base/common/json.js';
import { dirname, resolvePath } from '../../../upstream/src/vs/base/common/resources.js';
import { URI } from '../../../upstream/src/vs/base/common/uri.js';
import { IModelService } from '../../../upstream/src/vs/editor/common/services/model.js';
import type { ITextModel } from '../../../upstream/src/vs/editor/common/model.js';
import { IMarkerService, MarkerSeverity, type IMarkerData } from '../../../upstream/src/vs/platform/markers/common/markers.js';
import { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IFileService, FilePermission, FileType, FileChangeType, FileSystemProviderCapabilities, FileSystemProviderErrorCode, createFileSystemProviderError,
  type IFileChange, type IFileSystemProviderWithFileReadWriteCapability, type IFileWriteOptions, type IStat } from '../../../upstream/src/vs/platform/files/common/files.js';
import { IStorageService, StorageScope, StorageTarget } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import { ILabelService } from '../../../upstream/src/vs/platform/label/common/label.js';
import { INotificationService, Severity, type INotificationHandle } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { COMPARE_WITH_SAVED_COMMAND_ID } from '../../../upstream/src/vs/workbench/contrib/files/browser/fileConstants.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../../upstream/src/vs/workbench/common/contributions.js';
import { ITextFileService, TextFileEditorModelState } from '../../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { IFilesConfigurationService } from '../../../upstream/src/vs/workbench/services/filesConfiguration/common/filesConfigurationService.js';
import { onConnectionInvalidated } from '../../../../web/src/api/gateway/connectionDirectory.js';
import { HttpRequestError, isDefinitiveHttpRejection } from '../../../../web/src/api/http.js';
import type { GatewayRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { PluginConfigurationSchemasDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { ConfigDefinitionSyncRequest } from '@backyard/protocol/json/workspace/v2/public';
import { ConfigurationSourceOwner, sourceBaseline, sourceStatus, sourceFailure, type SourceDocument, type SourceBaseline } from './sourceOwner.js';
import { equals } from '../../../upstream/src/vs/base/common/objects.js';
import { mergeSourceDraft } from './sourceMerge.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';

export const configSourceScheme = 'backyard-config-source';
const validationMarkerOwner = 'backyard.configSourceValidation';

/** 编辑器身份，不是业务资源 grammar；规范来源 URI 仍只取 owner 的 sources 回执。 */
export function configSourceEditorUri(target: GatewayRequestTarget, sourceKey: string): URI {
  return URI.from({ scheme: configSourceScheme, authority: target.gateway_id,
    path: '/' + [target.workspace_id ? 'workspace' : 'gateway', target.workspace_id ?? '-', sourceKey + '.jsonc'].join('/') });
}

export function sourceLocation(resource: URI): { target: GatewayRequestTarget; sourceKey: string } {
  const parts = resource.path.slice(1).split('/');
  if (resource.scheme !== configSourceScheme || !resource.authority || resource.query || resource.fragment || parts.length !== 3
    || !['gateway', 'workspace'].includes(parts[0]) || !parts[1] || !parts[2].endsWith('.jsonc') || parts[2] === '.jsonc'
    || parts[0] === 'gateway' && parts[1] !== '-') throw new Error(t('settings.editor.editorIdentityMissing'));
  return { target: { gateway_id: resource.authority, ...(parts[0] === 'workspace' ? { workspace_id: parts[1] } : {}) }, sourceKey: parts[2].slice(0, -6) };
}

export interface ConfigSourceBackup { baseline?: SourceBaseline }
interface SourceSubmission { key: string; gatewayConnectionId?: string }
interface SchemaObserver { next: (schemas: PluginConfigurationSchemasDTO) => void; error: (error: Error) => void }
interface SchemaStream {
  route?: string; abort: AbortController; observers: Set<SchemaObserver>;
  current?: PluginConfigurationSchemasDTO; failure?: Error;
}
interface SourceEdit extends ConfigSourceBackup {
  owner: ConfigurationSourceOwner;
  sourceKey: string;
  baseJsonc?: string;
  submission?: SourceSubmission;
  saving?: boolean;
  document?: SourceDocument;
  schemaResource?: URI;
  initial?: SourceDocument;
  loading?: Promise<SourceDocument>;
  schemaStreams?: Set<SchemaStream>;
  modifiedAt?: number;
  observation?: { abort: AbortController; users: number; refresh: RunOnceScheduler };
}

/** 只适配原文本文件生命周期；正文、预检、CAS 和提交事实全部由原配置 owner 提供。 */
class ConfigurationSourceFiles extends Disposable implements IFileSystemProviderWithFileReadWriteCapability {
  readonly capabilities = FileSystemProviderCapabilities.FileReadWrite | FileSystemProviderCapabilities.PathCaseSensitive;
  readonly onDidChangeCapabilities = Event.None;
  private readonly fileChanges = this._register(new Emitter<readonly IFileChange[]>());
  readonly onDidChangeFile = this.fileChanges.event;
  private readonly edits = new Map<string, SourceEdit>();
  private readonly changed = this._register(new Emitter<URI>());
  readonly onDidChangeSource = this.changed.event;
  constructor(private readonly dialogs: IDialogService, private readonly notifications: INotificationService,
    private readonly storage: IStorageService, private readonly models: IModelService, private readonly markers: IMarkerService,
    private readonly commands: ICommandService) { super(); }

  private submissionStorageKey(resource: URI): string { return 'backyard.configurationSource.submission:' + resource.toString(); }
  /** 只保存原提交的查询身份；不保存请求正文、密码或客户端秘密摘要。 */
  private async setSubmission(resource: URI, edit: SourceEdit, submission?: SourceSubmission): Promise<void> {
    edit.submission = submission;
    this.storage.store(this.submissionStorageKey(resource), submission, StorageScope.WORKSPACE, StorageTarget.MACHINE);
    this.changed.fire(resource);
    await this.storage.flush();
  }
  isSaving(resource: URI): boolean { return !!this.edit(resource).saving; }
  pendingSubmission(resource: URI): string | undefined { return this.edit(resource).submission?.key; }
  /** 草稿的文件和层版本保持冻结。继承配置变化时，仅本次请求采用已观察到的新版 active。 */
  private draftBaseline(edit: SourceEdit, document = edit.document): SourceBaseline {
    const { baseline } = edit;
    if (!baseline) throw new Error(t('settings.editor.restoredBaselineMissing'));
    if (!document?.writable || edit.submission || baseline.base_file_digest !== document.file_digest
      || baseline.base_layer_revision !== document.layer_revision || baseline.base_layer_digest !== document.layer_digest
      || document.active_revision == null || baseline.expected_active_revision == null
      || document.active_revision <= baseline.expected_active_revision) return baseline;
    return sourceBaseline(document);
  }
  async inspectPlanModels(resource: URI, planId: string, jsonc: string | undefined, signal?: AbortSignal) {
    const edit = this.edit(resource);
    const intent = jsonc === undefined ? undefined : edit.owner.intent(edit.sourceKey, jsonc, this.draftBaseline(edit));
    return edit.owner.inspectPlanModels(edit.sourceKey, planId, intent, signal);
  }
  prepareDefinitionCopy(resource: URI, jsonc: string, providerId: string, modelId: string | undefined, name: string, signal: AbortSignal) {
    const edit = this.edit(resource);
    return edit.owner.prepareDefinitionCopy(edit.owner.intent(edit.sourceKey, jsonc, this.draftBaseline(edit)), providerId, modelId, name, signal);
  }
  previewDefinitionSync(resource: URI, jsonc: string, definitions: ConfigDefinitionSyncRequest['definitions'], signal: AbortSignal) {
    const edit = this.edit(resource);
    return edit.owner.previewDefinitionSync(edit.owner.intent(edit.sourceKey, jsonc, this.draftBaseline(edit)), definitions, signal);
  }
  private checkDraft(resource: URI, edit: SourceEdit, owner: ConfigurationSourceOwner, baseline: SourceBaseline | undefined,
    model: ITextModel | null, version: number | undefined): void {
    if (edit.owner !== owner || this.edits.get(resource.toString()) !== edit) throw new Error(t('settings.editor.sourceTargetChanged'));
    if (edit.baseline !== baseline || model !== this.models.getModel(resource) || version !== model?.getVersionId()) {
      throw new Error(t('settings.editor.draftChanged'));
    }
  }
  async preflight(resource: URI, jsonc: string, signal?: AbortSignal, modelRef?: { provider_id: string; model_id?: string }) {
    const edit = this.edit(resource);
    const model = this.models.getModel(resource), version = model?.getVersionId();
    const { owner, baseline } = edit;
    const route = new AbortController();
    const release = onConnectionInvalidated(0, owner.target, () => route.abort(new Error(t('settings.editor.sourceTargetChanged'))));
    const active = signal ? AbortSignal.any([signal, route.signal]) : route.signal;
    try {
      active.throwIfAborted();
      const result = await owner.preflight(owner.intent(edit.sourceKey, jsonc, this.draftBaseline(edit)), active, modelRef);
      active.throwIfAborted();
      this.checkDraft(resource, edit, owner, baseline, model, version);
      this.clearValidation(resource);
      return result;
    } catch (error) {
      if (!active.aborted && edit.owner === owner) this.showValidation(resource, jsonc, model, version, error);
      throw error;
    } finally { release(); }
  }

  clearValidation(resource: URI): void { this.markers.remove(validationMarkerOwner, [resource]); }
  private showValidation(resource: URI, jsonc: string, model: ITextModel | null, version: number | undefined, error: unknown): void {
    // URI 相同不足以证明诊断仍有效；数组重排或任何草稿修改都必须使旧位置失效。
    if (!model || model !== this.models.getModel(resource) || version !== model.getVersionId()
      || jsonc !== model.getValue() || !(error instanceof HttpRequestError)) return;
    const detail = error.detail;
    if (!detail || typeof detail !== 'object' || !('details' in detail)) return;
    const details = detail.details;
    if (!details || typeof details !== 'object' || !('source_uri' in details) || !('issues' in details) || !Array.isArray(details.issues)) return;
    const edit = this.edit(resource);
    const source = edit.document?.nodes.find(node => node.source_key === edit.sourceKey)?.source_uri;
    if (!source || details.source_uri !== source) return;
    const root = parseTree(jsonc);
    const markers: IMarkerData[] = [];
    for (const issue of details.issues) {
      if (!issue || typeof issue !== 'object' || issue.path_exact !== true || !Array.isArray(issue.path)
        || !issue.path.every((part: unknown) => typeof part === 'string' || typeof part === 'number' && Number.isSafeInteger(part) && part >= 0)
        || typeof issue.message !== 'string') continue;
      const node = findNodeAtLocation(root, issue.path);
      if (!node) continue; // union 分支或缺失成员不能猜成另一个字段。
      const start = model.getPositionAt(node.offset), end = model.getPositionAt(node.offset + node.length);
      markers.push({ severity: MarkerSeverity.Error, message: issue.message, code: typeof issue.code === 'string' ? issue.code : undefined,
        source: 'Backyard', modelVersionId: version, startLineNumber: start.lineNumber, startColumn: start.column,
        endLineNumber: end.lineNumber, endColumn: end.column });
    }
    this.markers.changeOne(validationMarkerOwner, resource, markers);
  }


  private edit(resource: URI): SourceEdit {
    const key = resource.toString();
    let edit = this.edits.get(key);
    if (!edit) {
      const location = sourceLocation(resource);
      edit = { owner: new ConfigurationSourceOwner(location.target), sourceKey: location.sourceKey,
        submission: this.storage.getObject<SourceSubmission>(this.submissionStorageKey(resource), StorageScope.WORKSPACE) };
      this.edits.set(key, edit);
    }
    return edit;
  }
  prepareEditor(target: GatewayRequestTarget, sourceKey: string, document: SourceDocument): URI {
    const resource = configSourceEditorUri(target, sourceKey), edit = this.edit(resource);
    // 显式重选只切换后续传输，保留当前草稿、CAS 和原提交身份。
    if (edit.owner.target.gateway_connection_id !== target.gateway_connection_id) {
      edit.owner = new ConfigurationSourceOwner(target);
      if (edit.observation) {
        edit.observation.abort.abort();
        edit.observation.refresh.dispose();
        edit.observation = this.observeSource(resource, edit, edit.observation.users);
        edit.observation.refresh.schedule();
      }
    }
    if (!edit.document) {
      edit.initial = document;
      this.update(resource, edit, document);
    } else if (edit.document.file_digest === document.file_digest
      && (document.active_revision ?? 0) > (edit.document.active_revision ?? 0)) {
      // 切回已打开的来源时，目录回读可能比事件更早到达。保留文本模型和撤销历史。
      if (edit.initial) edit.initial = document;
      this.update(resource, edit, document);
    }
    return resource;
  }
  currentTarget(resource: URI): GatewayRequestTarget { return this.edit(resource).owner.target; }
  currentDocument(resource: URI): SourceDocument {
    const document = this.edit(resource).document;
    if (!document) throw new Error(t('settings.editor.sourceNotRead'));
    return document;
  }
  observeDraftVersion(model: ITextModel, commands: ICommandService): IDisposable {
    const lifetime = new DisposableStore();
    let warnedVersion: number | undefined, notification: INotificationHandle | undefined;
    const check = lifetime.add(new RunOnceScheduler(() => {
      const edit = this.edits.get(model.uri.toString());
      if (!edit?.document) return;
      const expected: unknown = edit.document.json_schema?.properties?.config_version?.const;
      const actual: unknown = findNodeAtLocation(parseTree(model.getValue()), ['config_version'])?.value;
      if (actual === expected) { notification?.close(); notification = undefined; return; }
      if (typeof expected !== 'number' || typeof actual !== 'number' || warnedVersion === expected) return;
      warnedVersion = expected;
      notification?.close();
      notification = this.notifications.prompt(Severity.Warning, t('settings.editor.draftVersionMismatch', edit.sourceKey, actual, expected), [{
        label: t('settings.editor.compareWithSaved'),
        run: () => commands.executeCommand(COMPARE_WITH_SAVED_COMMAND_ID, model.uri),
      }]);
    }, 300));
    lifetime.add(model.onDidChangeContent(() => check.schedule()));
    lifetime.add(this.onDidChangeSource(resource => { if (resource.toString() === model.uri.toString()) check.schedule(); }));
    lifetime.add({ dispose: () => notification?.close() });
    // 等待原模型完成草稿恢复；只读当前 schema，不新增请求或转换草稿。
    check.schedule(0);
    return lifetime;
  }
  private acceptBaseline(edit: SourceEdit, document: SourceDocument): void {
    edit.baseline = sourceBaseline(document);
    edit.baseJsonc = document.jsonc;
  }
  acceptResolvedBaseline(resource: URI): void {
    if (this.schemaDocument(resource)) return;
    this.acceptBaseline(this.edit(resource), this.currentDocument(resource));
  }
  observeConfigurationSchemas(resource: URI, owner: ConfigurationSourceOwner, observer: SchemaObserver): IDisposable {
    const edit = this.edit(resource);
    const streams = edit.schemaStreams ??= new Set<SchemaStream>();
    let stream = [...streams].find(item => item.route === owner.target.gateway_connection_id);
    if (!stream) {
      stream = { route: owner.target.gateway_connection_id, abort: new AbortController(), observers: new Set() };
      streams.add(stream);
      const active = stream;
      void owner.watchConfigurationSchemas(active.abort.signal, schemas => {
        if (active.abort.signal.aborted) return;
        active.current = schemas;
        for (const listener of active.observers) listener.next(schemas);
      }).catch(error => {
        if (active.abort.signal.aborted) return;
        active.current = undefined;
        active.failure = new Error(getErrorMessage(error), { cause: error });
        for (const listener of active.observers) listener.error(active.failure);
      });
    }
    stream.observers.add(observer);
    if (stream.current) observer.next(stream.current);
    if (stream.failure) observer.error(stream.failure);
    const active = stream;
    return { dispose: () => {
      active.observers.delete(observer);
      if (!active.observers.size) { active.abort.abort(); streams.delete(active); }
    } };
  }
  release(resource: URI): void {
    const key = resource.toString();
    for (const stream of this.edits.get(key)?.schemaStreams ?? []) stream.abort.abort();
    const observation = this.edits.get(key)?.observation;
    observation?.abort.abort(); observation?.refresh.dispose();
    this.edits.delete(key);
    this.clearValidation(resource);
  }
  override dispose(): void {
    for (const key of this.edits.keys()) this.release(URI.parse(key));
    super.dispose();
  }
  backup(resource: URI): ConfigSourceBackup {
    const edit = this.edits.get(resource.toString());
    return { baseline: edit?.baseline };
  }
  async restore(resource: URI, backup: ConfigSourceBackup | undefined): Promise<void> {
    const edit = this.edit(resource);
    edit.baseline = backup?.baseline;
    // 原文本备份只恢复草稿和 CAS；先取得来源声明，再创建模型供相对 schema 与表单消费。
    const document = await this.document(resource);
    edit.baseJsonc = edit.baseline && edit.baseline.base_file_digest === document.file_digest ? document.jsonc : undefined;
  }
  private update(resource: URI, edit: SourceEdit, document: SourceDocument): SourceDocument {
    if (edit.document?.file_digest !== document.file_digest) edit.modifiedAt = Math.max(Date.now(), (edit.modifiedAt ?? 0) + 1);
    edit.document = document;
    this.changed.fire(resource);
    const value: unknown = parse(document.jsonc);
    const schema = value && typeof value === 'object' && '$schema' in value ? value.$schema : undefined;
    // 相对 schema 仅为同一文档的 UI 投影，正文直接取 owner 回执，不能当另一来源反复请求。
    edit.schemaResource = typeof schema === 'string' && !/^[a-z][a-z0-9+.-]*:/i.test(schema) ? resolvePath(dirname(resource), schema) : undefined;
    return document;
  }
  private schemaDocument(resource: URI): SourceDocument | undefined {
    const entry = [...this.edits].find(([, edit]) => edit.schemaResource?.toString() === resource.toString());
    if (!entry) return undefined;
    return this.edit(URI.parse(entry[0])).document;
  }
  private async document(resource: URI): Promise<SourceDocument> {
    const edit = this.edit(resource);
    if (edit.document) return edit.document;
    const owner = edit.owner;
    edit.loading ??= owner.read(edit.sourceKey).then(document => {
      return this.update(resource, edit, document);
    }).finally(() => { edit.loading = undefined; });
    return edit.loading;
  }
  async stat(resource: URI): Promise<IStat> {
    const schema = this.schemaDocument(resource);
    if (schema) return { type: FileType.File, ctime: 0, mtime: 0, size: VSBuffer.fromString(JSON.stringify(schema.json_schema)).byteLength, permissions: FilePermission.Readonly };
    const document = await this.document(resource);
    // 文件元数据只服务原文本模型；并发写入始终由来源的三个 CAS 基线决定，不另算 hash。
    return { type: FileType.File, ctime: 0, mtime: this.edit(resource).modifiedAt ?? 0, size: VSBuffer.fromString(document.jsonc).byteLength,
      permissions: document.writable ? undefined : FilePermission.Readonly };
  }
  async readFile(resource: URI): Promise<Uint8Array> {
    const schema = this.schemaDocument(resource);
    if (schema) return VSBuffer.fromString(JSON.stringify(schema.json_schema)).buffer;
    const edit = this.edit(resource), owner = edit.owner;
    const document = edit.submission ? await this.query(resource) : edit.initial ?? await owner.read(edit.sourceKey);
    edit.initial = undefined;
    this.update(resource, edit, document);
    // 比较已保存版本也会读文件；只有文本模型真正接受来源时才更新已有草稿的基线。
    if (!this.models.getModel(resource)) this.acceptBaseline(edit, document);
    return VSBuffer.fromString(document.jsonc).buffer;
  }
  async query(resource: URI, { acknowledge = false } = {}): Promise<SourceDocument> {
    const edit = this.edit(resource);
    const submission = edit.submission, key = submission?.key;
    const owner = submission ? new ConfigurationSourceOwner({ ...edit.owner.target, gateway_connection_id: submission.gatewayConnectionId }) : edit.owner;
    const document = await owner.read(edit.sourceKey, key);
    this.update(resource, edit, document);
    // 查不到回执仍是未知，不能因重开编辑器便换键提交。
    if (key && document.edit && (document.edit.source_saved || ['rejected', 'discarded', 'conflict'].includes(document.edit.state))) {
      await this.setSubmission(resource, edit);
      if (!document.edit.source_saved) {
        this.notifications.error(t('settings.editor.originalNotSaved'));
      } else if (document.edit.file_digest !== document.file_digest) {
        this.notifications.warn(t('settings.editor.savedThenChanged'));
      } else {
        this.reportSavedSource(document, { acknowledge });
      }
    }
    return document;
  }
  private reportSavedSource(document: SourceDocument, { unchanged = false, acknowledge = false } = {}): void {
    const state = document.edit?.state;
    if (state === 'candidate_validated' || state === 'applying') {
      this.notifications.info(t('settings.editor.savedAwaitingApplication'));
    } else if (!document.edit?.layer_imported) {
      this.notifications.error(sourceFailure(document));
      return;
    } else if (state === 'pending_restart') this.notifications.warn(t('settings.editor.savedPendingRestart'));
    else if (state && ['rejected', 'discarded', 'conflict', 'recovery_required'].includes(state)) {
      this.notifications.error(new Error(t('settings.editor.savedNotApplied'), { cause: new Error(sourceStatus(document)) }));
    } else if (state === 'active' && unchanged) this.notifications.info(t('settings.editor.savedEffectiveUnchanged'));
    else if (acknowledge) this.notifications.info(t('settings.editor.originalSaveConfirmed'));
    // 历史工作区尚未上报或正在应用不是失败；只提示收到实际未能应用的回执。
    if ('fanout' in document && document.fanout?.workspaces.some(item =>
      item.status === 'conflict' || item.status === 'failed' || item.result === 'restart_required')) {
      this.notifications.warn(t('settings.editor.savedPartialApplication'));
    }
  }
  async writeFile(resource: URI, content: Uint8Array, options: IFileWriteOptions): Promise<void> {
    if (this.schemaDocument(resource)) throw createFileSystemProviderError(t('settings.editor.schemaReadOnly'), FileSystemProviderErrorCode.NoPermissions);
    if (options.append || options.atomic) throw new Error(t('settings.editor.appendUnsupported'));
    await this.saveSource(resource, VSBuffer.wrap(content).toString());
  }
  private async reconcileDraft(resource: URI, edit: SourceEdit, draft: string, latest: SourceDocument): Promise<string> {
    const original = edit.baseline!.base_file_digest;
    if (!latest.writable || (original && !latest.file_digest)) throw new Error(t('settings.editor.sourceUnavailable'));
    if (original === latest.file_digest) return draft;
    const merge = edit.baseJsonc !== undefined ? mergeSourceDraft(edit.baseJsonc, draft, latest.jsonc) : undefined;
    let keepMine = true;
    if (merge?.conflicts.length) {
      const { result } = await this.dialogs.prompt({
        type: 'warning', message: t('settings.editor.overlappingChanges'),
        detail: t('settings.editor.overlappingDetail', merge.conflicts.join('\n')),
        buttons: [
          { label: t('settings.editor.keepMine'), run: () => 'mine' },
          { label: t('settings.editor.useTheirs'), run: () => 'latest' },
          { label: t('settings.editor.compareWithSaved'), run: () => 'compare' },
        ], cancelButton: true,
      });
      if (result === 'compare') await this.commands.executeCommand(COMPARE_WITH_SAVED_COMMAND_ID, resource);
      if (result !== 'mine' && result !== 'latest') throw new Error(t('settings.editor.mergeCancelled'));
      keepMine = result === 'mine';
    }
    const merged = merge?.resolve(keepMine);
    if (merged === undefined) throw new Error(t('settings.editor.manualMerge'));
    return merged;
  }
  private async saveSource(resource: URI, jsonc: string): Promise<void> {
    // 每次操作捕获原路由；显式重选连接只影响后续操作，资源目标始终来自 URI。
    const edit = this.edit(resource), owner = edit.owner;
    const model = this.models.getModel(resource), version = model?.getVersionId();
    if (edit.saving) throw new Error(t('configuration.entities.saveInProgress'));
    const route = new AbortController();
    const release = onConnectionInvalidated(0, owner.target, () => route.abort(new Error(t('settings.editor.sourceTargetChanged'))));
    edit.saving = true;
    try {
      this.changed.fire(resource);
      if (edit.submission) {
        const original = await this.query(resource);
        if (edit.submission) throw new Error(t('settings.editor.originalSaveUnknown', edit.submission.key));
        // 查询只确认旧提交；当前草稿仍须显式重读／重新预检，不能被当作已经保存。
        if (original.edit?.source_saved) throw new Error(t('settings.editor.savedDraftNeedsReview'));
      }
      let document = edit.document;
      if (!document) {
        document = await owner.read(edit.sourceKey);
        edit.document = document;
      }
      if (!document.writable) throw createFileSystemProviderError(t('settings.editor.selectedReadOnly'), FileSystemProviderErrorCode.NoPermissions);
      const baseline = edit.baseline;
      const submitted = this.draftBaseline(edit);
      let intent = owner.intent(edit.sourceKey, jsonc, submitted);
      const checkDraft = () => {
        route.signal.throwIfAborted();
        this.checkDraft(resource, edit, owner, baseline, model, version);
      };
      let writing = false;
      let unchanged = false;
      let saved: SourceDocument;
      try {
        checkDraft();
        // 只在写入前重做一次预检。PUT 一旦发出就只能按原提交身份对账。
        let preflight;
        try {
          preflight = await owner.preflight(intent, route.signal);
        } catch (error) {
          if (!(error instanceof HttpRequestError) || error.status !== 409) throw error;
          checkDraft();
          const latest = await owner.read(edit.sourceKey, undefined, route.signal);
          checkDraft();
          const current = submitted.base_file_digest === latest.file_digest
            ? this.draftBaseline(edit, latest) : sourceBaseline(latest);
          if (equals(current, submitted) || current === baseline) throw error;
          const merged = await this.reconcileDraft(resource, edit, jsonc, latest);
          checkDraft();
          intent = owner.intent(edit.sourceKey, merged, current);
          preflight = await owner.preflight(intent, route.signal);
        }
        checkDraft();
        unchanged = preflight.changed_paths.length === 0;
        await this.setSubmission(resource, edit, { key: intent.idempotency_key, gatewayConnectionId: owner.target.gateway_connection_id });
        checkDraft();
        writing = true;
        saved = await owner.save(intent);
      } catch (error) {
        if (!writing) {
          if (this.edits.get(resource.toString()) === edit && this.pendingSubmission(resource) === intent.idempotency_key) {
            await this.setSubmission(resource, edit);
          }
          checkDraft();
        }
        this.showValidation(resource, intent.jsonc, model, version, error);
        // PUT 的网络或服务端错误可能已经提交；只沿原键查询，后续保存也不能换键重放。
        const uncertain = writing && !isDefinitiveHttpRejection(error);
        if (writing && !uncertain) await this.setSubmission(resource, edit);
        const latest = await owner.read(edit.sourceKey, writing ? intent.idempotency_key : undefined).catch(readError => {
          throw new AggregateError([error, readError], uncertain ? t('settings.editor.unknownAndReadFailed', intent.idempotency_key) : t('settings.editor.changeAndReadFailed'));
        });
        if (!uncertain || !latest.edit) {
          this.update(resource, edit, latest);
          throw new Error(uncertain ? t('settings.editor.unknownNotResubmitted', intent.idempotency_key, getErrorMessage(error))
            : t('settings.editor.changeFailedDraftPreserved', getErrorMessage(error)), { cause: error });
        }
        saved = latest;
      }
      this.update(resource, edit, saved);
      const receipt = saved.edit;
      if (receipt && (receipt.source_saved || ['rejected', 'discarded', 'conflict'].includes(receipt.state))) await this.setSubmission(resource, edit);
      if (!receipt?.source_saved) {
        if (edit.submission) throw new Error(t('settings.editor.originalSaveUnknown', intent.idempotency_key));
        throw new Error(t('settings.editor.originalNotSaved'), { cause: new Error(sourceStatus(saved)) });
      }
      // 文件回读是用户的对照依据，不自动将并发修改采用为当前草稿的基线。
      if (receipt.file_digest !== saved.file_digest) throw new Error(t('settings.editor.savedThenChanged'));
      const sameDraft = model === this.models.getModel(resource) && version === model?.getVersionId();
      if (sameDraft) this.clearValidation(resource);
      // 合并结果尚未进入用户继续编辑的草稿，不能让下次保存误删并发字段。
      if (sameDraft || intent.jsonc === jsonc) this.acceptBaseline(edit, saved);
      this.reportSavedSource(saved, { unchanged });
    } finally { release(); edit.saving = false; this.changed.fire(resource); }
  }
  async rebase(resource: URI): Promise<void> {
    const edit = this.edit(resource);
    if (edit.submission) throw new Error(t('settings.editor.unresolvedNoPreflight'));
    const { owner, baseline } = edit;
    const model = this.models.getModel(resource), version = model?.getVersionId();
    const latest = await owner.read(edit.sourceKey);
    if (!latest.writable || (baseline?.base_file_digest && !latest.file_digest)) throw new Error(t('settings.editor.sourceUnavailable'));
    const accepted = await this.dialogs.confirm({ type: 'warning', message: t('settings.editor.confirmRebase'), primaryButton: t('settings.editor.useLatestBaseline'),
      detail: t('settings.editor.rebaseDetail', sourceStatus(latest)) });
    if (!accepted.confirmed) return;
    this.checkDraft(resource, edit, owner, baseline, model, version);
    if (edit.submission) throw new Error(t('settings.editor.unresolvedNoPreflight'));
    if (edit.saving) throw new Error(t('configuration.entities.saveInProgress'));
    this.acceptBaseline(edit, latest); this.update(resource, edit, latest);
    this.notifications.info(t('settings.editor.rebaseCompleted'));
  }
  private observeSource(resource: URI, edit: SourceEdit, users: number) {
    const abort = new AbortController();
    let reading = false, again = false;
    const refresh = new RunOnceScheduler(() => {
      if (reading) { again = true; return; }
      reading = true;
      const owner = edit.owner;
      void owner.read(edit.sourceKey, undefined, abort.signal, 'refresh').then(document => {
        if (abort.signal.aborted || owner !== edit.owner) return;
        const changed = edit.document?.file_digest !== document.file_digest;
        this.update(resource, edit, document);
        if (changed) this.fileChanges.fire([{ resource, type: FileChangeType.UPDATED }]);
      }).catch(error => { if (!abort.signal.aborted) this.notifications.error(error); }).finally(() => {
        reading = false;
        if (again && !abort.signal.aborted) { again = false; refresh.schedule(); }
      });
    }, 120);
    void edit.owner.watch(abort.signal, () => refresh.schedule()).catch(error => {
      if (!abort.signal.aborted) this.notifications.error(error);
    });
    return { abort, users, refresh };
  }
  watch(resource: URI): IDisposable {
    if (this.schemaDocument(resource)) return Disposable.None;
    const edit = this.edit(resource);
    edit.observation ??= this.observeSource(resource, edit, 0);
    ++edit.observation.users;
    return { dispose: () => {
      const observation = edit.observation;
      if (!observation || --observation.users) return;
      observation.abort.abort(); observation.refresh.dispose();
      edit.observation = undefined;
    } };
  }
  async mkdir(): Promise<void> { throw new Error(t('settings.editor.mkdirUnsupported')); }
  async readdir(): Promise<[string, FileType][]> { throw new Error(t('settings.editor.chooseSourceDirectory')); }
  async delete(): Promise<void> { throw new Error(t('settings.editor.deleteSourceUnsupported')); }
  async rename(): Promise<void> { throw new Error(t('settings.editor.renameUnsupported')); }
}

export function configSourceFiles(files: IFileService): ConfigurationSourceFiles {
  const provider = files.getProvider(configSourceScheme);
  if (!(provider instanceof ConfigurationSourceFiles)) throw new Error(t('settings.editor.editorNotReady'));
  return provider;
}
export function configSourceBackup(files: IFileService, resource: URI): ConfigSourceBackup | undefined {
  return resource.scheme === configSourceScheme ? configSourceFiles(files).backup(resource) : undefined;
}
export async function restoreConfigSourceBackup(files: IFileService, resource: URI, backup?: ConfigSourceBackup): Promise<void> {
  if (resource.scheme === configSourceScheme) await configSourceFiles(files).restore(resource, backup);
}

class ConfigurationSourceEditors extends Disposable {
  constructor(@IFileService files: IFileService, @IDialogService dialogs: IDialogService, @INotificationService notifications: INotificationService,
    @IModelService models: IModelService, @IFilesConfigurationService configuration: IFilesConfigurationService, @IStorageService storage: IStorageService,
    @ITextFileService textFiles: ITextFileService, @ILabelService labels: ILabelService, @IMarkerService markers: IMarkerService,
    @ICommandService commands: ICommandService) {
    super();
    const provider = this._register(new ConfigurationSourceFiles(dialogs, notifications, storage, models, markers, commands));
    this._register(files.registerProvider(configSourceScheme, provider));
    // 显示根与资源身份分离；沿用原标签服务刷新 Tab、悬停和面包屑，不改 URI 或保存归属。
    const labelChanged = this._register(new Emitter<void>());
    this._register({ dispose: workspaceContext.subscribe(() => labelChanged.fire()) });
    for (const path of ['/workspace/${workspaceId}', '/gateway/-']) {
      this._register(labels.registerFormatter({
        home: URI.from({ scheme: configSourceScheme, path }),
        onDidChangeFormatting: labelChanged.event,
        formatting: ({ resource, parameters }) => {
          const snapshot = workspaceContext.getSnapshot();
          const workspace = snapshot.workspaces.find(item => item.gateway_id === resource.authority
            && item.workspace_id === parameters.get('workspaceId'));
          const remote = snapshot.workspaces.flatMap(item => item.remote_gateways).find(item => item.gateway_id === resource.authority);
          const target = resource.authority === snapshot.gatewayId ? t('workbench.managementTarget.local') : remote?.name ?? resource.authority;
          return { label: `${target} / ${workspace?.name ?? parameters.get('workspaceId') ?? t('settings.editor.gatewayConfiguration')}`, separator: '/' };
        },
      }));
    }
    this._register(textFiles.files.onDidResolve(({ model }) => {
      if (model.resource.scheme === configSourceScheme && !model.isDirty()) provider.acceptResolvedBaseline(model.resource);
    }));
    this._register(textFiles.files.onDidSave(({ model }) => {
      if (model.resource.scheme !== configSourceScheme || model.textEditorModel?.getValue() === provider.currentDocument(model.resource).jsonc) return;
      // 秘密占位随服务端数组位置归一；只刷新已经保存且未再编辑的原文本模型。
      void (async () => {
        await model.joinState(TextFileEditorModelState.PENDING_SAVE);
        if (!model.isDirty()) await model.resolve({ forceReadFromFile: true });
      })().catch(error => notifications.error(error));
    }));
    const autoSave = new Map<string, IDisposable>();
    const added = (model: ITextModel) => {
      if (model.uri.scheme !== configSourceScheme) return;
      const lifetime = new DisposableStore();
      lifetime.add(configuration.disableAutoSave(model.uri));
      // 配置 URI 不在原生工作区文件树内，观察随共享文本模型存活。
      lifetime.add(files.watch(model.uri));
      lifetime.add(model.onDidChangeContent(() => provider.clearValidation(model.uri)));
      lifetime.add(provider.observeDraftVersion(model, commands));
      autoSave.set(model.uri.toString(), lifetime);
    };
    this._register(models.onModelAdded(added));
    this._register(models.onModelRemoved(model => {
      if (model.uri.scheme !== configSourceScheme) return;
      autoSave.get(model.uri.toString())?.dispose(); autoSave.delete(model.uri.toString()); provider.release(model.uri);
    }));
    this._register({ dispose: () => { for (const disposable of autoSave.values()) disposable.dispose(); autoSave.clear(); } });
  }
}
registerWorkbenchContribution2('backyard.configurationSourceEditors', ConfigurationSourceEditors, WorkbenchPhase.BlockRestore);
