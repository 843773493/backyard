import { CancellationTokenSource, type CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { toAction } from '../../upstream/src/vs/base/common/actions.js';
import { CancellationError, isCancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ButtonWithIcon } from '../../upstream/src/vs/base/browser/ui/button/button.js';
import { SelectBox, type ISelectOptionItem } from '../../upstream/src/vs/base/browser/ui/selectBox/selectBox.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { defaultButtonStyles, defaultSelectBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { IContextMenuService, IContextViewService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IEditorProgressService } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { SettingsTreeGroupElement } from '../../upstream/src/vs/workbench/contrib/preferences/browser/settingsTreeModels.js';
import type { ITreeElement } from '../../upstream/src/vs/base/browser/ui/tree/tree.js';
import { t } from '../../../shared/core/i18n/index.js';
import { ITargetSettingsContext } from './scope.js';
import { captureSettingsLocation } from './sources/editor.js';
import type { TargetSettingsLocation } from './scope.js';
import { settingsSourceScope, type SourceDocument } from './sources/sourceOwner.js';
import { agentSharedGroups, settingsCategories, settingsGroupLabel, type AgentSharedGroup, type SettingsCategory, type SettingsScope } from './categories.js';
import { createManagementTargetLifecycle, listManagementTargets, managementGateway, managementWorkspace,
  selectManagementTarget, managementTargetDisplayName, type ManagementTarget } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import type { GatewayRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import './navigation.css';

type ScopeChoice = ISelectOptionItem & { scope: SettingsScope; workspaceId?: string };
const targetKey = (target: ManagementTarget) => JSON.stringify([target.gateway_id, target.gateway_connection_id]);

/** 功能沿原 TOC 导航；范围只决定当前功能编辑哪个正式来源，不改变运行或导航状态。 */
export class SettingsCategoryNavigation extends Disposable {
  private readonly nodes = settingsCategories.map(category => new SettingsTreeGroupElement(`boxteam.settings.category.${category.id}`, undefined, t(category.label), 0, false));
  private readonly tocGroups = new Map<string, SettingsTreeGroupElement>();
  private readonly tocChildren = new Map<SettingsCategory, SettingsTreeGroupElement[]>();
  private readonly nodeGroups = new Map<string, { category: SettingsCategory; groupId: string }>();
  private currentRoot: SettingsTreeGroupElement | undefined;
  private readonly categoryControl = document.createElement('div');
  private readonly categorySelector: SelectBox;
  private readonly targetButton: ButtonWithIcon;
  private readonly scopeSelector: SelectBox;
  private scopeChoices: ScopeChoice[] = [];
  private readonly ready: Promise<ReturnType<typeof createManagementTargetLifecycle>>;
  private targets: ManagementTarget[] = [];
  private category: SettingsCategory;
  private group?: AgentSharedGroup;
  private readonly opening = this._register(new MutableDisposable<CancellationTokenSource>());
  private lastLocation: TargetSettingsLocation | undefined;
  private pendingTarget: ManagementTarget | undefined;
  private readonly rememberedWorkspaces = new Map<string, string>();
  constructor(element: HTMLElement,
    private readonly beforeChange: () => Promise<void>, private readonly changed: () => void,
    private readonly bindSource: (location: TargetSettingsLocation | undefined, document: SourceDocument | undefined, token: CancellationToken, category: SettingsCategory) => Promise<void>,
    @ITargetSettingsContext private readonly context: ITargetSettingsContext,
    @IInstantiationService private readonly parent: IInstantiationService,
    @IContextViewService private readonly contextView: IContextViewService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @INotificationService private readonly notifications: INotificationService,
    @IEditorProgressService private readonly progress: IEditorProgressService) {
    super();
    this.category = context.target ? 'runtime' : 'client';
    this.lastLocation = context.target?.location;
    element.className = 'settings-category-context';
    const select = (container: HTMLElement, label: string) => {
      element.append(container);
      const selector = this._register(new SelectBox([], 0, contextView, defaultSelectBoxStyles, {
        ariaLabel: label, useCustomDrawn: true, hideDisabledOptions: true, showOptionDescriptionHovers: true,
      }));
      selector.render(container);
      return selector;
    };
    this.categorySelector = select(this.categoryControl, t('settings.category.select'));
    const targetControl = document.createElement('div');
    targetControl.className = 'settings-config-selection management-target-control';
    element.append(targetControl);
    this.targetButton = this._register(new ButtonWithIcon(targetControl, { ...defaultButtonStyles, secondary: true, title: true }));
    this.targetButton.label = t('settings.category.loadingTarget');
    this.targetButton.icon = Codicon.chevronDown;
    this.targetButton.element.setAttribute('aria-haspopup', 'menu');
    this.targetButton.element.setAttribute('aria-expanded', 'false');
    this.targetButton.enabled = false;
    const scopeControl = document.createElement('div');
    scopeControl.className = 'settings-config-selection';
    this.scopeSelector = select(scopeControl, t('settings.category.scope'));
    this.scopeSelector.setEnabled(false);
    this._register(this.categorySelector.onDidSelect(({ index }) => this.run(async () => {
      const category = settingsCategories[index];
      if (category) {
        if (category.id === this.category && this.group) {
          this.setCategory(category.id);
          this.changed();
        } else await this.openCategory(category.id);
      } else {
        this.setCategory('agents', agentSharedGroups[index - settingsCategories.length]);
        this.changed();
      }
    })));
    this._register(this.targetButton.onDidClick(() => this.run(() => this.openTarget())));
    this._register(this.scopeSelector.onDidSelect(({ index }) => {
      const choice = this.scopeChoices[index];
      if (!choice || choice.isDisabled) return;
      const location = this.context.target?.location;
      if (location && choice.scope === this.currentScope() && (choice.scope !== 'workspace' || choice.workspaceId === location.workspace_id)) return;
      this.run(() => this.open(this.category, this.currentTarget(), choice.scope, choice.workspaceId));
    }));
    // 设置可以先于导航恢复。初始化及用户打开选择器时读取目标目录。
    this.ready = workspaceContext.ensureReady().then(async () => {
      if (this._store.isDisposed) throw new CancellationError();
      const lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
      this.targets = await listManagementTargets(lifetime.signal);
      lifetime.check();
      this.targetButton.enabled = true; this.scopeSelector.setEnabled(true);
      this.update(); this.changed();
      return lifetime;
    });
    this._register(toDisposable(workspaceContext.subscribe(() => this.update())));
    this.ready.catch(error => { if (!this._store.isDisposed) this.notifications.error(error); });
    this.update();
  }
  get selected(): SettingsCategory { return this.category; }
  get selectedGroup(): AgentSharedGroup | undefined { return this.group; }
  get selectedNode(): SettingsTreeGroupElement { return this.nodes[settingsCategories.findIndex(item => item.id === this.category)]; }
  get selectedGroupNode(): SettingsTreeGroupElement | undefined {
    return this.group && this.tocGroups.get(`boxteam.settings.navigation.${this.category}.${this.group}`);
  }
  private get definition() { return settingsCategories.find(item => item.id === this.category)!; }
  private workspaces(target: ManagementTarget) {
    return workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
  }
  private currentScope(): SettingsScope {
    const source = this.context.target;
    if (!source) return this.pendingTarget ? 'workspace' : 'gateway';
    const uri = 'source_baseline' in source.document ? source.document.source_baseline[source.location.source_key]?.uri : undefined;
    return settingsSourceScope(source.location, { layer: source.document.layer, uri });
  }
  private get availableScopes(): readonly SettingsScope[] {
    const source = this.context.target;
    if (!source?.location.workspace_id) return this.definition.scopes;
    return this.definition.scopes.filter(scope => scope === 'gateway' || scope === this.currentScope()
      || source.document.layers.some(layer => layer.writable
        && settingsSourceScope(source.location, { layer: layer.layer,
          uri: 'source_baseline' in source.document ? source.document.source_baseline[layer.source_key]?.uri : undefined }) === scope));
  }
  private currentTarget(): ManagementTarget {
    if (!this.context.target && this.pendingTarget) return this.pendingTarget;
    const location = this.context.target?.location ?? this.lastLocation;
    const target = this.targets.find(item => item.gateway_id === (location?.gateway_id ?? workspaceContext.getSnapshot().gatewayId)
      && (!location?.gateway_connection_id || item.gateway_connection_id === location.gateway_connection_id))
      ?? managementGateway('settings', location?.gateway_id);
    return location ? { ...target, gateway_connection_id: location.gateway_connection_id } : target;
  }
  setCategory(category: SettingsCategory, group?: AgentSharedGroup): void { this.category = category; this.group = group; this.update(); }
  setNarrow(narrow: boolean): void { this.categoryControl.hidden = !narrow; }
  categoryForNode(element: SettingsTreeGroupElement | null) {
    const id = element && (settingsCategories.find(category => `boxteam.settings.category.${category.id}` === element.id)?.id
      ?? this.nodeGroups.get(element.id)?.category);
    return settingsCategories.find(category => category.id === id);
  }
  currentGroup(id: string): SettingsTreeGroupElement | undefined {
    const groupId = this.nodeGroups.get(id)?.groupId ?? id;
    const find = (group: SettingsTreeGroupElement): SettingsTreeGroupElement | undefined => group.id === groupId ? group
      : group.children.filter((child): child is SettingsTreeGroupElement => child instanceof SettingsTreeGroupElement)
        .map(find).find(Boolean);
    return this.currentRoot && find(this.currentRoot);
  }
  decorate(root: SettingsTreeGroupElement, children: (group: SettingsTreeGroupElement) => Iterable<ITreeElement<SettingsTreeGroupElement>>): ITreeElement<SettingsTreeGroupElement>[] {
    this.currentRoot = root;
    // TOC 仅保留分组名称与结构；来源字段仍只由当前模型持有。选择不改变其它分类的展开状态。
    const project = (group: SettingsTreeGroupElement): SettingsTreeGroupElement => {
      const id = `boxteam.settings.navigation.${this.category}.${group.id}`;
      let node = this.tocGroups.get(id);
      if (!node) { node = this._register(new SettingsTreeGroupElement(id, undefined, group.label, group.level, group.isFirstGroup)); this.tocGroups.set(id, node); }
      node.label = group.label;
      this.nodeGroups.set(node.id, { category: this.category, groupId: group.id });
      node.children = group.children.filter((child): child is SettingsTreeGroupElement => child instanceof SettingsTreeGroupElement).map(project);
      return node;
    };
    const selected = this.selectedNode;
    for (const node of this.nodes) if (node !== selected) node.children = [];
    const pluginGroups = new Set(this.context.target?.groups.filter(group => group.extensionInfo).map(group => group.id));
    // 高级设置只接收没有专属分类的分组；目录与原设置搜索共用这份成员关系。
    const groups = root.children.filter((child): child is SettingsTreeGroupElement => child instanceof SettingsTreeGroupElement
      && (this.category === 'client' || (this.category === 'runtime'
        ? (child.id === 'resources' && this.currentScope() === 'gateway')
          || !pluginGroups.has(child.id) && !settingsCategories.some(category => (category.groups as readonly string[]).includes(child.id))
        : (this.definition.groups as readonly string[]).includes(child.id) || this.category === 'plugins' && pluginGroups.has(child.id))));
    selected.children = groups;
    this.tocChildren.set(this.category, groups.map(project));
    return this.nodes.map((element, index) => ({ element, children: this.tocChildren.get(settingsCategories[index].id)
      ?.map(group => ({ element: group, children: children(group), collapsed: undefined })), collapsed: undefined }));
  }
  get filter(): SettingsTreeGroupElement | undefined { return this.category === 'client' ? undefined : this.nodes.find(node => node.id === `boxteam.settings.category.${this.category}`); }
  private update(): void {
    const groups: readonly AgentSharedGroup[] = this.category === 'agents' ? agentSharedGroups : [];
    this.categorySelector.setOptions([
      ...settingsCategories.map(item => ({ text: t(item.label) })),
      ...groups.map(group => ({ text: settingsGroupLabel(group) })),
    ], this.group ? settingsCategories.length + groups.indexOf(this.group) : settingsCategories.findIndex(item => item.id === this.category));
    if (this.category === 'client' || !this.targets.length) return;
    const scope = this.currentScope(), location = this.context.target?.location;
    const target = this.currentTarget();
    if (location) this.lastLocation = location;
    if (scope === 'workspace' && location?.workspace_id) {
      this.rememberedWorkspaces.set(targetKey(target), location.workspace_id);
    }
    const name = managementTargetDisplayName(target);
    this.targetButton.label = name;
    this.targetButton.setAriaLabel(`${t('workbench.managementTarget.label')} · ${name}`);
    const workspaces = this.workspaces(target);
    const choices: ScopeChoice[] = [];
    const availableScopes = this.availableScopes;
    for (const available of ['gateway', 'backend', 'workspace'] as const) {
      if (!availableScopes.includes(available)) continue;
      if (available === 'workspace') {
        choices.push(...workspaces.map(workspace => ({ scope: available, workspaceId: workspace.workspace_id,
          text: workspace.name, detail: t('workbench.settings.scope.workspace') })));
      } else {
        choices.push({ scope: available, text: t(`settings.category.${available}`), description: t(`settings.category.${available}Hint`, name) });
      }
    }
    let selected = choices.findIndex(choice => choice.scope === scope && (scope !== 'workspace' || choice.workspaceId === location?.workspace_id));
    if (selected === -1) {
      choices.unshift({ scope, text: t(workspaces.length ? 'quickAccess.chooseWorkspace' : 'settings.category.noWorkspaces'), isDisabled: true });
      selected = 0;
    }
    this.scopeChoices = choices;
    this.scopeSelector.setOptions(choices, selected);
  }
  private run(action: () => Promise<void>): void {
    action().catch(error => { if (!this._store.isDisposed && !isCancellationError(error)) this.notifications.error(error); })
      .finally(() => { if (!this._store.isDisposed) this.update(); });
  }
  async openCategory(category: SettingsCategory): Promise<void> {
    this.opening.value?.cancel();
    if (category === this.category) return;
    if (category === 'client') {
      const request = new CancellationTokenSource();
      this.opening.value = request;
      await this.beforeChange();
      await this.bindSource(undefined, undefined, request.token, category);
      if (request.token.isCancellationRequested) return;
      this.setCategory(category); this.changed();
      return;
    }
    const request = new CancellationTokenSource();
    this.opening.value = request;
    await this.ready;
    if (request.token.isCancellationRequested) return;
    const definition = settingsCategories.find(item => item.id === category)!;
    if ((this.context.target || this.pendingTarget) && (definition.scopes as readonly string[]).includes(this.currentScope())) {
      this.opening.value?.cancel(); this.opening.clear(); this.setCategory(category); this.changed(); return;
    }
    return this.open(category, this.currentTarget(), undefined, undefined, undefined, request);
  }
  private async openTarget(): Promise<void> {
    const lifetime = await this.ready;
    lifetime.check();
    const category = this.category;
    this.opening.value?.cancel();
    const request = this.opening.value = new CancellationTokenSource(lifetime.token);
    const targets = await listManagementTargets(lifetime.signal);
    if (request.token.isCancellationRequested) return;
    this.targets = targets;
    const current = targetKey(this.currentTarget());
    const scope = this.currentScope();
    const actions = targets.map(target => {
      const key = targetKey(target);
      const label = managementTargetDisplayName(target);
      return toAction({
        id: 'boxteam.settings.chooseTarget',
        label: label.replaceAll('&', '&&'),
        tooltip: [label, target.connection_error ?? target.gateway_connection_id].filter(Boolean).join('\n'),
        checked: key === current,
        run: () => {
          if (request.token.isCancellationRequested || key === current) return;
          const remembered = this.rememberedWorkspaces.get(key);
          const workspace = scope === 'workspace' ? this.workspaces(target).find(item => item.workspace_id === remembered) : undefined;
          return this.open(category, target, scope, workspace?.workspace_id, undefined, request);
        },
      });
    });
    const anchor = this.targetButton.element;
    const selected = actions.findIndex(action => action.checked);
    const closeOnCancel = request.token.onCancellationRequested(() => this.contextView.hideContextView(true));
    anchor.setAttribute('aria-expanded', 'true');
    this.menus.showContextMenu({
      getAnchor: () => anchor,
      getActions: () => actions,
      autoSelectItem: selected < 0 ? true : selected,
      getCheckedActionsRepresentation: () => 'radio',
      onHide: () => {
        closeOnCancel.dispose();
        anchor.setAttribute('aria-expanded', 'false');
      },
    });
  }
  async openSource(sourceKey: string): Promise<void> {
    return this.open(this.category, this.currentTarget(), this.currentScope(), this.context.target?.location.workspace_id, sourceKey);
  }
  async openGatewayConfiguration(target: GatewayRequestTarget): Promise<void> {
    return this.open('observability', { ...managementGateway('settings', target.gateway_id),
      gateway_connection_id: target.gateway_connection_id }, 'gateway');
  }
  private async open(category: SettingsCategory, target: ManagementTarget, scope?: SettingsScope, workspaceId?: string, sourceKey?: string, request = new CancellationTokenSource()): Promise<void> {
    if (this.opening.value !== request) { this.opening.value?.cancel(); this.opening.value = request; }
    const progress = this.progress.show(true, 300);
    try {
      const lifetime = await this.ready;
      if (request.token.isCancellationRequested) return;
      await this.beforeChange(); lifetime.check();
      if (request.token.isCancellationRequested) return;
      const group = this.category === category ? this.group : undefined;
      if (scope === 'workspace' && !workspaceId) {
        // 目标没有已选工作区时先解除旧来源绑定，等待用户在同一 Pane 选择。
        await this.bindSource(undefined, undefined, request.token, category);
        if (request.token.isCancellationRequested || this._store.isDisposed) return;
        this.pendingTarget = target;
        this.setCategory(category, group); this.changed();
        return;
      }
      const scopes = settingsCategories.find(item => item.id === category)!.scopes;
      const requestedScope = scope ?? ((scopes as readonly string[]).includes('backend') && (scopes as readonly string[]).includes('workspace') ? 'default' : scopes[0]);
      const previous = this.context.target?.location ?? this.lastLocation;
      const sameTarget = previous?.gateway_id === target.gateway_id && previous.gateway_connection_id === target.gateway_connection_id;
      const workspace = requestedScope === 'gateway' ? undefined : workspaceId
        ?? (sameTarget ? previous.workspace_id : undefined)
        ?? managementWorkspace('settings', target).workspace_id;
      const captured = await captureSettingsLocation(this.parent, request.token, target,
        { workspace_id: workspace, source_key: sourceKey, source_scope: requestedScope });
      lifetime.check();
      if (!captured || request.token.isCancellationRequested || this._store.isDisposed) return;
      await this.bindSource(captured.location, captured.document, request.token, category);
      if (request.token.isCancellationRequested || this._store.isDisposed) return;
      this.pendingTarget = undefined;
      selectManagementTarget('settings', target, workspace);
      this.setCategory(category, group); this.changed();
    } finally { progress.done(); }
  }
  override dispose(): void {
    this.opening.value?.cancel();
    super.dispose();
  }
}
