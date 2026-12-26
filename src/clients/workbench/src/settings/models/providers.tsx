import { t } from '../../../../shared/core/i18n/index.js';
import { ConfigurationEntities } from '../../../../web/src/components/settings/ConfigurationEntities.js';
import { definitionObject, definitionValue, localProfilePath, type ConfigurationSelector } from '../../../../web/src/components/settings/configurationDefinition.js';
import type { ConfigModelInspectionDTO, ConfigProviderInspectionDTO, ConfigSourceDocumentDTO } from '@backyard/protocol/json/workspace/v2/public';
import { ModelConnectionProbe } from '../../../../web/src/components/settings/ModelConnectionProbe.js';
import type { CatalogChoice } from '../../../../web/src/components/settings/ModelCatalogSelect.js';
import { equals } from '../../../upstream/src/vs/base/common/objects.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import { Disposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import type { createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import type { ModelReference } from '../../../../web/src/types/backend.js';
import { IEditorService } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { settingsSourceScope } from '../sources/sourceOwner.js';
import { ProviderUsageInput } from './providerUsageEditor.js';
import type { SourceSettings } from '../sources/editor.js';
import { SecretsClient, observeSecretMetadata } from '../../../../web/src/api/secrets.js';
import { chooseCredential } from '../secrets.js';
import { toAction } from '../../../upstream/src/vs/base/common/actions.js';
import { IContextMenuService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IStorageService, StorageScope, StorageTarget } from '../../../upstream/src/vs/platform/storage/common/storage.js';

import { voiceUses, type VoiceUse } from '../../../../web/src/components/settings/VoiceSettings.js';

type NodeInspection = ConfigProviderInspectionDTO | ConfigModelInspectionDTO;
type NodeTarget = {
  version: number;
  path: string[];
  resolved?: NodeInspection['options'];
  connectionDefaults?: Record<string, unknown>;
  create?: { path: string[]; value: unknown }[];
  parentUnverified?: true;
};

/** Provider／Model 的字段编辑与探测，直接使用 Settings Pane 持有的来源文本。 */
export class ProviderSettings extends Disposable {
  private selectedId?: string;
  private selectedModelId?: string;
  private observingSecrets = false;
  private credentialNames: Record<string, string> = {};
  private readonly connectionEdits = new Map<string, number>();
  private readonly connectionCommits = new Map<string, number>();
  private readonly nodeTargets = new Map<string, NodeTarget>();
  private editingNode = false;

  private observedDocument: SourceSettings['document'];

  constructor(private readonly source: SourceSettings, private readonly lifetime: ReturnType<typeof createManagementTargetLifecycle>,
    private readonly actions: {
      refresh(): void;
      run(action: () => void | Promise<void>): void;
      openSource(sourceKey?: string, definitionPath?: string): Promise<void>;
      createPlan(primary: ModelReference): Promise<void>;
      useVoice(use: VoiceUse, model: ModelReference): void;
    },
    @IEditorService private readonly editors: IEditorService,
    @IQuickInputService private readonly quick: IQuickInputService,
    @IDialogService private readonly dialogs: IDialogService,
    @INotificationService private readonly notifications: INotificationService,
    @IStorageService private readonly storage: IStorageService,
    @IContextMenuService private readonly menus: IContextMenuService) {
    super();
    this.observedDocument = source.document;
  }

  get selection() { return { definitionId: this.selectedId, definitionModelId: this.selectedModelId }; }
  select(id?: string, modelId?: string): void {
    this.selectedId = id;
    this.selectedModelId = modelId;
  }
  acceptSourceChange(): boolean {
    if (this.editingNode) return false;
    const current = this.source.document;
    // 同基线补读不使已确认的写入归属失效。
    if ('source_baseline' in current && 'source_baseline' in this.observedDocument
      && !equals(this.observedDocument.source_baseline, current.source_baseline)) this.nodeTargets.clear();
    this.observedDocument = current;
    return true;
  }
  private check(): void { this.lifetime.signal.throwIfAborted(); this.lifetime.check(); }

