import { t } from '../../../../shared/core/i18n/index.js';
import { ConfigurationEntities, definitionObject, definitionValue, localProfilePath, type ConfigurationSelector } from '../../../../web/src/components/settings/ConfigurationEntities.js';
import type { ConfigModelInspectionDTO, ConfigProviderInspectionDTO, ConfigSourceDocumentDTO } from '../../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { ModelConnectionProbe } from '../../../../web/src/components/settings/ModelConnectionProbe.js';
import type { CatalogChoice } from '../../../../web/src/components/settings/ModelCatalogSelect.js';
import styles from '../../../../web/src/components/settings/configurationEntities.css?text';
import toolStyles from '../../../../web/src/components/settings/agentTools.css?text';
import { Action, toAction } from '../../../upstream/src/vs/base/common/actions.js';
import { Codicon } from '../../../upstream/src/vs/base/common/codicons.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import { equals } from '../../../upstream/src/vs/base/common/objects.js';
import { ThemeIcon } from '../../../upstream/src/vs/base/common/themables.js';
import { ToolBar } from '../../../upstream/src/vs/base/browser/ui/toolbar/toolbar.js';
import { IContextMenuService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IActionWidgetService } from '../../../upstream/src/vs/platform/actionWidget/browser/actionWidget.js';
import { ActionListItemKind } from '../../../upstream/src/vs/platform/actionWidget/browser/actionList.js';
import { IStorageService, StorageScope, StorageTarget } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import { Disposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { ILogService } from '../../../upstream/src/vs/platform/log/common/log.js';
import { IEditorService } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroupsService } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { EditorsOrder } from '../../../upstream/src/vs/workbench/common/editor.js';
import { ThreadInput } from '../../sessions/threadInput.js';
import { ThreadPane } from '../../sessions/threadPane.js';
import { ReactSurface } from '../../react/surface.js';
import { createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import type { ModelReference } from '../../../../web/src/types/backend.js';
import { ModelPlanSettings, modelPlansPath, planRemovalLabel, sessionNamingPath, sourcePlanChoices, sourcePlanOptions } from './modelPlans.js';
import { AgentSettings, agentDraftPath, sourceAgentEntries } from './agents.js';
import type { OpenSettingDropdown } from './settingDropdown.js';
import { parse } from '../../../upstream/src/vs/base/common/json.js';
import { settingsSourceScope } from '../sources/sourceOwner.js';
import type { SourceSettings } from '../sources/editor.js';
import { SecretsClient, observeSecretMetadata } from '../../../../web/src/api/secrets.js';
import { chooseProviderCredential, manageSecrets } from '../secrets.js';
import type { SettingsCategoryOptions } from '../categories.js';
import { resourceFileRootUri } from '../../../../web/src/utils/workspaceFileReferences.js';
import { bindWorkspaceFileConnection, workspaceFileUri } from '../../workspace/workspaceFiles.js';

type SettingsDefinitionKind = 'providers' | 'agents' | 'modelPlans';
export interface DefinitionEditorOptions extends SettingsCategoryOptions {
  settingsKey?: string;
  definitionKind?: SettingsDefinitionKind;
  definitionId?: string;
  definitionModelId?: string;
  revealAgentTools?: boolean;
}
type NodeInspection = ConfigProviderInspectionDTO | ConfigModelInspectionDTO;
type NodeTarget = {
  version: number;
  path: string[];
  resolved?: NodeInspection['options'];
  connectionDefaults?: Record<string, unknown>;
  create?: { path: string[]; value: unknown }[];
};

/** 原 Settings Pane 的业务内容；所有字段直接编辑原来源模型。 */
export class ConfigurationEntityView extends Disposable {
  private readonly surface: ReactSurface;
  private readonly toolbar: ToolBar;
  private readonly heading: HTMLElement;
  private readonly agentSaveStatus: HTMLElement;
  private readonly addAction = this._register(new Action('settings.definition.add', '', ThemeIcon.asClassName(Codicon.add), false, () => this.run(() => this.create())));
  private readonly saveAction = this._register(new Action('settings.definition.save', t('configuration.entities.save'), ThemeIcon.asClassName(Codicon.save), false, () => this.run(async () => {
    // 原文本文件保存链负责报告错误；取消或失败时保留草稿，不再弹出第二条笼统提示。
    await this.source.model.save();
  })));
  private readonly restoreAction = this._register(new Action('settings.definition.restore', t('configuration.entities.restoreProviders'), '', false, () => this.run(() => this.restoreProviders())));
  private readonly secretsAction = this._register(new Action('settings.definition.secrets', t('settings.secrets.manage'), ThemeIcon.asClassName(Codicon.key), true,
    () => this.run(() => manageSecrets(this.source.location, this.quick, this.dialogs, this.storage))));
  private readonly openSourceAction = this._register(new Action('settings.definition.source', t('configuration.entities.openJsonc'), '', true, () => this.run(() => this.openSource())));
  private readonly sessionAction = this._register(new Action('settings.definition.session', t('configuration.entities.openSessionSelection'), '', true, () => this.run(() => this.openSessionSelection())));
  private observingSecrets = false;
  private toolbarMode?: string;
  private credentialNames: Record<string, string> = {};
  private readonly lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
  private kind: SettingsDefinitionKind = 'providers';
  private selectedId?: string;
  private selectedModelId?: string;
  private toolReveal = 0;
  private visible = true;
  private dropdownAnchor?: HTMLButtonElement;
  private readonly connectionEdits = new Map<string, number>();
  private readonly connectionCommits = new Map<string, number>();
  private readonly nodeTargets = new Map<string, NodeTarget>();
  private editingNode = false;
  constructor(private readonly element: HTMLElement, private readonly source: SourceSettings, private readonly groupId: number,
    @IQuickInputService private readonly quick: IQuickInputService,
    @IDialogService private readonly dialogs: IDialogService,
    @INotificationService private readonly notifications: INotificationService,
    @IEditorService private readonly editors: IEditorService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @ICommandService private readonly commands: ICommandService,
    @IStorageService private readonly storage: IStorageService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IActionWidgetService private readonly actionWidget: IActionWidgetService,
    @ILogService private readonly log: ILogService) {
    super();
    element.className = 'configuration-entities';
    const container = document.createElement('div');
    container.style.cssText = 'display:flex;flex-direction:column;height:100%;min-height:0';
    const header = document.createElement('div');
    header.style.cssText = 'display:flex;align-items:center;justify-content:space-between;gap:12px;padding:0 24px;height:42px;flex-shrink:0;line-height:1.4em';
    this.heading = document.createElement('h2');
    this.heading.className = 'settings-group-title-label settings-group-level-1';
    this.heading.style.cssText = 'min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
    const actions = document.createElement('div'); actions.style.flexShrink = '0';
    this.agentSaveStatus = document.createElement('small');
    this.agentSaveStatus.style.cssText = 'flex:0 0 auto;margin-inline-start:auto;max-width:35%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--bt-text-muted)';
    this.agentSaveStatus.setAttribute('role', 'status');
    header.append(this.heading, this.agentSaveStatus, actions);
    this.toolbar = this._register(new ToolBar(actions, this.menus));
    const body = document.createElement('div'); body.style.cssText = 'flex:1;min-height:0';
    container.append(header, body); element.replaceChildren(container);
    this.surface = this._register(new ReactSurface(body, [styles, toolStyles], diagnostic => this.log.error(diagnostic)));
    this._register({ dispose: () => { if (this.dropdownAnchor) this.actionWidget.hide(true); } });
    let observedDocument = source.document;
    this._register(source.onDidChange(() => {
      if (this.editingNode) return;
      // dirty／提交状态通知及同基线补读不使写入归属失效；真实来源变化才重新确认共享边界。
      const current = source.document;
      if ('source_baseline' in current && 'source_baseline' in observedDocument
        && JSON.stringify(observedDocument.source_baseline) !== JSON.stringify(current.source_baseline)) this.nodeTargets.clear();
      observedDocument = current;
      this.render();
    }));
  }
  private observeSecrets(): void {
    if (this.observingSecrets) return;
    this.observingSecrets = true;
    const source = this.source;
    const receive = (snapshot: Awaited<ReturnType<SecretsClient['list']>>) => {
      this.credentialNames = Object.fromEntries(snapshot.items.map(item => [item.id, item.name])); this.render();
    };
    this._register({ dispose: observeSecretMetadata(source.location.gateway_id, snapshot => {
      if ('items' in snapshot) receive(snapshot);
      else if (snapshot.item) { this.credentialNames = { ...this.credentialNames, [snapshot.item.id]: snapshot.item.name }; this.render(); }
    }) });
    void new SecretsClient(source.location, this.lifetime.signal).list().catch(error => {
      if (!this.lifetime.signal.aborted) this.notifications.error(error);
    });
  }
  get selection(): DefinitionEditorOptions { return { definitionKind: this.kind, definitionId: this.selectedId, definitionModelId: this.selectedModelId }; }
  show(kind: SettingsDefinitionKind, selectedId?: string, selectedModelId?: string, revealAgentTools = false): void {
    if (kind !== this.kind || selectedId !== this.selectedId) this.toolReveal = 0;
    if (revealAgentTools) this.toolReveal++;
    this.kind = kind; this.selectedId = selectedId; this.selectedModelId = selectedModelId; this.setVisible(true);
  }
  setVisible(visible: boolean): void {
    this.visible = visible;
    if (visible) this.render();
    else {
      if (this.dropdownAnchor) this.actionWidget.hide(true);
      this.surface.render(null);
    }
  }
  focus(): void {
    if (this.kind === 'agents' && this.toolReveal && this.surface.focus('.configuration-agent-tools > summary')) return;
    if (!this.surface.focus('.configuration-entity-columns nav button')) this.toolbar.focus();
  }
  private run(action: () => void | Promise<void>): void {
    const report = (error: unknown) => { if (!this._store.isDisposed) this.notifications.error(error instanceof Error ? error : String(error)); };
    try { this.check(); Promise.resolve(action()).catch(report); } catch (error) { report(error); }
  }
  private check(): void { this.lifetime.signal.throwIfAborted(); this.lifetime.check(); }
  private render(): void {
    if (!this.visible) return;
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    let draft: Record<string, unknown> | undefined, error: string | undefined;
    try { draft = this.source.readDraft(); } catch (cause) { error = cause instanceof Error ? cause.message : String(cause); }
    this.element.dataset.definitionKind = this.kind;
    this.heading.textContent = t(this.kind === 'providers' ? 'workbench.settings.modelsProviders' : this.kind === 'agents' ? 'configuration.entities.agentsTitle' : 'workbench.settings.modelPlans');
    this.heading.title = `${this.heading.textContent}\n${t('configuration.entities.sourceBoundary', document.source_key)}`;
    const agentStatus = this.kind === 'agents' && (this.source.model.isDirty() ? 'configuration.plan.unsaved'
      : document.status?.restart_required ? 'configuration.plan.pending' : undefined);
    this.agentSaveStatus.textContent = this.agentSaveStatus.title = agentStatus ? t(agentStatus) : '';
    this.agentSaveStatus.hidden = !agentStatus;
    this.addAction.label = t(this.kind === 'providers' ? 'configuration.entities.addProvider' : this.kind === 'agents' ? 'configuration.entities.addAgent' : 'configuration.plan.add');
    this.addAction.enabled = this.saveAction.enabled = document.writable && Boolean(draft);
    this.restoreAction.enabled = this.addAction.enabled;
    const localProviders = Object.keys(definitionObject(definitionValue(draft, ['settings', 'workspace', 'llm', 'providers']))).length > 0;
    const toolbarMode = `${this.kind}:${localProviders}`;
    if (this.toolbarMode !== toolbarMode) {
      this.toolbarMode = toolbarMode;
      this.toolbar.setActions([this.addAction, this.saveAction], [this.openSourceAction, ...(this.kind === 'modelPlans' ? [] : [this.sessionAction]),
        ...(this.kind === 'providers' ? [this.secretsAction] : []),
        ...(this.kind === 'providers' && localProviders ? [this.restoreAction] : [])]);
    }
    if (this.kind === 'modelPlans') {
      this.surface.render(<ModelPlanSettings document={document} draft={draft} error={error}
        draftVersion={this.source.model.textEditorModel!.getVersionId()}
        dirty={this.source.model.isDirty()} selectedId={this.selectedId}
        onSelect={id => { this.selectedId = id; this.render(); }}
        onEdit={(id, path, value) => this.run(() => {
          if (path[0] === 'primary' || path[0] === 'fallbacks') this.assertDraftParent();
          this.source.editPath([...modelPlansPath, id, ...path], value);
        })}
        onEditNaming={(field, value) => this.run(() => this.source.editPath([...sessionNamingPath, field], value))}
        onChoose={this.showSettingDropdown}
        prepareModelChoice={apply => this.guardDropdownSelection(apply)}
        inspectPlanModels={this.inspectPlanModels}
        onRemove={id => this.run(() => this.removePlan(id))}
        onMore={(id, anchor) => this.run(() => this.showPlanActions(id, anchor))}
      />);
      return;
    }
    const target = { gateway_id: this.source.location.gateway_id, workspace_id: document.workspace_id,
      gateway_connection_id: this.source.location.gateway_connection_id };
    if (this.kind === 'agents') {
      this.surface.render(<AgentSettings document={document} draft={draft} error={error}
        target={target} workspaceScope={settingsSourceScope(this.source.location, {
          layer: document.layer, uri: document.source_baseline[document.source_key]?.uri,
        }) === 'workspace'} selectedId={this.selectedId} toolReveal={this.toolReveal}
        pendingSubmission={this.source.pendingSubmission} onQuerySubmission={() => this.run(() => this.source.querySubmission())}
        onSelect={id => { if (this.selectedId !== id) this.toolReveal = 0; this.selectedId = id; this.render(); }}
        onEdit={(path, value) => this.run(() => this.source.editPath(path, value))}
        onChoose={this.showSettingDropdown}
        onMore={(id, anchor) => this.run(() => this.showAgentActions(id, anchor))}
        onFieldActions={(anchor, actions) => this.menus.showContextMenu({
          getAnchor: () => anchor,
          getActions: () => actions.map(({ id, label, run }) => toAction({ id: `settings.agent.field.${id}`, label, run: () => this.run(run) })),
        })}
        onOpenInstructionFile={uri => this.run(async () => {
          const root = resourceFileRootUri(uri);
          if (!root) throw new Error(t('workbench.fileMenu.rootMissing'));
          const group = this.groups.getGroup(this.groupId);
          if (!group) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
          const resource = bindWorkspaceFileConnection(
            workspaceFileUri({ gatewayId: target.gateway_id, workspaceId: target.workspace_id }, uri, root), target.gateway_connection_id);
          await this.editors.openEditor({ resource, options: { pinned: true, sourceGroup: group.id } }, group);
        })}
      />);
      return;
    }
    this.observeSecrets();
    this.surface.render(<ConfigurationEntities selectedId={this.selectedId} selectedModelId={this.selectedModelId} draft={draft} document={document} error={error} credentialNames={this.credentialNames} dirty={this.source.model.isDirty()}
      draftVersion={this.source.model.textEditorModel!.getVersionId()}
      isNodeReady={selector => this.nodeReady(selector)}
      readPreparedConnection={providerId => {
        const selector = { provider_id: providerId };
        return this.nodeReady(selector) ? this.nodeTargets.get(this.nodeKey(selector))?.connectionDefaults : undefined;
      }}
      onPrepareOptions={(selector, signal, showDefaults) => this.prepareNodes(selector, signal, showDefaults)}
      onInspectModel={(selector, signal) => this.inspectOptions(selector, signal)}
      onEditOptions={(selector, path, value) => this.run(() => this.editNode(selector, path, value))}
      onEditNodeParent={(selector, value) => this.run(() => this.editNode(selector, ['extends'], value))}
      pendingSubmission={this.source.pendingSubmission}
      onQuerySubmission={() => this.run(() => this.source.querySubmission())}
      onSetSecret={(id, modelId) => this.run(() => this.setSecret(id, modelId))}
      onSelect={id => { this.selectedId = id; this.selectedModelId = undefined; this.render(); }}
      onSelectModel={id => { this.selectedModelId = id; this.render(); }}
      catalogTarget={{ gateway_id: this.source.location.gateway_id, workspace_id: document.workspace_id,
        gateway_connection_id: this.source.location.gateway_connection_id }} catalogSignal={this.lifetime.signal}
      onProviderTemplate={(id, choice) => this.run(() => this.selectProvider(id, choice))}
      onAddModel={(id, model) => this.run(() => this.addModel(id, model))}
      onShowActions={(id, modelId, anchor) => this.run(() => this.showDefinitionActions(id, modelId, anchor))}
      onConnectionCommit={id => this.run(() => this.commitConnection(id))}
      renderModelProbe={(id, providerName, models, selectedModelId, content) => <ModelConnectionProbe key={id} providerId={id} providerName={providerName} models={models} content={content}
        selectedModelId={selectedModelId} document={document} editor={{
          target: { gateway_id: this.source.location.gateway_id, workspace_id: document.workspace_id,
            gateway_connection_id: this.source.location.gateway_connection_id },
          jsonc: this.source.model.textEditorModel!.getValue(), version: this.source.model.textEditorModel!.getVersionId(),
          dirty: this.source.model.isDirty(), signal: this.lifetime.signal, connectionCommit: this.connectionCommits.get(id) ?? 0,
          autoDiscover: this.storage.getBoolean('boxteam.settings.autoDiscoverModels', StorageScope.PROFILE, true),
          onAutoDiscover: enabled => { this.storage.store('boxteam.settings.autoDiscoverModels', enabled, StorageScope.PROFILE, StorageTarget.USER); this.render(); },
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
          this.render();
        }} canApplyMode={modelId => this.nodeReady({ provider_id: id, model_id: modelId })}
        onApplyMode={(modelId, streaming) => this.run(() => this.editNode({ provider_id: id, model_id: modelId }, ['model_options', 'api_mode', 'streaming'], streaming))}
        onOpenSource={() => this.run(() => this.openSource())} />}
      onEdit={(id, path, value) => this.run(() => {
        const targets = path.at(-1) === 'config_ref' ? [] : [...this.nodeTargets];
        this.source.editPath(['llm', 'providers', id, ...path], value);
        for (const [key, target] of targets) this.nodeTargets.set(key, { ...target, version: this.source.model.textEditorModel!.getVersionId() });
      })}
      onOpenSource={(sourceKey, definitionPath) => this.run(() => this.openSource(sourceKey, definitionPath))} />);
  }
  private commitConnection(id: string): void {
    const edit = this.connectionEdits.get(id) ?? 0;
    if (edit === (this.connectionCommits.get(id) ?? 0)) return;
    this.connectionCommits.set(id, edit); this.render();
  }
  private nodeKey(selector: ConfigurationSelector): string { return JSON.stringify([selector.provider_id, selector.model_id]); }
  private rememberNode(selector: ConfigurationSelector, node: Omit<NodeTarget, 'version'>): void {
    this.nodeTargets.set(this.nodeKey(selector), { ...node, version: this.source.model.textEditorModel!.getVersionId() });
  }
  private nodeReady(selector: ConfigurationSelector): boolean {
    return this.nodeTargets.get(this.nodeKey(selector))?.version === this.source.model.textEditorModel!.getVersionId();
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
  private readonly inspectPlanModels = async (planId: string, signal: AbortSignal) => {
    this.check();
    const result = await this.source.inspectSourcePlanModels(planId, AbortSignal.any([signal, this.lifetime.signal]));
    this.check(); signal.throwIfAborted();
    return result;
  };
  private async prepareNodes(selector: ConfigurationSelector, signal: AbortSignal, showDefaults: boolean) {
    const provider = { provider_id: selector.provider_id };
    const ready = this.nodeReady(provider) && this.nodeReady(selector);
    if (ready && !showDefaults) return;
    const result = await this.inspectOptions(selector, signal);
    this.prepareNode(provider, result.provider_options);
    if (selector.model_id !== undefined && result.model_options) this.prepareNode(selector, result.model_options);
    if (!ready) this.render();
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
    const target = this.nodeTargets.get(this.nodeKey(selector));
    if (!target || !this.nodeReady(selector)) throw new Error(t('configuration.entities.definitionChanged', selector.provider_id));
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
    if (!changes.some(change => change.path[0] === 'extends')) {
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
    this.render();
  }
  private createModelNode(providerId: string, modelId: string, definition: Record<string, unknown>, node: { extends?: string; settings: Record<string, unknown> } = { extends: `context:provider/${providerId}`, settings: {} }): void {
    const profile = `model-${generateUuid()}`;
    const providerKey = this.nodeKey({ provider_id: providerId });
    const provider = this.nodeReady({ provider_id: providerId }) ? this.nodeTargets.get(providerKey) : undefined;
    this.source.editDocumentPaths([{ path: ['profiles', profile], value: node },
      { path: ['settings', 'workspace', 'llm', 'providers', providerId, 'models', modelId], value: { ...definition, config_ref: `#/profiles/${profile}` } }]);
    if (provider) this.nodeTargets.set(providerKey, { ...provider, version: this.source.model.textEditorModel!.getVersionId() });
    this.rememberNode({ provider_id: providerId, model_id: modelId }, { path: ['profiles', profile] });
  }
  private showDefinitionActions(id: string, modelId: string | undefined, anchor: HTMLElement): void {
    const draft = this.source.readDraft();
    const enabled = this.source.document.writable;
    const path = ['llm', 'providers', id, ...(modelId === undefined ? [] : ['models', modelId])];
    const actions = modelId === undefined ? [toAction({ id: 'settings.provider.copy',
      label: t('configuration.node.copyProvider'), enabled, run: () => this.run(() => this.copyProvider(id)) })] : [toAction({ id: 'settings.model.copy',
      label: t('configuration.entities.copyModel'), enabled, run: () => this.run(() => this.addModel(id, undefined, modelId)) })];
    if (modelId !== undefined) actions.unshift(toAction({
      id: 'settings.model.createPlan', label: t('configuration.plan.fromModel'), enabled,
      run: () => this.run(() => this.createPlan({ provider_id: id, model_id: modelId })),
    }));
    if (definitionValue(draft, ['settings', 'workspace', ...path]) !== undefined) actions.push(toAction({ id: 'settings.definition.remove', enabled,
      label: t(modelId !== undefined ? 'configuration.entities.removeModel' : 'configuration.entities.removeProvider'),
      run: () => this.run(() => modelId === undefined ? this.removeDefinition('providers', id) : this.removeModel(id, modelId)) }));
    this.menus.showContextMenu({ getAnchor: () => anchor, getActions: () => actions });
  }
  private async openSource(sourceKey?: string, definitionPath?: string): Promise<void> {
    await this.commands.executeCommand('boxteam.settings.openSource', {
      location: { ...this.source.location, source_key: sourceKey ?? this.source.location.source_key }, groupId: this.groupId, definitionPath,
    });
  }

  private guardDropdownSelection<T>(apply: (value: T) => void, label?: (value: T) => string): (value: T) => void {
    const document = this.source.document, version = this.source.model.textEditorModel!.getVersionId();
    return value => this.run(() => {
      if (!this.visible) return;
      if (this.kind === 'modelPlans') this.assertDraftParent();
      // 只在真实草稿或继承数据变化时使选择过期。
      if (version !== this.source.model.textEditorModel!.getVersionId()
          || !equals(document.source_inherited, this.source.document.source_inherited)) {
        throw new Error(t('configuration.entities.definitionChanged', label?.(value) ?? t('workbench.settings.modelPlans')));
      }
      apply(value);
    });
  }
  private readonly showSettingDropdown: OpenSettingDropdown = (anchor, { label, choices, selected, onSelect }) => this.run(() => {
    if (this.dropdownAnchor === anchor) { this.actionWidget.hide(true); return; }
    const apply = this.guardDropdownSelection(onSelect, item => item.label);
    const maxWidth = Math.min(380, anchor.ownerDocument.documentElement.clientWidth - 16);
    const filter = choices.length > 8;
    this.dropdownAnchor = anchor;
    anchor.setAttribute('aria-expanded', 'true');
    this.actionWidget.show('boxteam-settings-dropdown', false, choices.map(item => ({
      kind: ActionListItemKind.Action,
      item,
      label: item.label,
      description: item.description,
      filterText: `${item.id} ${item.description ?? ''}`,
      group: { title: '', icon: item.id === selected ? Codicon.check : Codicon.blank },
    })), {
      onSelect: item => {
        this.actionWidget.hide();
        if (anchor.isConnected) apply(item);
      },
      onHide: () => {
        if (this.dropdownAnchor === anchor) this.dropdownAnchor = undefined;
        anchor.setAttribute('aria-expanded', 'false');
        queueMicrotask(() => {
          if (this.visible && anchor.isConnected && anchor.ownerDocument.activeElement === anchor.ownerDocument.body) {
            anchor.focus({ preventScroll: true });
          }
        });
      },
    }, anchor, undefined, undefined, { getWidgetAriaLabel: () => label }, {
      widgetClassName: 'boxteam-picker-menu',
      initialFocusItemId: selected,
      showFilter: filter, focusFilterOnOpen: filter, filterAsCombobox: filter,
      filterPlaceholder: t('navigation.filter.title'),
      minWidth: Math.min(maxWidth, Math.max(184, anchor.offsetWidth)), maxWidth,
      inlineDescription: true, maxVisibleItems: 8, hideDefaultKeybindingTooltip: true,
    });
  });
  private showAgentActions(id: string, anchor: HTMLElement): void {
    const document = this.source.document;
    if (!('workspace_id' in document)) return;
    const entry = sourceAgentEntries(this.source.readDraft(), document).find(agent => agent.id === id);
    if (!entry) return;
    const actions = [toAction({ id: 'settings.agent.copy', label: t('configuration.agent.copy'),
      enabled: document.writable, run: () => this.run(() => this.createAgent(id)) })];
    if (entry.own) actions.push(toAction({ id: 'settings.agent.remove', label: t('configuration.entities.removeAgent'),
      enabled: document.writable, run: () => this.run(() => this.removeDefinition('agents', id)) }));
    if (entry.sourceKey) actions.push(toAction({ id: 'settings.agent.source', label: t('configuration.entities.openJsonc'),
      run: () => this.run(() => this.openSource(entry.sourceKey, '/settings/workspace/agents/' + id.replace(/~/g, '~0').replace(/\//g, '~1'))) }));
    this.menus.showContextMenu({ getAnchor: () => anchor, getActions: () => actions });
  }
  private async createAgent(copyId?: string): Promise<void> {
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    this.assertDraftParent();
    const draft = this.source.readDraft();
    const entries = sourceAgentEntries(draft, document);
    const version = this.source.model.textEditorModel!.getVersionId();
    const label = copyId ? t('configuration.agent.copy') : t('configuration.entities.name');
    const name = await this.input(label);
    if (!name) return;
    const id = `agent-${generateUuid()}`;
    let definition: Record<string, unknown>;
    if (copyId) {
      const preview = await this.source.preflightDraft(this.lifetime.signal);
      const original = definitionValue(preview?.candidate, ['agents', copyId]);
      if (!original) throw new Error(t('configuration.entities.definitionChanged', copyId));
      definition = { ...definitionObject(original), name };
    } else {
      const modelPlan = await this.quick.pick(sourcePlanOptions(draft, document),
        { title: t('configuration.plan.agentDefault'), matchOnDescription: true }, this.lifetime.token);
      if (!modelPlan || this.kind !== 'agents' || !this.visible) return;
      const prompt = await this.input(t('configuration.entities.systemPrompt'));
      if (!prompt) return;
      definition = { name, model_plan_id: modelPlan.id, instructions: { system_prompt: prompt } };
    }
    this.check();
    if (this.kind !== 'agents' || this.source.model.textEditorModel!.getVersionId() !== version || entries.some(entry => entry.id === id)) {
      throw new Error(t('configuration.entities.definitionChanged', copyId ?? id));
    }
    this.source.editDocumentPaths([{ path: [...agentDraftPath, id], value: definition }]);
    this.selectedId = id;
    this.render();
  }

  private assertDraftParent(): void {
    const current = this.source.readDraft();
    const saved = parse(this.source.document.jsonc);
    if (current.extends !== saved.extends) throw new Error(t('configuration.plan.parentChanged'));
  }

  private assertPlanDraftUnchanged(document: ConfigSourceDocumentDTO, version: number): void {
    const current = this.source.document;
    // 状态事件会重读同一配置；只拒绝真实的草稿或来源基线变化。
    if (this.source.model.textEditorModel!.getVersionId() !== version || !('workspace_id' in current)
      || current.writable !== document.writable || current.file_digest !== document.file_digest
      || !equals(current.source_baseline, document.source_baseline)) {
      throw new Error(t('configuration.plan.definitionChanged'));
    }
  }

  private async createPlan(primary?: ModelReference, copyId?: string): Promise<void> {
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    if (primary || copyId) this.assertDraftParent();
    const kind = this.kind;
    const version = this.source.model.textEditorModel!.getVersionId();
    const copy = copyId ? sourcePlanChoices(this.source.readDraft(), document).find(plan => plan.id === copyId) : undefined;
    if (copyId && !copy) throw new Error(t('configuration.plan.definitionChanged'));
    const name = await this.quick.input({ title: t('configuration.plan.add'), prompt: t('configuration.entities.name'),
      value: copy ? `${copy.name} (copy)` : undefined,
      validateInput: async value => value.trim() ? undefined : t('configuration.entities.required') }, this.lifetime.token);
    if (!name || !this.visible || this.kind !== kind) return;
    this.check();
    this.assertPlanDraftUnchanged(document, version);
    const id = `plan-${generateUuid()}`;
    const reference = copy?.local.primary ?? copy?.inherited.primary ?? primary;
    this.source.editPath([...modelPlansPath, id], { name: name.trim(),
      ...(reference === undefined ? {} : { primary: reference }),
      fallbacks: copy?.local.fallbacks ?? copy?.inherited.fallbacks ?? [] });
    if (this.kind === 'modelPlans') { this.selectedId = id; this.render(); }
    else await this.commands.executeCommand('boxteam.settings.modelPlans', this.source.location, id);
  }

  private showPlanActions(id: string, anchor: HTMLElement): void {
    const document = this.source.document;
    if (!('workspace_id' in document)) return;
    const plan = sourcePlanChoices(this.source.readDraft(), document).find(entry => entry.id === id);
    if (!plan) return;
    const path = '/' + [...modelPlansPath, id].map(part => part.replace(/~/g, '~0').replace(/\//g, '~1')).join('/');
    const actions = [toAction({ id: 'settings.plan.copy', label: t('configuration.plan.copy'), enabled: document.writable,
      run: () => this.run(() => this.createPlan(undefined, id)) })];
    const inheritedSource = document.source_inherited_origins.find(origin => origin.path === path)?.source_key;
    if (plan.own) actions.push(toAction({ id: 'settings.plan.source', label: t('configuration.entities.openJsonc'),
      run: () => this.run(() => this.openSource(undefined, '/settings/workspace' + path)) }));
    else if (inheritedSource) actions.push(toAction({ id: 'settings.plan.source', label: t('configuration.entities.editOwningSource'),
      run: () => this.run(() => this.commands.executeCommand('boxteam.settings.modelPlans',
        { ...this.source.location, source_key: inheritedSource }, id)) }));
    this.menus.showContextMenu({ getAnchor: () => anchor, getActions: () => actions });
  }

  private async removePlan(id: string): Promise<void> {
    const document = this.source.document;
    if (!('workspace_id' in document)) return;
    const version = this.source.model.textEditorModel!.getVersionId();
    const plan = sourcePlanChoices(this.source.readDraft(), document).find(entry => entry.id === id);
    if (!plan?.own) return;
    const result = await this.dialogs.confirm({ type: 'warning',
      message: t('configuration.entities.confirmRemove', plan.name), primaryButton: planRemovalLabel(plan.inherits) });
    this.check();
    if (!result.confirmed) return;
    this.assertPlanDraftUnchanged(document, version);
    if (!plan.inherits) this.selectedId = undefined;
    this.source.editPath([...modelPlansPath, id], undefined);
    this.render();
  }

  private async setSecret(id: string, modelId?: string): Promise<void> {
    if (this.source.pendingSubmission) { await this.source.querySubmission(); return; }
    const version = this.source.model.textEditorModel!.getVersionId();
    const credential = await chooseProviderCredential(this.source.location, this.quick, this.lifetime, this.storage);
    this.check();
    if (credential !== undefined) {
      if (this.source.model.textEditorModel!.getVersionId() !== version) throw new Error(t('configuration.entities.definitionChanged', id));
      this.editNode({ provider_id: id, ...(modelId === undefined ? {} : { model_id: modelId }) }, ['model_options', 'api_key'], credential);
      if (modelId === undefined) {
        this.commitConnection(id);
      }
    }
  }
  private async openSessionSelection(): Promise<void> {
    const kind = this.kind, location = this.source.location;
    const targets = this.editors.getEditors(EditorsOrder.SEQUENTIAL).flatMap(entry => entry.editor instanceof ThreadInput
      && entry.editor.owner.gatewayId === location.gateway_id && entry.editor.owner.workspaceId === location.workspace_id
      ? [{ ...entry, editor: entry.editor }] : []);
    if (!targets.length) throw new Error(t('configuration.entities.openThreadFirst'));
    const selected = await this.quick.pick(targets.map(entry => ({ ...entry, label: entry.editor.owner.title,
      description: t('workbench.composer.recipientDetail', entry.editor.owner.sessionId, entry.editor.owner.threadId, entry.groupId) })),
    { title: t('configuration.entities.openSessionSelection') }, this.lifetime.token);
    this.check();
    if (!selected) return;
    const group = this.groups.getGroup(selected.groupId);
    if (!group?.contains(selected.editor)) throw new Error(t('workbench.composer.recipientChanged'));
    const pane = await this.editors.openEditor(selected.editor, { pinned: true }, selected.groupId);
    if (!(pane instanceof ThreadPane) || pane.threadTarget?.input !== selected.editor) throw new Error(t('workbench.composer.recipientChanged'));
    if (kind !== "modelPlans") pane.threadTarget.conversation.focusConfigurationControl(kind);
  }
  private async input(prompt: string, validate?: (value: string) => string | undefined, initialValue?: string): Promise<string | undefined> {
    const value = await this.quick.input({ title: t(this.kind === 'providers' ? 'configuration.entities.addProvider' : 'configuration.entities.addAgent'),
      prompt, value: initialValue, validateInput: async value => validate?.(value) ?? (!value.trim() ? t('configuration.entities.required') : undefined) }, this.lifetime.token);
    this.check();
    return value?.trim();
  }
  private async create(): Promise<void> {
    if (this.kind === 'modelPlans') return this.createPlan();
    if (this.kind === 'agents') return this.createAgent();
    const id = `provider-${generateUuid()}`;
    const profile = `provider-${generateUuid()}`;
    this.source.editDocumentPaths([{ path: ['profiles', profile], value: { extends: 'context:workspace', settings: {} } },
      { path: ['settings', 'workspace', 'llm', 'providers', id], value: { name: t('configuration.catalog.newProvider'), config_ref: `#/profiles/${profile}`, models: {} } }]);
    this.rememberNode({ provider_id: id }, { path: ['profiles', profile] });
    this.selectedModelId = undefined;
    this.selectedId = id; this.render();
  }
  private async addModel(providerId: string, modelName?: string, copyId?: string): Promise<void> {
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    const version = this.source.model.textEditorModel!.getVersionId();
    const path = ['llm', 'providers', providerId, 'models'];
    const saved = definitionObject(definitionValue(this.source.document.source_effective, path));
    const current = definitionObject(definitionValue(this.source.readDraft(), ['settings', 'workspace', ...path]));
    const preview = copyId === undefined ? undefined : await this.source.preflightDraft(this.lifetime.signal, { provider_id: providerId, model_id: copyId });
    this.check();
    if (version !== this.source.model.textEditorModel!.getVersionId()) throw new Error(t('configuration.entities.definitionChanged', providerId));
    const original = copyId === undefined ? undefined : definitionValue(preview?.candidate, [...path, copyId]);
    if (copyId !== undefined && !original) throw new Error(t('configuration.entities.definitionChanged', copyId));
    const label = original ? await this.input(t('configuration.entities.name')) : modelName;
    if (!label) return;
    const model = original ? { ...definitionObject(original), name: label } : { model: label };
    const id = /^[a-zA-Z0-9._-]{1,64}$/.test(label) && !Object.hasOwn(saved, label) && !Object.hasOwn(current, label)
      ? label : `model-${generateUuid()}`;
    if (version !== this.source.model.textEditorModel!.getVersionId()) throw new Error(t('configuration.entities.definitionChanged', id));
    const inspection = preview && 'model_options' in preview ? preview.model_options : undefined;
    this.createModelNode(providerId, id, model, inspection ? this.copyNode(inspection) : undefined);
    this.selectedId = providerId; this.selectedModelId = id; this.render();
  }
  private copyNode(inspection: ConfigProviderInspectionDTO | ConfigModelInspectionDTO): { extends?: string; settings: Record<string, unknown> } {
    if (inspection.config_ref.startsWith('context:')) return { extends: inspection.config_ref, settings: {} };
    const node = inspection.chain.find(item => item.node_id === inspection.node_id);
    const parent = inspection.chain.find(item => item.node_id === node?.parent_id);
    const settings = definitionObject(inspection.local_settings);
    const containsMask = (value: unknown): boolean => typeof value === 'string' ? value.startsWith('boxteam-redacted:')
      : value !== null && typeof value === 'object' && Object.values(value).some(containsMask);
    if (containsMask(settings)) throw new Error(t('configuration.node.copySecret'));
    const localPath = node?.source_key === this.source.document.source_key && node.definition_path.startsWith('/profiles/')
      ? node.definition_path.slice(1).split('/').map(part => part.replace(/~1/g, '/').replace(/~0/g, '~')) : undefined;
    const localParent = localPath ? definitionValue(this.source.readDraft(), [...localPath, 'extends']) : undefined;
    const extendsRef = typeof localParent === 'string' ? localParent : parent?.reference;
    return { ...(extendsRef === undefined ? {} : { extends: extendsRef }), settings };
  }
  private async copyProvider(providerId: string): Promise<void> {
    const version = this.source.model.textEditorModel!.getVersionId();
    const preview = await this.source.preflightDraft(this.lifetime.signal, { provider_id: providerId });
    this.check();
    if (!('provider_options' in preview) || !preview.provider_options) throw new Error(t('configuration.inspect.missing'));
    const original = definitionObject(definitionValue(preview.candidate, ['llm', 'providers', providerId]));
    const label = await this.input(t('configuration.entities.name'));
    if (!label) return;
    const modelNodes: { id: string; definition: Record<string, unknown>; node: { extends?: string; settings: Record<string, unknown> }; followsProvider: boolean }[] = [];
    for (const [id, model] of Object.entries(definitionObject(original.models))) {
      const result = await this.source.preflightDraft(this.lifetime.signal, { provider_id: providerId, model_id: id });
      this.check();
      if (!('model_options' in result) || !result.model_options) throw new Error(t('configuration.inspect.missing'));
      const node = this.copyNode(result.model_options);
      modelNodes.push({ id, definition: definitionObject(model), node, followsProvider: node.extends === `context:provider/${providerId}` });
    }
    if (version !== this.source.model.textEditorModel!.getVersionId()) throw new Error(t('configuration.entities.definitionChanged', providerId));
    const id = `provider-${generateUuid()}`, profile = `provider-${generateUuid()}`;
    const edits: { path: string[]; value: unknown }[] = [{ path: ['profiles', profile], value: this.copyNode(preview.provider_options) }];
    const models: Record<string, unknown> = {};
    for (const model of modelNodes) {
      const key = `model-${generateUuid()}`;
      if (model.followsProvider) model.node.extends = `context:provider/${id}`;
      edits.push({ path: ['profiles', key], value: model.node });
      models[model.id] = { ...model.definition, config_ref: `#/profiles/${key}` };
    }
    edits.push({ path: ['settings', 'workspace', 'llm', 'providers', id], value: { name: label, config_ref: `#/profiles/${profile}`, models } });
    this.source.editDocumentPaths(edits);
    this.selectedId = id; this.selectedModelId = undefined; this.render();
  }
  private async removeModel(providerId: string, modelId: string): Promise<void> {
    const confirmed = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.confirmRemove', `${providerId} / ${modelId}`),
      detail: t('configuration.entities.removeModelBoundary'), primaryButton: t('configuration.entities.removeModel') });
    this.check(); if (confirmed.confirmed) this.source.editPath(['llm', 'providers', providerId, 'models', modelId], undefined);
  }
  private async removeDefinition(kind: 'providers' | 'agents', id: string): Promise<void> {
    const result = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.confirmRemove', id),
      detail: t(kind === 'providers' ? 'configuration.entities.removeProviderBoundary' : 'configuration.entities.removeAgentBoundary'),
      primaryButton: t(kind === 'providers' ? 'configuration.entities.removeProvider' : 'configuration.entities.removeAgent') });
    this.check(); if (!result.confirmed) return;
    this.source.editPath(kind === 'agents' ? ['agents', id] : ['llm', 'providers', id], undefined);
    this.selectedId = undefined;
    this.render();
  }
  private async restoreProviders(): Promise<void> {
    const result = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.restoreProviders'),
      detail: t('configuration.entities.restoreProvidersBoundary'), primaryButton: t('configuration.entities.restoreProviders') });
    this.check(); if (result.confirmed) this.source.editPath(['llm', 'providers'], undefined);
  }
}
