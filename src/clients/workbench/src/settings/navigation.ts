import { gatewayRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { workspaceLabels } from '../../../web/src/components/workspace/workspaceOptions.js';
import { CancellationTokenSource, type CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { CancellationError, isCancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { SelectBox } from '../../upstream/src/vs/base/browser/ui/selectBox/selectBox.js';
import { defaultSelectBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { IContextViewService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { IEditorProgressService } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { SettingsTreeGroupElement } from '../../upstream/src/vs/workbench/contrib/preferences/browser/settingsTreeModels.js';
import { ObjectTreeElementCollapseState, type IObjectTreeElement, type ITreeElement } from '../../upstream/src/vs/base/browser/ui/tree/tree.js';
import { t } from '../../../shared/core/i18n/index.js';
import { ITargetSettingsContext } from './scope.js';
import { captureSettingsLocation } from './sources/editor.js';
import type { TargetSettingsLocation } from './scope.js';
import { settingsSourceScope, type SourceDocument } from './sources/sourceOwner.js';
import { isLocalSettingsCategory, settingsSections, settingsCategories, settingsGroupLabel, type AgentSharedGroup, type SettingsCategory, type SettingsScope } from './categories.js';
import { createManagementTargetLifecycle, managementGateway, managementWorkspace,
  selectManagementTarget, type ManagementTarget } from '../workspace/managementTarget.js';
import { ManagementTargetSelect } from '../workspace/managementTargetSelect.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { SearchDropdown, type SearchDropdownChoice } from '../controls/searchDropdown.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { preferredScope, preferredSettingsTarget, rememberScope } from './scopePreference.js';
import './navigation.css';

type ScopeChoice = SearchDropdownChoice & { scope: SettingsScope; workspaceId?: string };
const compactCategories = settingsCategories.flatMap(category => {
  const label = t(category.label);
  const sections = settingsSections(category);
  return (sections.length ? sections : [undefined]).map((section, index) => ({
    category: category.id, text: section ? label + ' › ' + settingsGroupLabel(section) : label, section,
    description: index === 0 ? t(`settings.index.${category.id}`) : undefined,
  }));
});

/** 功能沿原 TOC 导航；范围只决定当前功能编辑哪个正式来源，不改变运行或导航状态。 */
export class SettingsCategoryNavigation extends Disposable {
  private readonly nodes = settingsCategories.map(category => new SettingsTreeGroupElement(`backyard.settings.category.${category.id}`, undefined, t(category.label), 0, false));
  private readonly tocGroups = new Map<string, SettingsTreeGroupElement>();
  private readonly nodeGroups = new Map<string, { category: SettingsCategory; groupId: string }>();
  private currentRoot: SettingsTreeGroupElement | undefined;
  private readonly categoryControl = document.createElement('div');
  private readonly categorySelector: SelectBox;
  private readonly targetSelector: ManagementTargetSelect;
  private readonly scopeMenu: SearchDropdown;
  private readonly scopeButton: HTMLButtonElement;
  private readonly scopeCaption: HTMLElement;
  private readonly ready: Promise<ReturnType<typeof createManagementTargetLifecycle>>;
  private targets: ManagementTarget[] = [];
  private category: SettingsCategory;
  private group?: AgentSharedGroup;
  private readonly opening = this._register(new MutableDisposable<CancellationTokenSource>());
  private lastLocation: TargetSettingsLocation | undefined;
  private chosenTarget: ManagementTarget | undefined;
  private scope: SettingsScope;
  private workspaceId: string | undefined;
  constructor(element: HTMLElement, categoryHost: HTMLElement,
    private readonly beforeChange: () => Promise<void>, private readonly changed: (section?: string | null) => void,
    private readonly bindSource: (location: TargetSettingsLocation | undefined, document: SourceDocument | undefined, token: CancellationToken, category: SettingsCategory, section?: string | null) => Promise<void>,
    @ITargetSettingsContext private readonly context: ITargetSettingsContext,
    @IInstantiationService private readonly parent: IInstantiationService,
    @IContextViewService contextView: IContextViewService,
    @ILayoutService layout: ILayoutService,
    @INotificationService private readonly notifications: INotificationService,
    @IQuickInputService private readonly quick: IQuickInputService,
    @IHoverService hover: IHoverService,
    @IEditorProgressService private readonly progress: IEditorProgressService,
    @IStorageService private readonly storage: IStorageService) {
    super();
    this.category = context.target ? 'runtime' : 'client';
    this.scope = 'backend';
    element.className = 'settings-category-context';
    const jump = document.createElement('button');
    jump.type = 'button';
    jump.className = 'settings-section-jump';
    jump.textContent = t('settings.index.open');
    jump.onclick = () => this.run(() => this.findSection());
    this._register(hover.setupDelayedHover(jump, { content: t('settings.index.placeholder') }));
    element.before(jump);
    const field = (label: string) => {
      const control = document.createElement('div');
      control.className = 'settings-config-selection';
      const caption = document.createElement('span');
      caption.textContent = label;
      control.append(caption);
      return control;
    };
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
    const targetControl = field(t('settings.index.target'));
    element.append(targetControl);
    this.targetSelector = this._register(new ManagementTargetSelect(targetControl, layout, hover,
      target => this.run(() => this.selectTarget(target)), error => this.notifications.error(error)));
    const scopeControl = field(t('settings.index.scope'));
    element.append(scopeControl);
    this.scopeMenu = this._register(new SearchDropdown(layout));
    this.scopeButton = document.createElement('button');
    this.scopeButton.type = 'button';
    this.scopeButton.className = 'settings-scope-button';
    this.scopeButton.setAttribute('aria-label', t('settings.category.scope'));
    this.scopeButton.setAttribute('aria-haspopup', 'listbox');
    this.scopeButton.setAttribute('aria-expanded', 'false');
    this.scopeCaption = document.createElement('span');
    const arrow = document.createElement('span');
    arrow.className = 'codicon codicon-chevron-down';
    arrow.setAttribute('aria-hidden', 'true');
    this.scopeButton.append(this.scopeCaption, arrow);
    scopeControl.append(this.scopeButton);
    this.scopeButton.onclick = () => this.openScopeMenu(this.scopeButton);
    this.rememberSource();
    this._register(this.categorySelector.onDidSelect(({ index }) => {
      const choice = compactCategories[index];
      this.run(() => this.openCategory(choice.category, choice.section));
    }));
    // 设置可以先于导航恢复。原 Gateway 目录快照填充两个选择器。
    this.ready = workspaceContext.ensureReady().then(() => {
      if (this._store.isDisposed) throw new CancellationError();
      const lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
      if (!this.lastLocation && !this.context.target) {
        this.chosenTarget = preferredSettingsTarget(this.storage);
        const preference = preferredScope(this.storage, this.chosenTarget);
        this.scope = preference?.scope ?? 'backend';
        this.workspaceId = preference?.workspaceId;
      }
      this.targetSelector.start(targets => {
        this.targets = targets;
        this.update();
      });
      return lifetime;
    });
    this._register(toDisposable(workspaceContext.subscribe(() => this.update())));
    this.ready.catch(error => { if (!this._store.isDisposed) this.notifications.error(error); });
    this.updateCategory();
    this.update();
  }
  private async findSection(): Promise<void> {
    const item = await this.quick.pick(compactCategories.map(choice => ({
      label: choice.text, description: choice.description,
      choice,
    })), { placeHolder: t('settings.index.placeholder'), matchOnDescription: true });
    if (item && !this._store.isDisposed) await this.openCategory(item.choice.category, item.choice.section);
  }
  renderScopePrompt(host: HTMLElement): void {
    const category = settingsCategories.find(item => item.id === this.category)!;
    const heading = document.createElement('strong');
    heading.textContent = t(category.label);
    const hint = document.createElement('span');
    hint.textContent = t(this.supportsSource ? 'settings.category.chooseWorkspace' : 'settings.category.unsupportedScope');
    host.replaceChildren(heading, hint);
    for (const scope of category.scopes) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = scope === 'workspace' ? t('settings.index.workspace') : t('settings.index.useScope', t(`settings.category.${scope}`));
      button.onclick = () => this.run(async () => {
        await this.ready;
        if (!button.isConnected || this._store.isDisposed) return;
        const target = this.currentTarget();
        if (scope !== 'workspace') return this.open(category.id, target, scope);
        this.openScopeMenu(button, true);
      });
      host.append(button);
    }
  }
  get selected(): SettingsCategory { return this.category; }
  get selectedGroup(): AgentSharedGroup | undefined { return this.group; }
  get selectedNode(): SettingsTreeGroupElement { return this.nodes[settingsCategories.findIndex(item => item.id === this.category)]; }
  groupId(id: string): string | undefined { return this.nodeGroups.get(id)?.groupId; }
  navigationNode(id?: string): SettingsTreeGroupElement | undefined {
    id ??= compactCategories.find(item => item.category === this.category)?.section;
    if (!id) return undefined;
    return this.tocGroups.get(`backyard.settings.navigation.${this.category}.${id}`);
  }
  private workspaces(target: ManagementTarget) {
    return workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
  }
  rememberSource(): void {
    const source = this.context.target;
    if (!source) return;
    this.scopeMenu.close();
    this.chosenTarget = undefined;
    this.lastLocation = source.location;
    const uri = 'source_baseline' in source.document ? source.document.source_baseline[source.location.source_key]?.uri : undefined;
    this.scope = settingsSourceScope(source.location, { layer: source.document.layer, uri });
    this.workspaceId = this.scope === 'workspace' ? source.location.workspace_id : undefined;
    this.update();
  }
  get supportsSource(): boolean { return isLocalSettingsCategory(this.category) || this.accepts(this.category, this.scope); }
  private accepts(category: SettingsCategory, scope: SettingsScope): boolean {
    return settingsCategories.some(item => item.id === category && (item.scopes as readonly SettingsScope[]).includes(scope));
  }
  private currentTarget(): ManagementTarget {
    const location = this.lastLocation;
    const target = location ? { ...managementGateway('settings', location.gateway_id), gateway_connection_id: location.gateway_connection_id }
      : this.chosenTarget ?? preferredSettingsTarget(this.storage);
    return this.targets.find(item => gatewayRequestKey(item) === gatewayRequestKey(target)) ?? target;
  }
  setCategory(category: SettingsCategory, group?: AgentSharedGroup, section?: string): void {
    this.category = category; this.group = group; this.updateCategory(section ?? group);
  }
  setNarrow(narrow: boolean): void { this.categoryControl.hidden = !narrow; }
  categoryForNode(element: SettingsTreeGroupElement | null) {
    const id = element && (settingsCategories.find(category => `backyard.settings.category.${category.id}` === element.id)?.id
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
  decorate(root: SettingsTreeGroupElement, children: (group: SettingsTreeGroupElement) => Iterable<ITreeElement<SettingsTreeGroupElement>>): IObjectTreeElement<SettingsTreeGroupElement>[] {
    this.currentRoot = root;
    // 导航节点只保存名称与身份；来源模型只用于右侧过滤。
    const nodeFor = (category: SettingsCategory, groupId: string, label: string, level: number): SettingsTreeGroupElement => {
      const id = `backyard.settings.navigation.${category}.${groupId}`;
      let node = this.tocGroups.get(id);
      if (!node) {
        node = this._register(new SettingsTreeGroupElement(id, undefined, label, level, false));
        this.tocGroups.set(id, node);
        this.nodeGroups.set(id, { category, groupId });
      }
      return node;
    };
    const groups = root.children.filter((child): child is SettingsTreeGroupElement => child instanceof SettingsTreeGroupElement);
    const pluginGroups = new Set(this.context.target?.groups.filter(group => group.extensionInfo).map(group => group.id));
    const members = (id: SettingsCategory, names: readonly string[]) => groups.filter(child => names.includes(child.id)
      || id === 'plugins' && pluginGroups.has(child.id)
      || id === 'runtime' && ((child.id === 'resources' && this.scope === 'gateway')
        || !pluginGroups.has(child.id) && !settingsCategories.some(category => (category.groups as readonly string[]).includes(child.id))));
    return this.nodes.map((element, index) => {
      const { id, groups: names } = settingsCategories[index];
      const matching = members(id, names);
      element.children = id === this.category ? matching : [];
      const stable = settingsSections(settingsCategories[index]).map(name => nodeFor(id, name, settingsGroupLabel(name), 1));
      return {
        element, children: stable.map(group => ({ element: group, children: children(group) })),
        collapsed: id === 'client' ? ObjectTreeElementCollapseState.PreserveOrExpanded : undefined,
      };
    });
  }
  get filter(): SettingsTreeGroupElement | undefined { return isLocalSettingsCategory(this.category) ? undefined : this.selectedNode; }
  private updateCategory(section?: string): void {
    const index = compactCategories.findIndex(item => item.category === this.category && item.section === section);
    this.categorySelector.setOptions(compactCategories, index === -1 ? compactCategories.findIndex(item => item.category === this.category) : index);
  }
  private update(): void {
    this.scopeButton.disabled = !this.targets.length;
    if (!this.targets.length) {
      this.scopeCaption.textContent = t('settings.category.loadingTarget');
      this.scopeMenu.close();
      return;
    }
    const target = this.currentTarget();
    this.targetSelector.setCurrent(target);
    const workspaces = this.workspaces(target);
    const selected = workspaces.find(workspace => workspace.workspace_id === this.workspaceId);
    this.scopeCaption.textContent = this.scope === 'workspace'
      ? (selected && workspaceLabels(workspaces)(selected))
        ?? t(workspaces.length ? 'quickAccess.chooseWorkspace' : 'settings.category.noWorkspaces')
      : t(`settings.category.${this.scope}`);
    this.scopeButton.setAttribute('aria-description', this.scopeCaption.textContent);
  }
  private openScopeMenu(anchor: HTMLButtonElement, workspacesOnly = false): void {
    const target = this.currentTarget();
    const category = this.category;
    const fixed: ScopeChoice[] = workspacesOnly ? [] : (['gateway', 'backend'] as const).map(scope => ({
      id: scope, scope, label: t(`settings.category.${scope}`),
    }));
    const workspaces = this.workspaces(target);
    const label = workspaceLabels(workspaces);
    this.scopeMenu.toggle<ScopeChoice>(anchor, {
      label: t('settings.category.scope'), searchLabel: t('workbench.workspace.search'),
      fixed,
      items: workspaces.map(workspace => ({
        id: workspace.workspace_id, scope: 'workspace', workspaceId: workspace.workspace_id, label: label(workspace),
      })),
      selected: this.scope === 'workspace' ? this.workspaceId : this.scope,
      onSelect: choice => {
        if (choice.scope === this.scope && choice.workspaceId === this.workspaceId) return;
        this.run(async () => {
          if (gatewayRequestKey(target) !== gatewayRequestKey(this.currentTarget()) || category !== this.category
            || choice.workspaceId && !this.workspaces(target).some(workspace => workspace.workspace_id === choice.workspaceId)) {
            throw new Error(t('workbench.managementTarget.accessChanged'));
          }
          await this.open(category, target, choice.scope, choice.workspaceId);
        });
      },
    });
  }
  private run(action: () => Promise<void>): void {
    action().catch(error => { if (!this._store.isDisposed && !isCancellationError(error)) this.notifications.error(error); })
      .finally(() => { if (!this._store.isDisposed) this.update(); });
  }
  async openImportDestination(): Promise<boolean> {
    const origin = this.context.target;
    const target = this.currentTarget();
    const workspaces = this.workspaces(target);
    if (!workspaces.length) throw new Error(t('plugins.noWorkspaces'));
    const name = workspaceLabels(workspaces);
    const choice = await this.quick.pick([
      { label: t('settings.category.backend'), workspaceId: undefined },
      ...workspaces.map(workspace => ({ label: name(workspace), workspaceId: workspace.workspace_id })),
    ], { title: t('configuration.sync.pickDestination'), placeHolder: target.name, ignoreFocusLost: true });
    if (!choice || this._store.isDisposed) return false;
    if (this.category !== 'userData' || this.context.target !== origin || gatewayRequestKey(target) !== gatewayRequestKey(this.currentTarget())) {
      throw new Error(t('configuration.sync.changed'));
    }
    await this.open('providers', target, choice.workspaceId ? 'workspace' : 'backend', choice.workspaceId);
    const destination = this.context.target;
    return !this._store.isDisposed && this.selected === 'providers' && !!destination?.document.writable
      && gatewayRequestKey(destination.location) === gatewayRequestKey(target)
      && (!choice.workspaceId || destination.location.workspace_id === choice.workspaceId);
  }
  async openCategory(category: SettingsCategory, section?: string): Promise<void> {
    if (section === compactCategories.find(item => item.category === category)?.section) section = undefined;
    this.opening.value?.cancel();
    await this.ready;
    if (this._store.isDisposed) return;
    const activeSource = Boolean(this.context.target);
    const needsSource = this.accepts(category, this.scope) && (this.scope !== 'workspace' || Boolean(this.workspaceId));
    if (needsSource !== activeSource) {
      await this.open(category, undefined, this.scope, this.workspaceId, false, section);
      return;
    }
    this.setCategory(category);
    this.changed(section ?? null);
  }
  private selectTarget(target: ManagementTarget): Promise<void> {
    const selection = preferredScope(this.storage, target);
    return this.open(this.category, target, selection?.scope ?? 'backend', selection?.workspaceId, true, undefined, !selection);
  }
  private async open(category: SettingsCategory, target: ManagementTarget | undefined, scope: SettingsScope, workspaceId?: string, select = true, section?: string, firstVisit = false): Promise<void> {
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
      const initialDefault = firstVisit || (!select && !previous && scope === 'backend' && !preferredScope(this.storage, target));
      const workspace = scope === 'gateway' || (scope === 'workspace' && !workspaceId) ? undefined : workspaceId
        ?? (sameTarget ? previous.workspace_id : undefined)
        ?? (this.workspaces(target).length ? managementWorkspace('settings', target).workspace_id : undefined);
      let captured: Awaited<ReturnType<typeof captureSettingsLocation>>;
      if (this.accepts(category, scope) && (scope === 'gateway' || workspace)) {
        const retained = !select && sameTarget && (scope !== 'workspace' || workspaceId === previous.workspace_id);
        captured = await captureSettingsLocation(this.parent, request.token, target, {
          workspace_id: workspace, source_key: retained ? previous.source_key : undefined,
          source_scope: initialDefault ? 'default' : scope,
        });
        lifetime.check();
        if (!captured || request.token.isCancellationRequested || this._store.isDisposed) return;
      }
      // 分类导航保持原范围；只有用户明确选取范围时才切换。
      if (this.context.target || captured) {
        await this.bindSource(captured?.location, captured?.document, request.token, category, select ? undefined : section ?? null);
        if (request.token.isCancellationRequested || this._store.isDisposed) return;
      }
      if (select) {
        this.chosenTarget = target;
        this.scope = scope;
        this.workspaceId = workspaceId;
        this.lastLocation = captured?.location;
        if (initialDefault && captured) this.rememberSource();
        selectManagementTarget('settings', target, workspace);
        rememberScope(this.storage, target, this.scope, this.workspaceId);
        this.update();
      } else if (initialDefault && captured) this.rememberSource();
      else if (captured) this.lastLocation = captured.location;
      this.setCategory(category, group);
      this.changed(select ? undefined : section ?? null);
    } finally { progress.done(); }
  }
  override dispose(): void {
    this.opening.value?.cancel();
    super.dispose();
  }
}