  render(document: ConfigSourceDocumentDTO, draft: Record<string, unknown> | undefined, error: string | undefined) {
    this.observeSecrets();
    const location = this.source.location;
    const scope = settingsSourceScope(location, { layer: document.layer, uri: document.source_baseline[document.source_key]?.uri });
    const target = { gateway_id: location.gateway_id, gateway_connection_id: location.gateway_connection_id,
      workspace_id: scope === 'workspace' ? document.workspace_id : undefined };
    return <ConfigurationEntities usage={{ target, open: (provider_id, provider_source) => this.actions.run(async () => {
      await this.editors.openEditor(new ProviderUsageInput(target, { provider_id, provider_source }), { pinned: true });
    }) }} selectedId={this.selectedId} selectedModelId={this.selectedModelId} draft={draft} document={document} error={error} credentialNames={this.credentialNames}
      draftVersion={this.source.model.textEditorModel!.getVersionId()}
      isNodeReady={(selector, forParent) => this.nodeReady(selector, forParent)}
      readPreparedConnection={providerId => {
        const selector = { provider_id: providerId };
        return this.nodeReady(selector) ? this.nodeTargets.get(this.nodeKey(selector))?.connectionDefaults : undefined;
      }}
      onPrepareOptions={(selector, signal, showDefaults) => this.prepareNodes(selector, signal, showDefaults)}
      onInspectModel={(selector, signal) => this.inspectOptions(selector, signal)}
      onEditOptions={(selector, path, value) => this.actions.run(() => this.editNode(selector, path, value))}
      onEditNodeParent={(selector, value) => this.actions.run(() => this.editNode(selector, ['extends'], value))}
      submissionPending={this.source.saving || !!this.source.pendingSubmission}
      onSetSecret={(id, modelId, endpoint) => this.actions.run(() => this.setSecret(id, modelId, endpoint))}
      onChooseProxyCredential={(target, username, apply) => this.actions.run(async () => {
        const version = this.source.model.textEditorModel!.getVersionId();
        const ref = await chooseCredential(this.source.location, this.quick, this.lifetime, this.storage, { purpose: 'proxy', target, username });
        this.check();
        if (!ref) return;
        if (version !== this.source.model.textEditorModel!.getVersionId()) throw new Error(t('settings.secrets.draftChanged'));
        apply(ref);
      })}
      onSelect={id => { this.selectedId = id; this.selectedModelId = undefined; this.actions.refresh(); }}
      onSelectModel={id => { this.selectedModelId = id; this.actions.refresh(); }}
      catalogTarget={{ gateway_id: this.source.location.gateway_id, workspace_id: document.workspace_id,
        gateway_connection_id: this.source.location.gateway_connection_id }} catalogSignal={this.lifetime.signal}
      onProviderTemplate={(id, choice) => this.actions.run(() => this.selectProvider(id, choice))}
      onAddModel={(id, model) => this.actions.run(() => this.addModel(id, model))}
      onRemoveModel={(id, modelId) => this.actions.run(() => this.removeModel(id, modelId))}
      onShowActions={(id, modelId, anchor) => this.actions.run(() => this.showDefinitionActions(id, modelId, anchor))}
      onConnectionCommit={id => this.actions.run(() => this.commitConnection(id))}
      renderModelProbe={(id, providerName, models, selectedModelId, content) => <ModelConnectionProbe key={id} providerId={id} providerName={providerName} models={models} content={content}
        selectedModelId={selectedModelId} document={document} editor={{
          target: { gateway_id: this.source.location.gateway_id, workspace_id: document.workspace_id,
            gateway_connection_id: this.source.location.gateway_connection_id },
          jsonc: this.source.model.textEditorModel!.getValue(), version: this.source.model.textEditorModel!.getVersionId(),
          dirty: this.source.model.isDirty(), signal: this.lifetime.signal, connectionCommit: this.connectionCommits.get(id) ?? 0,
          autoDiscover: this.storage.getBoolean('backyard.settings.autoDiscoverModels', StorageScope.PROFILE, true),
          onAutoDiscover: enabled => { this.storage.store('backyard.settings.autoDiscoverModels', enabled, StorageScope.PROFILE, StorageTarget.USER); this.actions.refresh(); },
        }} onImport={(items, version) => {
          this.check();
          if (this.source.model.textEditorModel!.getVersionId() !== version) throw new Error(t('configuration.entities.definitionChanged', id));
          const occupied = new Set(models.map(model => model.id));
          for (const item of items) {
            const base = item.model.replace(/[^a-zA-Z0-9._-]/g, '-').slice(0, 50) || 'model';
            let modelId = base, suffix = 1;
            while (occupied.has(modelId)) modelId = `${base}-${++suffix}`;
            occupied.add(modelId);
            this.selectedModelId = modelId;
            this.createModelNode(id, modelId, { model: item.model, ...(item.name ? { name: item.name } : {}) });
          }
          this.actions.refresh();
        }} canApplyMode={modelId => this.nodeReady({ provider_id: id, model_id: modelId })}
        onApplyMode={(modelId, streaming) => this.actions.run(() => this.editNode({ provider_id: id, model_id: modelId }, ['model_options', 'api_mode', 'streaming'], streaming))}
        onOpenSource={() => this.actions.run(() => this.actions.openSource())} />}
      onEdit={(id, path, value) => this.actions.run(() => {
        const targets = path.at(-1) === 'config_ref' ? [] : [...this.nodeTargets];
        this.source.editPath(['llm', 'providers', id, ...path], value);
        for (const [key, target] of targets) this.nodeTargets.set(key, { ...target, version: this.source.model.textEditorModel!.getVersionId() });
      })}
      onOpenSource={(sourceKey, definitionPath) => this.actions.run(() => this.actions.openSource(sourceKey, definitionPath))} />;
  }
  private observeSecrets(): void {
    if (this.observingSecrets) return;
    this.observingSecrets = true;
    const source = this.source;
    const receive = (snapshot: Awaited<ReturnType<SecretsClient['list']>>) => {
      this.credentialNames = Object.fromEntries(snapshot.items.filter(item => item.purpose === 'model').map(item => [item.id, item.name])); this.actions.refresh();
    };
    this._register({ dispose: observeSecretMetadata(source.location, snapshot => {
      if (!snapshot) { this.credentialNames = {}; this.actions.refresh(); return; }
      if ('items' in snapshot) receive(snapshot);
      else if (snapshot.item?.purpose === 'model') { this.credentialNames = { ...this.credentialNames, [snapshot.item.id]: snapshot.item.name }; this.actions.refresh(); }
    }) });
    void new SecretsClient(source.location, this.lifetime.signal).list().catch(error => {
      if (!this.lifetime.signal.aborted) this.notifications.error(error);
    });
  }
  private commitConnection(id: string): void {
    const edit = this.connectionEdits.get(id) ?? 0;
    if (edit === (this.connectionCommits.get(id) ?? 0)) return;
    this.connectionCommits.set(id, edit); this.actions.refresh();
  }
  private nodeKey(selector: ConfigurationSelector): string { return JSON.stringify([selector.provider_id, selector.model_id]); }
  private rememberNode(selector: ConfigurationSelector, node: Omit<NodeTarget, 'version'>): void {
    this.nodeTargets.set(this.nodeKey(selector), { ...node, version: this.source.model.textEditorModel!.getVersionId() });
  }
  private nodeReady(selector: ConfigurationSelector, forParent = false): boolean {
    const target = this.nodeTargets.get(this.nodeKey(selector));
    return target?.version === this.source.model.textEditorModel!.getVersionId() && (forParent || !target.parentUnverified);
  }
  private async inspectOptions(selector: ConfigurationSelector, signal: AbortSignal) {
    this.check();
    const version = this.source.model.textEditorModel!.getVersionId();
    const result = await this.source.inspectOptions(AbortSignal.any([signal, this.lifetime.signal]), selector);
    this.check(); signal.throwIfAborted();
    if (version !== this.source.model.textEditorModel!.getVersionId()) throw new Error(t('configuration.entities.definitionChanged', selector.provider_id));
    if (!('provider_options' in result) || !result.provider_options || selector.model_id !== undefined && !result.model_options) throw new Error(t('configuration.inspect.missing'));
    return { ...result, provider_options: result.provider_options };
  }
  private async prepareNodes(selector: ConfigurationSelector, signal: AbortSignal, showDefaults: boolean) {
    const provider = { provider_id: selector.provider_id };
    const ready = this.nodeReady(provider) && this.nodeReady(selector);
    if (ready && !showDefaults) return;
    const result = await this.inspectOptions(selector, signal);
    this.prepareNode(provider, result.provider_options);
    if (selector.model_id !== undefined && result.model_options) this.prepareNode(selector, result.model_options);
    if (!ready) this.actions.refresh();
    return result;
  }
  private prepareNode(selector: ConfigurationSelector, inspection: NodeInspection): void {
    if (this.nodeReady(selector)) return;
    const selected = inspection.chain.find(node => node.node_id === inspection.node_id);
    if (!selected) throw new Error(t('configuration.inspect.missing'));
    const referencePath = ['settings', 'workspace', 'llm', 'providers', selector.provider_id,
      ...(selector.model_id === undefined ? [] : ['models', selector.model_id]), 'config_ref'];
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    const localPath = localProfilePath(definitionValue(this.source.readDraft(), referencePath), document.source_baseline[document.source_key]?.uri);
    const resolved = inspection.options;
    const connectionDefaults = selector.model_id === undefined
      ? definitionObject(localPath ? inspection.inherited_settings?.model_options : resolved) : undefined;
    if (localPath && selected.source_key === document.source_key && !inspection.shared) {
      this.rememberNode(selector, { path: localPath, resolved, connectionDefaults });
    } else {
      const profile = `private-${generateUuid()}`, path = ['profiles', profile];
      this.rememberNode(selector, { path, resolved, connectionDefaults,
        create: [{ path, value: { extends: selected.reference, settings: {} } }, { path: referencePath, value: `#/profiles/${profile}` }] });
    }
  }
  private editNode(selector: ConfigurationSelector, path: (string | number)[], value: unknown): void {
    const changes = [{ path, value }];
    if (path.length === 3 && path[0] === 'model_options' && path[1] === 'api_mode' && path[2] === 'supports_reasoning') {
      // 协议线格式是表单的唯一写入项；同一次 JSONC 编辑去掉本节点的冗余能力值。
      changes.push({ path: ['model_options', 'api_mode', 'model_info', 'supports_reasoning'], value: undefined });
    }
    this.editNodeFields(selector, changes);
  }
  private selectProvider(id: string, choice: CatalogChoice): void {
    const before = this.connectionEdits.get(id) ?? 0;
    const selector = { provider_id: id };
    const target = this.nodeTargets.get(this.nodeKey(selector));
    if (!target) throw new Error(t('configuration.inspect.missing'));
    const options = definitionObject(definitionValue(this.source.readDraft(), [...target.path, 'settings', 'model_options']));
    const inherited = target.resolved;
    const changes: { path: string[]; value: unknown }[] = [{ path: ['model_options', 'custom_llm_provider'], value: choice.id }];
    // 模板只补缺失字段；手填或无模板的目录项不改地址、协议、推理与流式设置。
    if (choice.endpoint && !(options.endpoint ?? inherited?.endpoint)) changes.push({ path: ['model_options', 'endpoint'], value: choice.endpoint });
    const mode = definitionObject(options.api_mode), inheritedMode = inherited?.api_mode;
    if (choice.protocol && !(mode.protocol ?? inheritedMode?.protocol)) changes.push({ path: ['model_options', 'api_mode', 'protocol'], value: choice.protocol });
    if (choice.id === 'chatgpt' && choice.endpoint && !(options.api_key ?? inherited?.api_key) && !(options.auth ?? inherited?.auth)) {
      changes.push({ path: ['model_options', 'auth'], value: { type: 'oauth', method: 'chatgpt' } });
      if (mode.streaming === undefined) changes.push({ path: ['model_options', 'api_mode', 'streaming'], value: true });
    }
    this.editNodeFields(selector, changes);
    // 首次选服务商只填模板；存在明确凭据后才自动发现目录。
    if ((options.api_key ?? inherited?.api_key) || (options.auth ?? inherited?.auth)) this.commitConnection(id);
    else this.connectionEdits.set(id, before);
  }
  private editNodeFields(selector: ConfigurationSelector, changes: { path: (string | number)[]; value: unknown }[]): void {
    this.check();
    const editingParent = changes.some(change => change.path[0] === 'extends');
    const target = this.nodeTargets.get(this.nodeKey(selector));
    if (!target || !this.nodeReady(selector, editingParent)) throw new Error(t('configuration.entities.definitionChanged', selector.provider_id));
    const edits: { path: (string | number)[]; value: unknown }[] = [...(target.create ?? [])];
    for (const { path, value } of changes) {
      edits.push({ path: path[0] === 'extends' ? [...target.path, ...path] : [...target.path, 'settings', ...path], value });
    }
    // 编辑前取得归属，确认后同步写完整操作；原文本保存绝不会抢在字段写入前执行。
    this.editingNode = true;
    try { this.source.editDocumentPaths(edits); } finally { this.editingNode = false; }
    const provider = selector.model_id === undefined ? undefined : this.nodeTargets.get(this.nodeKey({ provider_id: selector.provider_id }));
    this.nodeTargets.clear();
    if (provider) this.nodeTargets.set(this.nodeKey({ provider_id: selector.provider_id }), { ...provider, version: this.source.model.textEditorModel!.getVersionId() });
    if (editingParent) {
      // 父边待校验期间保留已确认的可写节点，输错时仍能就地修正。
      this.rememberNode(selector, { path: target.path, parentUnverified: true });
    } else {
      this.rememberNode(selector, { path: target.path, resolved: target.resolved,
        connectionDefaults: target.create && selector.model_id === undefined ? definitionObject(target.resolved) : target.connectionDefaults });
    }
    // 目录只消费连接信息；采样、流式及能力声明变化不触发额外联网。
    if (selector.model_id === undefined && changes.some(({ path }) => path[0] === 'extends' || path[0] === 'network'
      || path[0] === 'model_options' && (['endpoint', 'custom_llm_provider', 'api_key', 'auth'].includes(String(path[1]))
        || path[1] === 'api_mode' && (path.length === 2 || path[2] === 'protocol')
        || path[1] === 'request_options' && (path.length === 2 || path[2] === 'default_headers')))) {
      this.connectionEdits.set(selector.provider_id, (this.connectionEdits.get(selector.provider_id) ?? 0) + 1);
    }
    this.actions.refresh();
  }
  private createModelNode(providerId: string, modelId: string, definition: Record<string, unknown>): void {
    const profile = `model-${generateUuid()}`;
    const providerKey = this.nodeKey({ provider_id: providerId });
    const provider = this.nodeReady({ provider_id: providerId }) ? this.nodeTargets.get(providerKey) : undefined;
    this.source.editDocumentPaths([{ path: ['profiles', profile], value: { extends: `context:provider/${providerId}`, settings: {} } },
      { path: ['settings', 'workspace', 'llm', 'providers', providerId, 'models', modelId], value: { ...definition, config_ref: `#/profiles/${profile}` } }]);
    if (provider) this.nodeTargets.set(providerKey, { ...provider, version: this.source.model.textEditorModel!.getVersionId() });
    this.rememberNode({ provider_id: providerId, model_id: modelId }, { path: ['profiles', profile] });
  }
  private showDefinitionActions(id: string, modelId: string | undefined, anchor: HTMLElement): void {
    const draft = this.source.readDraft();
    const enabled = this.source.document.writable;
    const actions = modelId === undefined ? [toAction({ id: 'settings.provider.copy',
      label: t('configuration.node.copyProvider'), enabled, run: () => this.actions.run(() => this.copyDefinition(id)) })] : [toAction({ id: 'settings.model.copy',
      label: t('configuration.entities.copyModel'), enabled, run: () => this.actions.run(() => this.copyDefinition(id, modelId)) })];
    if (modelId !== undefined) {
      const reference = { provider_id: id, model_id: modelId };
      const apply = async (use: VoiceUse | 'coding') => {
        const { model_options } = await this.inspectOptions(reference, this.lifetime.signal);
        const voice = model_options?.voice;
        if (!voice) throw new Error(t('configuration.inspect.missing'));
        if (use === 'coding') {
          if (!voice.coding) throw new Error(t('voice.settings.noCoding'));
          return this.actions.createPlan(reference);
        }
        if (voice[`${use}_status`] !== 'available') throw new Error(voice[`${use}_reason`] || t('voice.settings.unknown'));
        this.actions.useVoice(use, reference);
        this.notifications.info(t('voice.settings.changed'));
      };
      actions.unshift(toAction({ id: 'settings.model.createPlan', label: t('configuration.plan.fromModel'), enabled,
        run: () => this.actions.run(() => apply('coding')) }),
        ...voiceUses.map(use => toAction({ id: `settings.model.${use}`, label: t(`voice.settings.use.${use}`), enabled,
          run: () => this.actions.run(() => apply(use)) })));
    }
    if (modelId === undefined && definitionValue(draft, ['settings', 'workspace', 'llm', 'providers', id]) !== undefined) actions.push(toAction({
      id: 'settings.definition.remove', enabled, label: t('configuration.entities.removeProvider'),
      run: () => this.actions.run(() => this.removeProvider(id)) }));
    this.menus.showContextMenu({ getAnchor: () => anchor, getActions: () => actions });
  }
  private async setSecret(id: string, modelId: string | undefined, endpoint: string): Promise<void> {
    if (this.source.saving) throw new Error(t('configuration.entities.saveInProgress'));
    if (this.source.pendingSubmission) { await this.source.saveOrQuery(); return; }
    const version = this.source.model.textEditorModel!.getVersionId();
    const credential = await chooseCredential(this.source.location, this.quick, this.lifetime, this.storage,
      { purpose: 'model', provider_id: id, target: endpoint });
    this.check();
    if (credential !== undefined) {
      if (this.source.model.textEditorModel!.getVersionId() !== version) throw new Error(t('configuration.entities.definitionChanged', id));
      this.editNode({ provider_id: id, ...(modelId === undefined ? {} : { model_id: modelId }) }, ['model_options', 'api_key'], credential);
      if (modelId === undefined) {
        this.commitConnection(id);
      }
    }
  }

