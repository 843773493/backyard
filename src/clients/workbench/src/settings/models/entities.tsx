import { t } from '../../../../shared/core/i18n/index.js';
import { definitionObject, definitionValue } from '../../../../web/src/components/settings/ConfigurationEntities.js';
import styles from '../../../../web/src/components/settings/configurationEntities.css?text';
import toolStyles from '../../../../web/src/components/settings/agentTools.css?text';
import { Action, toAction } from '../../../upstream/src/vs/base/common/actions.js';
import { Codicon } from '../../../upstream/src/vs/base/common/codicons.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import { equals } from '../../../upstream/src/vs/base/common/objects.js';
import { ThemeIcon } from '../../../upstream/src/vs/base/common/themables.js';
import { ActionViewItem } from '../../../upstream/src/vs/base/browser/ui/actionbar/actionViewItems.js';
import { ToolBar } from '../../../upstream/src/vs/base/browser/ui/toolbar/toolbar.js';
import { IContextMenuService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IActionWidgetService } from '../../../upstream/src/vs/platform/actionWidget/browser/actionWidget.js';
import { ActionListItemKind } from '../../../upstream/src/vs/platform/actionWidget/browser/actionList.js';
import { IStorageService } from '../../../upstream/src/vs/platform/storage/common/storage.js';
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
import { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ProviderSettings } from './providers.js';
import { AgentSettings, agentDraftPath, sourceAgentEntries } from './agents.js';
import type { OpenSettingDropdown } from './settingDropdown.js';
import { parse } from '../../../upstream/src/vs/base/common/json.js';
import { settingsSourceScope } from '../sources/sourceOwner.js';
import type { SourceSettings } from '../sources/editor.js';
import { manageSecrets } from '../secrets.js';
import type { SettingsCategoryOptions } from '../categories.js';
import { resourceFileRootUri } from '../../../../web/src/utils/workspaceFileReferences.js';
import { withWorkspaceFileConnection, workspaceFileUri } from '../../workspace/workspaceFiles.js';

