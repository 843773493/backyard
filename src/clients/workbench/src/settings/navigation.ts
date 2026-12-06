import { CancellationTokenSource, type CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { CancellationError, isCancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { SelectBox, type ISelectOptionItem } from '../../upstream/src/vs/base/browser/ui/selectBox/selectBox.js';
import { defaultSelectBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { IContextViewService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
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
import { createManagementTargetLifecycle, managementGateway, managementWorkspace,
  selectManagementTarget, managementTargetDisplayName, type ManagementTarget } from '../workspace/managementTarget.js';
import { ManagementTargetSelect } from '../workspace/managementTargetSelect.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import type { GatewayRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import './navigation.css';

type ScopeChoice = ISelectOptionItem & { scope: SettingsScope; workspaceId?: string };
const targetKey = (target: ManagementTarget) => JSON.stringify([target.gateway_id, target.gateway_connection_id]);

/** 功能沿原 TOC 导航；范围只决定当前功能编辑哪个正式来源，不改变运行或导航状态。 */
export class SettingsCategoryNavigation extends Disposable {
  private readonly nodes = settingsCategories.map(category => new SettingsTreeGroupElement(`boxteam.settings.category.${category.id}`, undefined, t(category.label), 0, false));
  private readonly tocGroups = new Map<string, SettingsTreeGroupElement>();
  private clientGroups: SettingsTreeGroupElement[] = [];
  private readonly nodeGroups = new Map<string, { category: SettingsCategory; groupId: string }>();
  private currentRoot: SettingsTreeGroupElement | undefined;
  private readonly categoryControl = document.createElement('div');
  private readonly categorySelector: SelectBox;
  private readonly targetSelector: ManagementTargetSelect;
  private readonly scopeSelector: SelectBox;
  private scopeChoices: ScopeChoice[] = [];
  private readonly ready: Promise<ReturnType<typeof createManagementTargetLifecycle>>;
  private targets: ManagementTarget[] = [];
  private category: SettingsCategory;
  private group?: AgentSharedGroup;
  private readonly opening = this._register(new MutableDisposable<CancellationTokenSource>());
  private lastLocation: TargetSettingsLocation | undefined;
  private chosenTarget: ManagementTarget | undefined;
  private scope: SettingsScope;
  private workspaceId: string | undefined;
  private readonly rememberedWorkspaces = new Map<string, string>();
  constructor(element: HTMLElement, categoryHost: HTMLElement,
    private readonly beforeChange: () => Promise<void>, private readonly changed: () => void,
    private readonly bindSource: (location: TargetSettingsLocation | undefined, document: SourceDocument | undefined, token: CancellationToken, category: SettingsCategory) => Promise<void>,
    @ITargetSettingsContext private readonly context: ITargetSettingsContext,
    @IInstantiationService private readonly parent: IInstantiationService,
    @IContextViewService contextView: IContextViewService,
    @INotificationService private readonly notifications: INotificationService,
    @IEditorProgressService private readonly progress: IEditorProgressService) {
    super();
    this.category = context.target ? 'runtime' : 'client';
    this.scope = 'backend';
    this.rememberSource();
    element.className = 'settings-category-context';
    const select = (host: HTMLElement, container: HTMLElement, label: string) => {
      host.append(container);
      const selector = this._register(new SelectBox([], 0, contextView, defaultSelectBoxStyles, {
        ariaLabel: label, useCustomDrawn: true, hideDisabledOptions: true, showOptionDescriptionHovers: true,
      }));
      selector.render(container);
      return selector;
    };
    this.categoryControl.hidden = true;
    this.categorySelector = select(categoryHost, this.categoryControl, t('settings.category.select'));
    const targetControl = document.createElement('div');
    targetControl.className = 'settings-config-selection';
    element.append(targetControl);
    this.targetSelector = this._register(new ManagementTargetSelect(targetControl, contextView,
      target => this.run(() => this.selectTarget(target)), error => this.notifications.error(error)));
    const scopeControl = document.createElement('div');
    scopeControl.className = 'settings-config-selection';
    this.scopeSelector = select(element, scopeControl, t('settings.category.scope'));
    this.scopeSelector.setEnabled(false);
    this._register(this.categorySelector.onDidSelect(({ index }) => this.run(async () => {
      const category = settingsCategories[index];
      if (category) await this.openCategory(category.id);
      else {
        await this.openCategory('agents');
        if (this.category === 'agents') {
          this.setCategory('agents', agentSharedGroups[index - settingsCategories.length]); this.changed();
        }
      }
    })));
    this._register(this.scopeSelector.onDidSelect(({ index }) => {
      const choice = this.scopeChoices[index];
      if (!choice || choice.isDisabled || choice.scope === this.scope && choice.workspaceId === this.workspaceId) return;
      this.run(() => this.open(this.category, this.currentTarget(), choice.scope, choice.workspaceId));
    }));
    // 设置可以先于导航恢复。原 Gateway 目录快照填充两个选择器。
    this.ready = workspaceContext.ensureReady().then(() => {
      if (this._store.isDisposed) throw new CancellationError();
      const lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
      this.targetSelector.start(targets => {
        this.targets = targets;
        this.scopeSelector.setEnabled(targets.length > 0);
        this.update();
      });
      return lifetime;
    });
    this._register(toDisposable(workspaceContext.subscribe(() => this.update())));
    this.ready.catch(error => { if (!this._store.isDisposed) this.notifications.error(error); });
    this.updateCategory();
    this.update();
  }
  get selected(): SettingsCategory { return this.category; }
  get selectedGroup(): AgentSharedGroup | undefined { return this.group; }
  get selectedNode(): SettingsTreeGroupElement { return this.nodes[settingsCategories.findIndex(item => item.id === this.category)]; }
  groupId(id: string): string | undefined { return this.nodeGroups.get(id)?.groupId; }
  navigationNode(id: string): SettingsTreeGroupElement | undefined {
    return this.tocGroups.get(`boxteam.settings.navigation.${this.category}.${id}`);
  }
  private workspaces(target: ManagementTarget) {
    return workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
  }
  rememberSource(): void {
    const source = this.context.target;
    if (!source) return;
    this.lastLocation = source.location;
    const uri = 'source_baseline' in source.document ? source.document.source_baseline[source.location.source_key]?.uri : undefined;
    this.scope = settingsSourceScope(source.location, { layer: source.document.layer, uri });
    this.workspaceId = this.scope === 'workspace' ? source.location.workspace_id : undefined;
    this.update();
  }
  get supportsSource(): boolean { return this.category === 'client' || this.accepts(this.category, this.scope); }
  private accepts(category: SettingsCategory, scope: SettingsScope): boolean {
    return settingsCategories.some(item => item.id === category && (item.scopes as readonly SettingsScope[]).includes(scope));
  }
  private currentTarget(): ManagementTarget {
    if (this.chosenTarget) return this.chosenTarget;
    const location = this.lastLocation;
    const target = this.targets.find(item => item.gateway_id === (location?.gateway_id ?? workspaceContext.getSnapshot().gatewayId)
      && (!location?.gateway_connection_id || item.gateway_connection_id === location.gateway_connection_id))
      ?? managementGateway('settings', location?.gateway_id);
    return location ? { ...target, gateway_connection_id: location.gateway_connection_id } : target;
  }
  setCategory(category: SettingsCategory, group?: AgentSharedGroup): void {
    if (this.category === category && this.group === group) return;
    this.category = category; this.group = group; this.updateCategory();
  }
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
    // 导航节点只保存名称与身份；来源模型只用于右侧过滤。
    const nodeFor = (category: SettingsCategory, groupId: string, label: string, level: number): SettingsTreeGroupElement => {
      const id = `boxteam.settings.navigation.${category}.${groupId}`;
      let node = this.tocGroups.get(id);
      if (!node) {
        node = this._register(new SettingsTreeGroupElement(id, undefined, label, level, false));
        this.tocGroups.set(id, node);
        this.nodeGroups.set(id, { category, groupId });
      }
      return node;
    };
    const project = (category: SettingsCategory, group: SettingsTreeGroupElement): SettingsTreeGroupElement => {
      const node = nodeFor(category, group.id, group.label, group.level);
      node.children = group.children.filter((child): child is SettingsTreeGroupElement => child instanceof SettingsTreeGroupElement)
        .map(child => project(category, child));
      return node;
    };
    const groups = root.children.filter((child): child is SettingsTreeGroupElement => child instanceof SettingsTreeGroupElement);
    const pluginGroups = new Set(this.context.target?.groups.filter(group => group.extensionInfo).map(group => group.id));
    const members = (id: SettingsCategory, names: readonly string[]) => groups.filter(child => id === 'client' || names.includes(child.id)
      || id === 'plugins' && pluginGroups.has(child.id)
      || id === 'runtime' && ((child.id === 'resources' && this.scope === 'gateway')
        || !pluginGroups.has(child.id) && !settingsCategories.some(category => (category.groups as readonly string[]).includes(child.id))));
    return this.nodes.map((element, index) => {
      const { id, groups: names } = settingsCategories[index];
      const matching = members(id, names);
      element.children = id === this.category ? matching : [];
      const stable = names.map(name => nodeFor(id, name, settingsGroupLabel(name), 1));
      if (id === 'client' && !this.context.target) this.clientGroups = matching.map(group => project(id, group));
      return { element, children: (id === 'client' ? this.clientGroups : stable).map(group => ({ element: group, children: children(group) })) };
    });
  }
  get filter(): SettingsTreeGroupElement | undefined { return this.category === 'client' ? undefined : this.nodes.find(node => node.id === `boxteam.settings.category.${this.category}`); }
  private updateCategory(): void {
    this.categorySelector.setOptions([
      ...settingsCategories.map(item => ({ text: t(item.label) })),
      ...agentSharedGroups.map(group => ({ text: settingsGroupLabel(group) })),
    ], this.group ? settingsCategories.length + agentSharedGroups.indexOf(this.group) : settingsCategories.findIndex(item => item.id === this.category));
  }
  private update(): void {
    if (!this.targets.length) return;
    const scope = this.scope;
    const target = this.currentTarget();
    const name = managementTargetDisplayName(target);
    this.targetSelector.setCurrent(target);
    const workspaces = this.workspaces(target);
    const choices: ScopeChoice[] = [];
    for (const available of ['gateway', 'backend', 'workspace'] as const) {
      if (available === 'workspace') {
        choices.push(...workspaces.map(workspace => ({ scope: available, workspaceId: workspace.workspace_id,
          text: workspace.name, detail: t('workbench.settings.scope.workspace') })));
      } else {
        choices.push({ scope: available, text: t(`settings.category.${available}`), description: t(`settings.category.${available}Hint`, name) });
      }
    }
    let selected = choices.findIndex(choice => choice.scope === scope && (scope !== 'workspace' || choice.workspaceId === this.workspaceId));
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
    const activeSource = Boolean(this.context.target);
    const needsSource = category !== 'client' && this.accepts(category, this.scope) && (this.scope !== 'workspace' || Boolean(this.workspaceId));
    if (needsSource !== activeSource) {
      await this.open(category, undefined, this.scope, this.workspaceId, false);
      return;
    }
    this.setCategory(category);
    this.changed();
  }
  private selectTarget(target: ManagementTarget): Promise<void> {
    const workspaceId = this.scope === 'workspace' ? this.rememberedWorkspaces.get(targetKey(target)) : undefined;
    return this.open(this.category, target, this.scope, workspaceId);
  }
  async openGatewayConfiguration(target: GatewayRequestTarget): Promise<void> {
    return this.open('observability', { ...managementGateway('settings', target.gateway_id),
      gateway_connection_id: target.gateway_connection_id }, 'gateway');
  }
  private async open(category: SettingsCategory, target: ManagementTarget | undefined, scope: SettingsScope, workspaceId?: string, select = true): Promise<void> {
    this.opening.value?.cancel();
    const request = new CancellationTokenSource();
    this.opening.value = request;
    const progress = this.progress.show(true, 300);
    try {
      const lifetime = await this.ready;
      if (request.token.isCancellationRequested) return;
      target ??= this.currentTarget();
      await this.beforeChange(); lifetime.check();
      if (request.token.isCancellationRequested) return;
      const group = this.category === category ? this.group : undefined;
      const previous = this.lastLocation;
      const sameTarget = previous?.gateway_id === target.gateway_id && previous.gateway_connection_id === target.gateway_connection_id;
      const workspace = scope === 'gateway' || (scope === 'workspace' && !workspaceId) ? undefined : workspaceId
        ?? (sameTarget ? previous.workspace_id : undefined)
        ?? (this.workspaces(target).length ? managementWorkspace('settings', target).workspace_id : undefined);
      let captured: Awaited<ReturnType<typeof captureSettingsLocation>>;
      if (category !== 'client' && this.accepts(category, scope) && (scope === 'gateway' || workspace)) {
        const retained = !select && sameTarget && (scope !== 'workspace' || workspaceId === previous.workspace_id);
        captured = await captureSettingsLocation(this.parent, request.token, target, {
          workspace_id: workspace, source_key: retained ? previous.source_key : undefined, source_scope: scope,
        });
        lifetime.check();
        if (!captured || request.token.isCancellationRequested || this._store.isDisposed) return;
      }
      // 导航可以加载已选来源；只有范围栏的操作才能改范围栏的选择。
      if (this.context.target || captured) {
        await this.bindSource(captured?.location, captured?.document, request.token, category);
        if (request.token.isCancellationRequested || this._store.isDisposed) return;
      }
      if (select) {
        this.chosenTarget = target;
        this.scope = scope;
        this.workspaceId = workspaceId;
        this.lastLocation = captured?.location;
        if (scope === 'workspace' && workspaceId) this.rememberedWorkspaces.set(targetKey(target), workspaceId);
        selectManagementTarget('settings', target, workspace);
        this.update();
      } else if (captured) this.lastLocation = captured.location;
      this.setCategory(category, group);
      this.changed();
    } finally { progress.done(); }
  }
  override dispose(): void {
    this.opening.value?.cancel();
    super.dispose();
  }
}