  private async inputName(): Promise<string | undefined> {
    const value = await this.quick.input({ title: t('configuration.entities.addProvider'),
      prompt: t('configuration.entities.name'),
      validateInput: async value => value.trim() ? undefined : t('configuration.entities.required') }, this.lifetime.token);
    this.check();
    return value?.trim();
  }
  create(): void {
    const id = `provider-${generateUuid()}`;
    const profile = `provider-${generateUuid()}`;
    this.source.editDocumentPaths([{ path: ['profiles', profile], value: { extends: 'context:workspace', settings: {} } },
      { path: ['settings', 'workspace', 'llm', 'providers', id], value: { name: t('configuration.catalog.newProvider'), config_ref: `#/profiles/${profile}`, models: {} } }]);
    this.rememberNode({ provider_id: id }, { path: ['profiles', profile] });
    this.selectedModelId = undefined;
    this.selectedId = id; this.actions.refresh();
  }
  private addModel(providerId: string, modelName: string): void {
    const path = ['llm', 'providers', providerId, 'models'];
    const saved = definitionObject(definitionValue(this.source.document.source_effective, path));
    const current = definitionObject(definitionValue(this.source.readDraft(), ['settings', 'workspace', ...path]));
    const id = /^[a-zA-Z0-9._-]{1,64}$/.test(modelName) && !Object.hasOwn(saved, modelName) && !Object.hasOwn(current, modelName)
      ? modelName : `model-${generateUuid()}`;
    this.createModelNode(providerId, id, { model: modelName });
    this.selectedId = providerId; this.selectedModelId = id; this.actions.refresh();
  }