type SettingsDefinitionKind = 'providers' | 'agents' | 'modelPlans';
export interface DefinitionEditorOptions extends SettingsCategoryOptions {
  settingsKey?: string;
  definitionKind?: SettingsDefinitionKind;
  definitionId?: string;
  definitionModelId?: string;
  revealAgentTools?: boolean;
}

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
  private readonly restoreAction = this._register(new Action('settings.definition.restore', t('configuration.entities.restoreProviders'), '', false, () => this.run(() => this.providers.restoreProviders())));
  private readonly secretsAction = this._register(new Action('settings.definition.secrets', t('settings.secrets.manage'), ThemeIcon.asClassName(Codicon.key), true,
    () => this.run(() => manageSecrets(this.source.location, this.quick, this.dialogs, this.storage))));
  private readonly openSourceAction = this._register(new Action('settings.definition.source', t('configuration.entities.openJsonc'), '', true, () => this.run(() => this.openSource())));
  private readonly sessionAction = this._register(new Action('settings.definition.session', t('configuration.entities.openSessionSelection'), '', true, () => this.run(() => this.openSessionSelection())));
  private toolbarMode?: string;
  private readonly lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
  private kind: SettingsDefinitionKind = 'providers';
  private selectedId?: string;
  private toolReveal = 0;
  private visible = true;
  private dropdownAnchor?: HTMLButtonElement;

  private readonly providers: ProviderSettings;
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
    @ILogService private readonly log: ILogService,
    @IInstantiationService instantiation: IInstantiationService) {
    super();
    element.className = 'configuration-entities';
    const container = document.createElement('div');
    container.style.cssText = 'display:flex;flex-direction:column;height:100%;min-height:0';
    const header = document.createElement('div');
    header.className = 'settings-management-header';
    this.heading = document.createElement('h2');
    this.heading.className = 'settings-group-title-label settings-group-level-1';
    this.heading.style.cssText = 'min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
    const actions = document.createElement('div'); actions.className = 'settings-management-actions';
    this.agentSaveStatus = document.createElement('small');
    this.agentSaveStatus.style.cssText = 'flex:0 0 auto;margin-inline-start:auto;max-width:35%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--bt-text-muted)';
    this.agentSaveStatus.setAttribute('role', 'status');
    header.append(this.heading, this.agentSaveStatus, actions);
    this.toolbar = this._register(new ToolBar(actions, this.menus, {
      actionViewItemProvider: (action, options) => action === this.addAction || action === this.saveAction
        ? new ActionViewItem(undefined, action, { ...options, icon: false, label: true }) : undefined,
    }));
    const body = document.createElement('div'); body.style.cssText = 'flex:1;min-height:0';
    container.append(header, body); element.replaceChildren(container);
    this.surface = this._register(new ReactSurface(body, [styles, toolStyles], diagnostic => this.log.error(diagnostic)));
    this._register({ dispose: () => { if (this.dropdownAnchor) this.actionWidget.hide(true); } });

    this.providers = this._register(instantiation.createInstance(ProviderSettings, source, this.lifetime, {
      refresh: () => this.render(),
      run: action => this.run(action),
      openSource: (sourceKey, definitionPath) => this.openSource(sourceKey, definitionPath),
      createPlan: primary => this.createPlan(primary),
    }));
    this._register(source.onDidChange(() => {
      if (this.providers.acceptSourceChange()) this.render();
    }));
  }
  get selection(): DefinitionEditorOptions {
    return { definitionKind: this.kind,
      ...(this.kind === 'providers' ? this.providers.selection : { definitionId: this.selectedId }) };
  }
  show(kind: SettingsDefinitionKind, selectedId?: string, selectedModelId?: string, revealAgentTools = false): void {
    if (kind !== this.kind || selectedId !== this.selectedId) this.toolReveal = 0;
    if (revealAgentTools) this.toolReveal++;
    this.kind = kind; this.selectedId = selectedId;
    if (kind === 'providers') this.providers.select(selectedId, selectedModelId);
    this.setVisible(true);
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
    const agentStatus = this.kind === 'agents' && (this.source.model.isDirty() ? 'configuration.plan.unsaved'
      : document.status?.restart_required ? 'configuration.plan.pending' : undefined);
    this.agentSaveStatus.textContent = agentStatus ? t(agentStatus) : '';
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
        draftKey={this.source.workspaceDraftKey(document)}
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
          const resource = withWorkspaceFileConnection(
            workspaceFileUri({ gatewayId: target.gateway_id, workspaceId: target.workspace_id }, uri, root), target.gateway_connection_id);
          await this.editors.openEditor({ resource, options: { pinned: true, sourceGroup: group.id } }, group);
        })}
      />);
      return;
    }

    this.surface.render(this.providers.render(document, draft, error));
  }
  private readonly inspectPlanModels = async (planId: string, signal: AbortSignal) => {
    this.check();
    const result = await this.source.inspectSourcePlanModels(planId, AbortSignal.any([signal, this.lifetime.signal]));
    this.check(); signal.throwIfAborted();
    return result;
  };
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
      enabled: document.writable, run: () => this.run(() => this.removeAgent(id)) }));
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

  private assertPlanDraftUnchanged(draftKey: string): void {
    const current = this.source.document;
    // 状态事件会重读同一配置；只拒绝真实的草稿或来源基线变化。
    if (!('workspace_id' in current) || this.source.workspaceDraftKey(current) !== draftKey) {
      throw new Error(t('configuration.plan.definitionChanged'));
    }
  }

  private async createPlan(primary?: ModelReference, copyId?: string): Promise<void> {
    const document = this.source.document;
    if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
    if (primary || copyId) this.assertDraftParent();
    const kind = this.kind;
    const draftKey = this.source.workspaceDraftKey(document);
    const copy = copyId ? sourcePlanChoices(this.source.readDraft(), document).find(plan => plan.id === copyId) : undefined;
    if (copyId && !copy) throw new Error(t('configuration.plan.definitionChanged'));
    const name = await this.quick.input({ title: t('configuration.plan.add'), prompt: t('configuration.entities.name'),
      value: copy ? `${copy.name} (copy)` : undefined,
      validateInput: async value => value.trim() ? undefined : t('configuration.entities.required') }, this.lifetime.token);
    if (!name || !this.visible || this.kind !== kind) return;
    this.check();
    this.assertPlanDraftUnchanged(draftKey);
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
    const draftKey = this.source.workspaceDraftKey(document);
    const plan = sourcePlanChoices(this.source.readDraft(), document).find(entry => entry.id === id);
    if (!plan?.own) return;
    const result = await this.dialogs.confirm({ type: 'warning',
      message: t('configuration.entities.confirmRemove', plan.name), primaryButton: planRemovalLabel(plan.inherits) });
    this.check();
    if (!result.confirmed) return;
    this.assertPlanDraftUnchanged(draftKey);
    if (!plan.inherits) this.selectedId = undefined;
    this.source.editPath([...modelPlansPath, id], undefined);
    this.render();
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
    const value = await this.quick.input({ title: t('configuration.entities.addAgent'),
      prompt, value: initialValue, validateInput: async value => validate?.(value) ?? (!value.trim() ? t('configuration.entities.required') : undefined) }, this.lifetime.token);
    this.check();
    return value?.trim();
  }
  private async create(): Promise<void> {
    if (this.kind === 'modelPlans') return this.createPlan();
    if (this.kind === 'agents') return this.createAgent();

    this.providers.create();
  }
  private async removeAgent(id: string): Promise<void> {
    const result = await this.dialogs.confirm({ type: 'warning', message: t('configuration.entities.confirmRemove', id),
      detail: t('configuration.entities.removeAgentBoundary'), primaryButton: t('configuration.entities.removeAgent') });
    this.check(); if (!result.confirmed) return;
    this.source.editPath(['agents', id], undefined);
    this.selectedId = undefined;
    this.render();
  }
}