  private async copyDefinition(providerId: string, modelId?: string): Promise<void> {
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    const draftKey = this.source.workspaceDraftKey(document);
    const checkDraft = () => {
      const current = this.source.document;
      if (!('workspace_id' in current) || this.source.workspaceDraftKey(current) !== draftKey)
        throw new Error(t('configuration.entities.definitionChanged', modelId ?? providerId));
    };
    const label = await this.inputName();
    if (!label) return;
    checkDraft();
    const copy = await this.source.prepareDefinitionCopy(providerId, modelId, label, this.lifetime.signal);
    this.check();
    checkDraft();
    this.source.editDocumentPaths(copy.edits);
    this.selectedId = copy.provider_id; this.selectedModelId = copy.model_id ?? undefined; this.actions.refresh();
  }
  private async removeModel(providerId: string, modelId: string): Promise<void> {
    const version = this.source.model.textEditorModel!.getVersionId();
    const confirmed = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.confirmRemove', `${providerId} / ${modelId}`),
      detail: t('configuration.entities.removeModelBoundary'), primaryButton: t('configuration.entities.removeModel') });
    this.check();
    if (!confirmed.confirmed) return;
    if (this.source.model.textEditorModel!.getVersionId() !== version) throw new Error(t('configuration.entities.definitionChanged', modelId));
    this.source.editPath(['llm', 'providers', providerId, 'models', modelId], undefined);
    if (this.selectedId === providerId && this.selectedModelId === modelId) this.selectedModelId = undefined;
    this.actions.refresh();
  }

  private async removeProvider(id: string): Promise<void> {
    const result = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.confirmRemove', id),
      detail: t('configuration.entities.removeProviderBoundary'), primaryButton: t('configuration.entities.removeProvider') });
    this.check(); if (!result.confirmed) return;
    this.source.editPath(['llm', 'providers', id], undefined);
    this.selectedId = undefined;
    this.actions.refresh();
  }
  async restoreProviders(): Promise<void> {
    const result = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.restoreProviders'),
      detail: t('configuration.entities.restoreProvidersBoundary'), primaryButton: t('configuration.entities.restoreProviders') });
    this.check(); if (result.confirmed) this.source.editPath(['llm', 'providers'], undefined);
  }
}
