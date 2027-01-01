import { join, resolve } from 'node:path';

export const settingsEditorSourcePaths = [
  'src/vs/workbench/services/preferences/common/preferencesEditorInput.ts',
  'src/vs/workbench/contrib/preferences/browser/preferences.contribution.ts',
  'src/vs/workbench/contrib/preferences/browser/settingsEditor2.ts',
  'src/vs/workbench/services/preferences/browser/preferencesService.ts',
  'src/vs/workbench/contrib/preferences/browser/settingsLayout.ts',
  'src/vs/workbench/contrib/files/browser/editors/fileEditorHandler.ts',
  'src/vs/workbench/contrib/preferences/browser/tocTree.ts',
];
function section(source, start, end, replacement, replaceOnce) {
  const from = source.indexOf(start), to = source.indexOf(end, from + start.length);
  if (from < 0 || to < 0) throw new Error(`设置转换锚点缺失：${start}`);
  return replaceOnce(source, source.slice(from, to), replacement);
}

/** 业务设置沿原 SettingsEditor 和文本文件来源；窗口展示配置保留原服务。 */
export function transformSettingsEditor(root, path, contents, replaceOnce) {
  const paths = settingsEditorSourcePaths.map(value => join(root, 'upstream', value));
  const editor = JSON.stringify(resolve(root, 'src/settings/sources/editor.js'));
  const scope = JSON.stringify(resolve(root, 'src/settings/scope.js'));
  const sourceEditor = JSON.stringify(resolve(root, 'src/settings/sources/sourceEditor.js'));
  if (path === paths[6]) {
    contents = `import { settingsCategory } from ${JSON.stringify(resolve(root, 'src/settings/categories.js'))};
import { t } from ${JSON.stringify(resolve(root, '../shared/core/i18n/index.js'))};
` + contents;
    contents = replaceOnce(contents, 'return 22;', 'return 28;');
    return section(contents, '\t\ttemplate.labelElement.textContent = label;', '\n\t\tif (count)', `    const category = settingsCategory(element.id);
    DOM.clearNode(template.labelElement);
    if (category) DOM.append(template.labelElement, $('.codicon.codicon-' + category.icon, { 'aria-hidden': 'true' }));
    DOM.append(template.labelElement, $('span')).textContent = label;
    template.elementDisposables.add(this._hoverService.setupDelayedHover(template.labelElement,
      { content: category ? label + ' · ' + t('settings.index.' + category.id) : label }));
`, replaceOnce);
  }
  if (path === paths[5]) {
    contents = replaceOnce(contents, '@IFileService private readonly fileService: IFileService\n',
      '@IFileService private readonly fileService: IFileService,\n\t\t@IInstantiationService private readonly instantiationService: IInstantiationService\n');
    contents = replaceOnce(contents, 'return isEqual(workingCopy.resource, editor.resource);', `return isEqual(workingCopy.resource, editor.resource) ||
      editor instanceof SettingsEditor2Input && editor.hasConfigurationSource(workingCopy.resource);`);
    contents = replaceOnce(contents, 'return this.textEditorService.createTextEditor({ resource: workingCopy.resource, forceFile: true });', `if (workingCopy.resource.scheme === configSourceScheme) {
      const { target, sourceKey } = sourceLocation(workingCopy.resource);
      return this.instantiationService.createInstance(SettingsEditor2Input,
        { ...target, version: 2, source_key: sourceKey, name: target.gateway_id }, undefined);
    }
    return this.textEditorService.createTextEditor({ resource: workingCopy.resource, forceFile: true });`);
    return `import { SettingsEditor2Input } from '../../../../services/preferences/common/preferencesEditorInput.js';\nimport { configSourceScheme, sourceLocation } from ${sourceEditor};\n` + contents;
  }
  if (path === paths[4]) {
    contents = `import { t } from ${JSON.stringify(resolve(root, '../shared/core/i18n/index.js'))};\n` + contents;
    contents = section(contents, 'const COMMONLY_USED_SETTINGS:', 'export function getCommonlyUsedData', `const COMMONLY_USED_SETTINGS = [
  'editor.fontSize', 'editor.fontFamily', 'editor.wordWrap', 'editor.tabSize',
  'files.autoSave', 'editor.formatOnSave', 'editor.defaultFormatter',
];

`, replaceOnce);
    contents = replaceOnce(contents, `label: localize('commonlyUsed', "Commonly Used"),`, "label: t('settings.client.editor'),");
    // 先由原细分类消费，再把同一类别的新设置放入父类；未知类别仍报告遗漏。
    contents = replaceOnce(contents, "settings: ['workbench.*'],", "settings: ['workbench.*', 'onboarding.*', 'backyard.*'],");
    contents = replaceOnce(contents, "label: localize('chat', \"Chat\"),", "label: localize('chat', \"Chat\"),\n\t\t\tsettings: ['chat.*', 'sessions.chat*', 'agents.voice.*', 'dictation.*', 'github.copilot.chat.*', 'imageCarousel.chat.*'],");
    return replaceOnce(contents, "settings: ['explorer.*', 'outline.*']", "settings: ['explorer.*', 'outline.*', 'imageCarousel.explorer*', 'mediaPreview.*']");
  }
  if (path === paths[0]) {
    const i18n = JSON.stringify(resolve(root, '../shared/core/i18n/index.js'));
    contents = `import { CancellationToken } from '../../../../base/common/cancellation.js';
import { CancellationError } from '../../../../base/common/errors.js';
import { DisposableStore, MutableDisposable, toDisposable } from '../../../../base/common/lifecycle.js';
import { IInstantiationService } from '../../../../platform/instantiation/common/instantiation.js';
import { ServiceCollection } from '../../../../platform/instantiation/common/serviceCollection.js';
import { SaveReason, type ISaveOptions } from '../../../common/editor.js';
import { parseSettingsLocation, prepareSettingsPane, settingsEditorIdentity, type SourceSettings } from ${editor};
import { ITargetSettingsContext, type TargetSettingsLocation } from ${scope};
import { IFileService } from '../../../../platform/files/common/files.js';
import { configSourceEditorUri, configSourceFiles } from ${sourceEditor};
import type { SourceDocument } from ${JSON.stringify(resolve(root, 'src/settings/sources/sourceOwner.js'))};
import { t } from ${i18n};
` + contents;
    contents = section(contents, 'export class SettingsEditor2Input extends EditorInput {', 'const PreferencesEditorIcon =', `export class SettingsEditor2Input extends EditorInput {
  static readonly ID: string = 'workbench.input.settings2';
  readonly resource: URI;
  private settingsLocation: TargetSettingsLocation | undefined;
  get location(): TargetSettingsLocation | undefined { return this.settingsLocation; }
  private settingsModel: Settings2EditorModel | undefined;
  private readonly sources = new Map<IInstantiationService, Map<string, { source: SourceSettings; model: Settings2EditorModel; lifetime: DisposableStore }>>();
  private readonly paneLifetimes = new WeakMap<IInstantiationService, DisposableStore>();
  private readonly recoveryPane = this._register(new MutableDisposable<DisposableStore>());
  private readonly writers = new Map<number, { currentSource(): SourceSettings | undefined; pending(): boolean; save(): Promise<void>; revert(): Promise<void> }>();

  constructor(location: TargetSettingsLocation | undefined, private initialContext: SourceDocument | undefined,
    @IPreferencesService private readonly preferencesService: IPreferencesService,
    @IInstantiationService private readonly instantiationService: IInstantiationService) {
    super();
    this.settingsLocation = location && parseSettingsLocation(location);
    this.resource = URI.from({ scheme: Schemas.vscodeSettings, path: 'settingseditor',
      query: this.location ? settingsEditorIdentity(this.location) : '' });
    this.settingsModel = this.location ? undefined : preferencesService.createSettings2EditorModel();
  }

  override get editorPaneScope(): EditorInput | undefined { return this; }

  override async prepareEditorPane(parent: IInstantiationService, disposables: DisposableStore, token: CancellationToken): Promise<IInstantiationService> {
    const context: ITargetSettingsContext = { _serviceBrand: undefined, target: undefined };
    const child = parent.createChild(new ServiceCollection([ITargetSettingsContext, context]), disposables);
    this.sources.set(child, new Map());
    this.paneLifetimes.set(child, disposables);
    disposables.add(toDisposable(() => { this.sources.delete(child); this.paneLifetimes.delete(child); }));
    if (this.location) await this.selectSource(child, this.location, this.initialContext, token);
    this.initialContext = undefined;
    if (disposables !== this.recoveryPane.value) this.recoveryPane.clear();
    return child;
  }

  /** 分类与范围只重绑当前 Pane；原来源模型持续持有草稿、撤销和保存身份。 */
  async selectSource(services: IInstantiationService, location: TargetSettingsLocation | undefined,
    document: SourceDocument | undefined, token: CancellationToken): Promise<void> {
    const context = services.invokeFunction(accessor => accessor.get(ITargetSettingsContext));
    const bindings = this.sources.get(services), lifetime = this.paneLifetimes.get(services);
    if (!bindings || !lifetime || lifetime.isDisposed) throw new CancellationError();
    let binding = location ? bindings.get(settingsEditorIdentity(location)) : undefined;
    if (location && (!binding || binding.source.location.gateway_connection_id !== location.gateway_connection_id)) {
      const preparation = new DisposableStore();
      try {
        const child = await prepareSettingsPane(services, location, document, preparation, token);
        if (token.isCancellationRequested || lifetime.isDisposed || this.isDisposed()) throw new CancellationError();
        const source = child.invokeFunction(accessor => accessor.get(ITargetSettingsContext)).target!;
        const model = preparation.add(source.createModel(child));
        if (binding) lifetime.delete(binding.lifetime);
        binding = { source, model, lifetime: preparation };
        bindings.set(settingsEditorIdentity(location), binding);
        preparation.add(source.onDidChange(() => this.notifySettingsDirty()));
        lifetime.add(preparation);
      } catch (error) { preparation.dispose(); throw error; }
    } else if (location && document && !token.isCancellationRequested) {
      // 复用已打开的来源也要接收本次回读，文件服务统一判断可用的基线。
      const files = services.invokeFunction(accessor => accessor.get(IFileService));
      configSourceFiles(files).prepareEditor(location, location.source_key, document);
    }
    if (context.target !== binding?.source) {
      context.target?.setVisible(false);
      context.target = binding?.source;
    }
    context.target?.setVisible(true);
    if (!binding) this.settingsModel ??= this.preferencesService.createSettings2EditorModel();
    this.notifySettingsDirty();
  }

  override matches(other: EditorInput | IUntypedEditorInput): boolean {
    return super.matches(other) || other instanceof SettingsEditor2Input && isEqual(this.resource, other.resource);
  }
  override get typeId(): string { return SettingsEditor2Input.ID; }
  // 来源由各 Pane 的范围栏显示；共享 Input 的标签不绑定最初打开的来源。
  override getName(): string { return t('workbench.settings.editorName'); }
  override getIcon(): ThemeIcon { return SettingsEditorIcon; }
  hasConfigurationSource(resource: URI): boolean {
    if (this.location && isEqual(resource, configSourceEditorUri(this.location, this.location.source_key))) return true;
    for (const bindings of this.sources.values()) {
      for (const { source } of bindings.values()) if (isEqual(resource, source.resource)) return true;
    }
    return false;
  }
  override async resolve(services?: IInstantiationService): Promise<Settings2EditorModel> {
    // 启动时原备份处理器会先解析后台标签，随后实际 Pane 接管同一文本模型。
    if (!services && this.location) {
      const identity = settingsEditorIdentity(this.location);
      for (const bindings of this.sources.values()) {
        const binding = bindings.get(identity);
        if (binding) return binding.model;
      }
      const recovery = this.recoveryPane.value = new DisposableStore();
      try {
        services = await this.prepareEditorPane(this.instantiationService, recovery, CancellationToken.None);
        services.invokeFunction(accessor => accessor.get(ITargetSettingsContext)).target?.setVisible(false);
      } catch (error) {
        recovery.dispose();
        throw error;
      }
    }
    const source = services?.invokeFunction(accessor => accessor.get(ITargetSettingsContext)).target;
    const model = services && source ? this.sources.get(services)?.get(settingsEditorIdentity(source.location))?.model : this.settingsModel;
    if (!model) throw new Error('设置模型尚未绑定当前编辑器组');
    return model;
  }
  currentSettingsLocation(group: number): TargetSettingsLocation | undefined {
    const writer = this.writers.get(group);
    return writer ? writer.currentSource()?.location : this.location;
  }

  registerSettingsWriter(group: number, writer: { currentSource(): SourceSettings | undefined; pending(): boolean; save(): Promise<void>; revert(): Promise<void> }) {
    this.writers.set(group, writer);
    return toDisposable(() => { if (this.writers.get(group) === writer) this.writers.delete(group); });
  }
  notifySettingsDirty(): void { this._onDidChangeDirty.fire(); }
  override isDirty(): boolean { return [...this.writers.values()].some(writer => writer.pending()) || [...this.sources.values()].some(bindings => [...bindings.values()].some(({ source }) => source.model.isDirty())); }
  override async save(group: number, options?: ISaveOptions): Promise<EditorInput | undefined> {
    const writer = this.writers.get(group);
    const current = writer?.currentSource()?.model;
    // 原生 Ctrl+S 携带 force；全部保存和关闭时确认保存仍结清此输入保留的草稿。
    const models = options?.force ? (current?.isDirty() ? [current] : [])
      : [...new Set([...this.sources.values()].flatMap(bindings => [...bindings.values()].map(({ source }) => source.model)))].filter(model => model.isDirty());
    if (models.length && options?.reason !== SaveReason.EXPLICIT) return undefined;
    const writers = options?.force ? (writer ? [writer] : []) : [...this.writers.values()];
    await Promise.all(writers.map(writer => writer.save()));
    for (const model of models) if (model.isDirty() && !await model.save()) throw new Error('配置来源未保存，草稿仍保留');
    return this;
  }
  override async revert(): Promise<void> {
    await Promise.all([...this.writers.values()].map(writer => writer.revert()));
    for (const bindings of this.sources.values()) for (const { source } of bindings.values()) await source.model.revert();
    this.notifySettingsDirty();
  }
  override dispose(): void {
    super.dispose();
    this.settingsModel?.dispose();
  }
}

`, replaceOnce);
  }
  if (path === paths[3]) {
    contents = replaceOnce(contents, 'new SettingsEditor2Input(this)', 'new SettingsEditor2Input(undefined, undefined, this, this.instantiationService)');
    contents = replaceOnce(contents, 'return Promise.reject(null);', 'return Promise.resolve(undefined);');
  }
  if (path === paths[1]) {
    // 恢复出的设置编辑器可立即切 JSON，命令注册不能等其它来源恢复完成。
    contents = replaceOnce(contents, 'SettingsEditorTitleContribution, WorkbenchPhase.AfterRestored);',
      'SettingsEditorTitleContribution, WorkbenchPhase.BlockRestore);');
    contents = `import { parseSettingsLocation, settingsHistoryLocation } from ${editor};\n` + contents;
    contents = replaceOnce(contents, 'const commandId = `_workbench.openFolderSettings.${folder.uri.toString()}`;',
      `const settingsResource = this.preferencesService.getFolderSettingsResource(folder.uri);
			if (!settingsResource) continue;
			const commandId = \`_workbench.openFolderSettings.\${folder.uri.toString()}\`;`);
    contents = replaceOnce(contents, 'this.preferencesService.getFolderSettingsResource(folder.uri)!.toString()', 'settingsResource.toString()');
    contents = section(contents, '\tserialize(input: SettingsEditor2Input): string {', '\n}\n\nRegistry.as<IEditorFactoryRegistry>', `  serialize(input: SettingsEditor2Input): string {
    return input.location ? JSON.stringify(settingsHistoryLocation(input.location)) : '';
  }
  deserialize(instantiationService: IInstantiationService, serialized: string): SettingsEditor2Input {
    return instantiationService.createInstance(SettingsEditor2Input, serialized ? settingsHistoryLocation(parseSettingsLocation(JSON.parse(serialized))) : undefined, undefined);
  }
`, replaceOnce);
  }
  if (path === paths[2]) {
    // 业务目录按自身范围保留不可用分类，原生布局的首个非空分类并不属于装饰后的树。
    contents = replaceOnce(contents, '\t\t\tthis.refreshTOCTree();\n\t\t\tthis.selectCategoryWithSettings();\n', '\t\t\tthis.refreshTOCTree();\n');
    contents = section(contents, '\t/**\n\t * Selects the first category of the table of contents', '\tprivate updateModifiedLabelForKey(', '', replaceOnce);
    // 原生 Pane 与内部 SplitView 共用最小宽度，窄窗口不能继续撑出 500px 正文。
    contents = replaceOnce(contents, '\tprivate static EDITOR_MIN_WIDTH: number = 500;', '\tprivate static EDITOR_MIN_WIDTH: number = 320;');
    contents = `import { t } from ${JSON.stringify(resolve(root, '../shared/core/i18n/index.js'))};
import { ITargetSettingsContext, type TargetSettingsLocation } from ${scope};
import type { SourceDocument } from ${JSON.stringify(resolve(root, 'src/settings/sources/sourceOwner.js'))};
import { settingsHistoryLocation, type SettingsSourceSelection } from ${editor};
import { SettingsContextHeader } from ${JSON.stringify(resolve(root, 'src/settings/header.js'))};
import { ConfigurationEntityView, type DefinitionEditorOptions } from ${JSON.stringify(resolve(root, 'src/settings/models/entities.js'))};
import { SettingsCategoryNavigation } from ${JSON.stringify(resolve(root, 'src/settings/navigation.js'))};
import { SettingsManagementView, type ManagementViewState } from ${JSON.stringify(resolve(root, 'src/settings/management/management.js'))};
import { agentSharedGroups, isAppearanceSection, isLocalSettingsCategory, settingsCategory, type AgentSharedGroup, type SettingsCategory } from ${JSON.stringify(resolve(root, 'src/settings/categories.js'))};
import { INotificationService } from '../../../../platform/notification/common/notification.js';
import { IEditorService } from '../../../services/editor/common/editorService.js';
import { CancellationError } from '../../../../base/common/errors.js';
` + contents;
    contents = replaceOnce(contents, 'export class SettingsEditor2 extends EditorPane {', `interface PendingSettingsUpdate {
  key: string; value: unknown; languageFilter: string | undefined; manualReset: boolean;
  scope: ConfigurationScope | undefined; destination: ISettingUpdateDestination; inFlight: boolean;
}
export class SettingsEditor2 extends EditorPane {`);
    contents = replaceOnce(contents, '\tprivate pendingSettingUpdate: { key: string; value: unknown; languageFilter: string | undefined } | null = null;', `  private readonly pendingSettingUpdates = new Map<string, PendingSettingsUpdate>();
  private pendingSettingWrite: Promise<void> | undefined;
  private settingsWriterInput: SettingsEditor2Input | undefined;
  private settingsContextHeader: SettingsContextHeader | undefined;
  private settingsNavigation!: SettingsCategoryNavigation;
  private settingsSourceHeader!: HTMLElement;
  private windowSettingsTarget: SettingsTarget | undefined;
  private renderedSettingsCategory: SettingsCategory | undefined;
  private settingsSection: string | undefined;
  private settingsKey: string | undefined;
  private searchingSettings = false;
  private scopePrompt!: HTMLElement;
  private readonly settingsHeaderLifetime = this._register(new DisposableStore());
  private entityView: ConfigurationEntityView | undefined;
  private entityContainer!: HTMLElement;
  private entityKind: DefinitionEditorOptions['definitionKind'];
  private managementView!: SettingsManagementView;`);
    contents = replaceOnce(contents, '\t\tthis.createSettingsTree(this.settingsTreeContainer);', `
    this.rootElement.classList.add('backyard-settings');
    this.tocTree.updateOptions({ expandOnlyOnTwistieClick: true });
    this.settingsNavigation = this._register(this.instantiationService.createInstance(SettingsCategoryNavigation,
      DOM.append(this.headerContainer.querySelector<HTMLElement>('.settings-header-controls')!, DOM.$('div')),
      DOM.append(this.headerContainer, DOM.$('.settings-compact-navigation')), () => this.flushSettingsUpdates(),
      section => {
        const category = this.settingsNavigation.selected;
        const same = this.renderedSettingsCategory === category;
        if (!same || section !== undefined) this.leaveSettingsSearch();
        this.showCategory(category, undefined, {
          ...this.settingsSectionOptions(category, section === undefined && same ? this.settingsSection ?? this.settingsNavigation.selectedGroup : section ?? undefined),
          settingsKey: same && section === undefined ? this.settingsKey : undefined,
        });
      },
      (location, document, token, category, section) => this.switchSettingsSource(location, document, token, category, section)));
    this.settingsTreeContainer.prepend(this.headerContainer.querySelector<HTMLElement>('.settings-target-container')!);
    this.settingsSourceHeader = DOM.append(this.settingsTreeContainer, DOM.$('div'));
    this.createSettingsTree(this.settingsTreeContainer);
    this.settingsTreeContainer.append(this.noResultsMessage);
    this.scopePrompt = DOM.append(this.settingsTreeContainer, DOM.$('p.settings-workspace-prompt', { role: 'status' }));
    DOM.append(this.settingsTreeContainer, DOM.$('p.settings-section-prompt', { role: 'status' })).textContent = t('settings.category.unavailableSection');
    this.entityContainer = DOM.append(this.settingsTreeContainer, DOM.$('div'));
    this.entityContainer.style.cssText = 'display:none;min-height:0';
    this.managementView = this._register(this.instantiationService.createInstance(SettingsManagementView,
      DOM.append(this.settingsTreeContainer, DOM.$('div')),
      (active: boolean) => {
        const wasActive = this.rootElement.classList.contains('backyard-settings-management');
        this.settingsTree.getHTMLElement().style.display = (active || this.entityKind) && !this.searchingSettings ? 'none' : '';
        this.entityContainer.style.display = !active && this.entityKind && !this.searchingSettings ? 'block' : 'none';
        this.rootElement.classList.toggle('backyard-settings-management', active);
        if (!active && wasActive) this.refreshTree();
        if (this.dimension) this.layoutSplitView(this.dimension);
      },
      () => {
        const options: ISettingsEditorOptions & DefinitionEditorOptions = {
          settingsCategory: 'client', settingsSection: 'appearance', revealAppearance: 'images',
        };
        this._setOptions(options);
      },
      async () => {
        if (await this.settingsNavigation.openImportDestination()) {
          if (!this.entityView) throw new Error(t('configuration.sync.changed'));
          await this.entityView.importDefinitions();
        }
      },
      (category: SettingsCategory) => this.settingsNavigation.openCategory(category),
      () => { if (this.dimension) this.layoutSplitView(this.dimension); }));`);
    contents = replaceOnce(contents, '\t\t\t\tthis.settingsTree.layout(height, width);', `
        const controls = this.settingsTreeContainer.querySelector<HTMLElement>('.settings-target-container');
        const available = height === undefined ? undefined : Math.max(0, height - this.settingsSourceHeader.offsetHeight - (controls?.offsetHeight ?? 0));
        if (available !== undefined) this.entityContainer.style.height = available + 'px';
        if (this.isSettingsTreeVisible()) this.settingsTree.layout(available === undefined ? available : Math.max(0, available - (this.searchingSettings ? 0 : this.managementView.headerHeight)), width);`);
    contents = replaceOnce(contents, '\t\t\t\tthis.settingsTree.updateElementHeight(element, height);',
      '\t\t\t\tif (this.isSettingsTreeVisible()) this.settingsTree.updateElementHeight(element, height);');
    contents = replaceOnce(contents, '\t\tif (this.isVisible()\n\t\t\t&& this.settingsTree.hasElement(element)',
      '\t\tif (this.isSettingsTreeVisible()\n\t\t\t&& this.settingsTree.hasElement(element)');
    contents = replaceOnce(contents, '\t\tif (this.isVisible() && this.currentSettingsModel) {',
      '\t\tif (this.isSettingsTreeVisible() && this.currentSettingsModel) {');
    contents = replaceOnce(contents, '\tprivate refreshTree(): void {', `  private isSettingsTreeVisible(): boolean {
    return this.isVisible() && (this.searchingSettings || !this.entityKind && !this.managementView?.active);
  }

\tprivate refreshTree(): void {`);
    contents = section(contents, '\tprivate restoreCachedState():', '\toverride setOptions', `  private settingsViewSlot(resource: URI): [IEditorGroup, URI] {
    // 浮层组关闭即销毁；将浮层的阅读位置归给所在主编辑器组，与普通 Tab 分开。
    return this.editorGroupService.activeModalEditorPart?.groups.includes(this.group)
      ? [this.editorGroupService.mainPart.activeGroup, resource.with({ fragment: 'modal' })]
      : [this.group, resource];
  }

  override getViewState(): ISettingsEditor2State {
    const anchor = this.isSettingsTreeVisible() ? this.settingsTree.firstVisibleElement : undefined;
    const source = this.targetSettingsContext.target;
    return {
      settingsTarget: this.viewState.settingsTarget,
      searchQuery: this.searchingSettings ? this.searchWidget.getValue().trim() : '',
      settingsLocation: source && settingsHistoryLocation(source.location),
      settingsCategory: this.settingsNavigation.selected,
      settingsGroup: this.settingsNavigation.selectedGroup,
      settingsSection: this.settingsSection,
      settingsKey: this.settingsKey,
      settingsAnchor: anchor instanceof SettingsTreeSettingElement ? anchor.setting.key : undefined,
      sourceExpanded: this.settingsSourceHeader.querySelector('details')?.open,
      ...(this.entityKind ? this.entityView?.selection : {}),
      management: this.managementView.viewState,
    };
  }

  private rememberSettingsView(): void {
    if (this.input?.resource) this.editorMemento.saveEditorState(...this.settingsViewSlot(this.input.resource), this.getViewState());
  }

`, replaceOnce);
    contents = replaceOnce(contents, '\tprivate _setOptions(options: ISettingsEditorOptions): void {', `\tprivate _setOptions(options: ISettingsEditorOptions): void {
    const definition = options as ISettingsEditorOptions & DefinitionEditorOptions;
    if (definition.settingsCategory || definition.definitionKind) options = { ...options, focusSearch: false };
    const requestedCategory = definition.settingsCategory;
    if (requestedCategory && isLocalSettingsCategory(requestedCategory) && this.targetSettingsContext.target) {
      const input = this.input;
      const section = definition.settingsSection ?? (requestedCategory === 'client' && options.revealSetting ? 'editorAll' : undefined);
      void this.settingsNavigation.openCategory(requestedCategory, section).then(() => {
        if (this.input === input && this.settingsNavigation.selected === requestedCategory && !this.targetSettingsContext.target) {
          this._setOptions({ ...options, target: ConfigurationTarget.USER_LOCAL });
        }
      }).catch(error => { if (!isCancellationError(error)) this.notificationService.error(error); });
      return;
    }
    const restored = options.viewState as ISettingsEditor2State | undefined;
    const restoredCategory = settingsCategory('backyard.settings.category.' + restored?.settingsCategory)?.id;
    const category = definition.settingsCategory ?? definition.definitionKind ?? (options.query === undefined ? restoredCategory : undefined);
    if (definition.managementPage || definition.settingsSection || options.revealSetting?.key && definition.settingsCategory === 'client') this.leaveSettingsSearch();
    if (category) this.showCategory(category, definition.definitionId ?? (!definition.settingsCategory && !definition.definitionKind ? restored?.definitionId : undefined),
      definition.settingsCategory || definition.definitionKind
        ? { ...definition, settingsKey: definition.settingsCategory === 'client' ? options.revealSetting?.key : undefined }
        : restored, definition.settingsCategory || definition.definitionKind ? undefined : restored?.management);
    else if (options.query !== undefined) this.showDefinitions();
    else if (restored?.definitionKind) this.showDefinitions(restored.definitionKind, restored.definitionId, true, restored.definitionModelId);
    else this.showCategory(this.settingsNavigation.selected, undefined, { settingsGroup: this.settingsNavigation.selectedGroup, settingsSection: this.settingsSection });`);
    contents = replaceOnce(contents, '\t\tsuper.clearInput();', `    this.rememberSettingsView();
    this.searchingSettings = false;
    this.rootElement.classList.remove('backyard-settings-show-search');
    this.managementView.hide();
    if (this.entityView) {
      this.entityView.dispose(); this.entityView = undefined; this.entityKind = undefined;
      this.entityContainer.style.display = 'none'; this.settingsTree.getHTMLElement().style.display = '';
    }
\t\tsuper.clearInput();`);
    contents = section(contents, 'interface ISettingsEditor2State {', '\n}', `interface ISettingsEditor2State extends DefinitionEditorOptions {
  searchQuery: string;
  settingsTarget?: SettingsTarget;
  settingsLocation?: TargetSettingsLocation;
  settingsAnchor?: string;
  sourceExpanded?: boolean;
  management?: ManagementViewState;`, replaceOnce);
    contents = section(contents, '\t\tthis.saveSearchHistory();\n\t\tif (this.isVisible()) {', '\n\t\tsuper.saveState();', `\t\tthis.saveSearchHistory();
    if (this.isVisible()) this.rememberSettingsView();
`, replaceOnce);
    contents = replaceOnce(contents, '\t\tsuper.focus();\n\n\t\tif (this._currentFocusContext', '\t\tsuper.focus();\n    if (!this.searchingSettings && this.managementView.active) { this.managementView.focus(); return; }\n    if (!this.searchingSettings && this.entityKind) { this.entityView?.focus(); return; }\n\n\t\tif (this._currentFocusContext');
    contents = replaceOnce(contents, '\tprivate layoutSplitView(dimension: DOM.Dimension): void {', `  private updateSettingsSourceHeader(expanded = this.settingsSourceHeader.querySelector('details')?.open ?? false): void {
    this.settingsHeaderLifetime.clear();
    DOM.clearNode(this.settingsSourceHeader);
    this.settingsContextHeader = this.settingsHeaderLifetime.add(this.instantiationService.createInstance(SettingsContextHeader,
      this.settingsSourceHeader, () => { if (this.dimension) this.layoutSplitView(this.dimension); }));
    const details = this.settingsSourceHeader.querySelector('details');
    if (details) details.open = expanded;
  }

  private async switchSettingsSource(location: TargetSettingsLocation | undefined, document: SourceDocument | undefined, token: CancellationToken, category: SettingsCategory, section?: string | null): Promise<void> {
    const input = this.input;
    if (!(input instanceof SettingsEditor2Input)) throw new CancellationError();
    if (!this.targetSettingsContext.target) this.windowSettingsTarget = this.settingsTargetsWidget.settingsTarget ?? undefined;
    this.cancelSettingsSearch();
    await input.selectSource(this.instantiationService, location, document, token);
    if (token.isCancellationRequested || this.input !== input) throw new CancellationError();
    const sameCategory = this.settingsNavigation.selected === category;
    const selection = sameCategory ? this.entityView?.selection : undefined;
    this.searchResultModel = null;
    this.settingsTreeModel.clear();
    this.viewState.categoryFilter = undefined;
    this.viewState.settingsTarget = this.targetSettingsContext.target ? ConfigurationTarget.USER_REMOTE : this.windowSettingsTarget ?? ConfigurationTarget.USER_LOCAL;
    this.settingsTargetsWidget.settingsTarget = this.viewState.settingsTarget;
    const target = this.viewState.settingsTarget;
    const options: ISettingsEditorOptions & DefinitionEditorOptions = { ...selection,
      ...(URI.isUri(target) ? { folderUri: target } : { target }), settingsCategory: category,
      ...this.settingsSectionOptions(category, section === undefined && sameCategory ? this.settingsSection ?? this.settingsNavigation.selectedGroup : section ?? undefined) };
    await this.setInput(input, options, {}, token);
  }

  private showCategory(category: SettingsCategory, id?: string, options: DefinitionEditorOptions = {}, management?: ManagementViewState): void {
    const previous = this.entityView?.selection;
    const selection = previous?.definitionKind === category ? previous : undefined;
    id ??= selection?.definitionId;
    const modelId = options.definitionModelId ?? (id === selection?.definitionId ? selection?.definitionModelId : undefined);
    const settingsGroup = category === 'agents' ? options.settingsGroup : undefined;
    this.settingsSection = options.settingsSection ?? (category === 'client' && options.settingsKey ? 'editorAll' : undefined);
    this.settingsNavigation.setCategory(category, settingsGroup, this.settingsSection);
    this.renderedSettingsCategory = category;
    this.settingsKey = options.settingsKey;
    const business = !isLocalSettingsCategory(category);
    const unsupported = !this.settingsNavigation.supportsSource;
    const pickScope = business && (unsupported || !this.targetSettingsContext.target);
    this.rootElement.classList.toggle('backyard-business-settings', business);
    this.rootElement.classList.toggle('backyard-settings-appearance', category === 'client' && isAppearanceSection(this.settingsSection));
    this.rootElement.classList.toggle('backyard-settings-software-update', category === 'updates');
    this.rootElement.classList.toggle('backyard-settings-pick-scope', pickScope);
    if (pickScope) this.settingsNavigation.renderScopePrompt(this.scopePrompt);
    this.refreshTOCTree();
    this.updateSettingsCategoryFilter();
    if (this.searchingSettings) return;
    this.showDefinitions(!pickScope && !settingsGroup && !this.settingsSection && (category === 'providers' || category === 'agents' || category === 'modelPlans' || category === 'voice') ? category : undefined, id, false, modelId, options.revealAgentTools);
    if (pickScope) this.managementView.hide();
    else this.managementView.show(category, this.targetSettingsContext.target, { ...options, settingsSection: this.settingsSection }, Boolean(this.settingsKey), management);
    if (this.currentSettingsModel) this.renderTree(undefined, true);
    if (settingsGroup || this.settingsSection || this.settingsKey) this.settingsTree.scrollTop = 0;
  }

  private updateSettingsCategoryFilter(): void {
    const category = this.settingsNavigation.selected;
    const section = this.settingsSection ?? this.settingsNavigation.selectedGroup;
    const useTreeSection = category !== 'client' || section === 'commonlyUsed';
    const group = section && useTreeSection ? this.settingsNavigation.currentGroup(section) : undefined;
    this.rootElement.classList.toggle('backyard-settings-section-unavailable',
      Boolean(section && useTreeSection && this.settingsTreeModel.value && !group && !this.searchingSettings));
    this.viewState.categoryFilter = this.searchingSettings || this.settingsKey ? undefined
      : group ?? this.settingsNavigation.filter;
    this.viewState.settingsKey = this.searchingSettings ? undefined : this.settingsKey;
  }

  private leaveSettingsSearch(): void {
    this.cancelSettingsSearch();
    this.searchingSettings = false;
    this.rootElement.classList.remove('backyard-settings-show-search');
    this.searchResultModel = null;
    this.tocTreeModel.currentSearchModel = null;
    this.viewState.query = '';
    this.viewState.tagFilters = undefined;
    this.viewState.languageFilter = undefined;
    this.viewState.extensionFilters = undefined;
    this.viewState.featureFilters = undefined;
    this.viewState.idFilters = undefined;
    this.settingsTargetsWidget.updateLanguageFilterIndicators(undefined);
    this.renderResultCountMessages(false);
  }

  private activateSettingsSection(element: SettingsTreeGroupElement): void {
    const category = this.settingsNavigation.categoryForNode(element);
    if (!category) return;
    if (this.tocTree.isCollapsible(element)) this.tocTree.expand(element);
    void this.settingsNavigation.openCategory(category.id, this.settingsNavigation.groupId(element.id))
      .catch(error => { if (!isCancellationError(error)) this.notificationService.error(error); });
  }

  private settingsSectionOptions(category: SettingsCategory, section?: string): DefinitionEditorOptions {
    return category === 'agents' && section && (agentSharedGroups as readonly string[]).includes(section)
      ? { settingsGroup: section as AgentSharedGroup } : { settingsSection: section };
  }

  private showDefinitions(kind?: DefinitionEditorOptions['definitionKind'], id?: string, hideManagement = true, modelId?: string, revealAgentTools = false): void {
    if (hideManagement) this.managementView.hide();
    const source = this.targetSettingsContext.target;
    this.entityKind = source?.location.workspace_id ? kind : undefined;
    this.settingsTree.getHTMLElement().style.display = this.entityKind ? 'none' : '';
    this.entityContainer.style.display = this.entityKind ? 'block' : 'none';
    if (source && this.entityKind) {
      this.entityView ??= this.modelDisposables.add(this.instantiationService.createInstance(ConfigurationEntityView, this.entityContainer, source, this.group.id));
      this.entityView.show(this.entityKind, id, modelId, revealAgentTools);
    } else this.entityView?.setVisible(false);
    if (this.dimension) this.layoutSplitView(this.dimension);
  }

\tprivate layoutSplitView(dimension: DOM.Dimension): void {`);
    contents = section(contents, '\t\tthis._register(this.tocTree.onDidChangeFocus(e => {', '\t\tthis._register(this.tocTree.onDidFocus(() => {\n\t\t\tthis.tocRowFocused', `    this._register(this.tocTree.onMouseClick(({ element, browserEvent }) => {
      const target = browserEvent.target as HTMLElement;
      if (element && browserEvent.button === 0 && !target.closest('.monaco-tl-twistie')) this.activateSettingsSection(element);
    }));
    this._register(this.tocTree.onKeyDown(event => {
      if (event.key !== 'Enter') return;
      const [element] = this.tocTree.getFocus();
      if (element) this.activateSettingsSection(element);
    }));
`, replaceOnce);
    contents = replaceOnce(contents, 'this.tocTree.setChildren(null, createTOCIterator(this.tocTreeModel, this.tocTree));',
      `const root = this.settingsTreeModel.value?.root;
      if (!root) return;
      const scrollTop = this.tocTree.scrollTop;
      this.tocTree.setChildren(null, this.settingsNavigation.decorate(root, group => createTOCIterator(group, this.tocTree)));
      const section = this.settingsSection ?? this.settingsNavigation.selectedGroup;
      const selected = this.settingsNavigation.navigationNode(section) ?? this.settingsNavigation.selectedNode;
      if (selected !== this.settingsNavigation.selectedNode && this.tocTree.getSelection()[0] !== selected) {
        this.tocTree.expand(this.settingsNavigation.selectedNode);
      }
      this.tocTree.setSelection([selected]);
      this.tocTree.scrollTop = scrollTop;
      this.updateSettingsCategoryFilter();`);
    contents = replaceOnce(contents, '\tprivate tocFocusedElement: SettingsTreeGroupElement | null = null;\n', '');
    contents = replaceOnce(contents, '\tprivate refreshTOCTree(): void {\n\t\tif (this.isVisible()) {', '\tprivate refreshTOCTree(): void {\n\t\tif (this.isVisible() && this.currentSettingsModel) {');
    contents = section(contents, '\t\t\t\t// Set initial category', '\t\t\t\tthis.refreshTree();', '', replaceOnce);
    contents = replaceOnce(contents, "this.splitView.el.style.visibility = count === 0 ? 'hidden' : 'visible';", "this.splitView.el.style.visibility = 'visible';");
    contents = contents.replaceAll('this.tocTree.collapseAll();', '');
    contents = replaceOnce(contents, 'cachedState?.searchQuery || this.searchWidget.getValue()', 'this.searchingSettings');
    contents = replaceOnce(contents, '\t\t\t// Don\'t restore the cached state if we already have a query value from calling _setOptions().\n\t\t\tconst cachedState = !this.viewState.query ? this.restoreCachedState() : undefined;\n', '');
    contents = section(contents, '\t\tif (!recursed && (!targetElement || revealFailed)) {', '\n\t}\n\n\tswitchToSettingsFile', `    if (!recursed && (!targetElement || revealFailed)) {
      this.leaveSettingsSearch();
      this.settingsKey = evt.targetKey;
      this.updateSettingsCategoryFilter();
      void this.onConfigUpdate(undefined, true).then(() => this.onDidClickSetting(evt, true))
        .catch(error => this.notificationService.error(error));
    }`, replaceOnce);
    contents = section(contents, '\t\t\t// If we search for something and focus on a category,', '\t\t\ttry {\n\t\t\t\tthis.settingsTree.reveal', '', replaceOnce);
    // 三种搜索共用原查询取消源；输入去抖、scope 变化及 Pane 释放不能留下独立 AI 任务。
    contents = replaceOnce(contents, 'CancelablePromise, createCancelablePromise, Delayer, raceTimeout', 'Delayer, raceTimeout');
    contents = replaceOnce(contents, '\tprivate aiSearchPromise: CancelablePromise<void> | null = null;\n', '');
    contents = replaceOnce(contents, '\t\tthis.inSettingsEditorContextKey.set(true);', '\t\tthis.cancelSettingsSearch();\n\t\tthis.inSettingsEditorContextKey.set(true);');
    contents = replaceOnce(contents, '\t\tthis.inSettingsEditorContextKey.set(false);', '\t\tthis.cancelSettingsSearch();\n\t\tthis.inSettingsEditorContextKey.set(false);');
    contents = replaceOnce(contents, '\t\tsuper.setEditorVisible(visible);', '\t\tsuper.setEditorVisible(visible);\n\t\tthis.targetSettingsContext.target?.setVisible(visible);\n\t\tthis.managementView?.setVisible(visible);\n\t\tthis.entityView?.setVisible(visible && Boolean(this.entityKind) && !this.searchingSettings);');
    contents = replaceOnce(contents, '\tprivate async onSearchInputChanged(expandResults: boolean): Promise<void> {', `  private cancelSettingsSearch(): void {
    this.searchInProgress?.dispose(true);
    this.searchInProgress = null;
    this.searchDelayer.cancel();
    this.searchInputDelayer.cancel();
    this.disableAiSearchToggle();
  }

  override dispose(): void {
    this.cancelSettingsSearch();
    super.dispose();
  }

\tprivate async onSearchInputChanged(_expandResults: boolean): Promise<void> {`);
    contents = replaceOnce(contents, '\t\t\tthis._currentFocusContext = SettingsFocusContext.Search;', `\t\t\tthis._currentFocusContext = SettingsFocusContext.Search;
      if (!this.searchingSettings && this.searchWidget.getValue().trim()) void this.onSearchInputChanged(false);`);
    contents = replaceOnce(contents, '\t\t\tconst searchVal = this.searchWidget.getValue();', '\t\t\tconst searchVal = this.searchWidget.getValue();\n\t\t\tthis.cancelSettingsSearch();');
    contents = replaceOnce(contents, 'this.searchInputDelayer.trigger(() => this.onSearchInputChanged(true));', `this.searchInputDelayer.trigger(() => this.onSearchInputChanged(false)).catch(error => {
        if (!isCancellationError(error)) this.logService.error(error);
      });`);
    contents = replaceOnce(contents, "await this.triggerSearch(query.replace(/\\u203A/g, ' '), expandResults);", `if (!query) {
      if (!this.searchingSettings) return;
      const section = this.settingsSection;
      this.leaveSettingsSearch();
      this.showCategory(this.settingsNavigation.selected, undefined, { settingsGroup: this.settingsNavigation.selectedGroup, settingsSection: section, settingsKey: this.settingsKey });
      return;
    }
    if (this.rootElement.classList.contains('backyard-settings-pick-scope')) return;
    this.searchingSettings = true;
    this.rootElement.classList.add('backyard-settings-show-search');
    if (this.entityKind) {
      this.entityContainer.style.display = 'none';
    }
    this.settingsTree.getHTMLElement().style.display = '';
    this.updateSettingsCategoryFilter();
    if (this.dimension) this.layoutSplitView(this.dimension);
    await this.triggerSearch(query.replace(/\\u203A/g, ' '), false);`);
    contents = contents.replaceAll('this.toggleTocBySearchBehaviorType();', '');
    contents = section(contents, '\t/**\n\t * Toggles the visibility of the Settings editor table of contents', '\tprivate async triggerSearch', '', replaceOnce);
    contents = replaceOnce(contents, "const SEARCH_TOC_BEHAVIOR_KEY = 'workbench.settings.settingsSearchTocBehavior';\n", '');
    contents = replaceOnce(contents, `\t\tconst tocBehavior = this.configurationService.getValue<'filter' | 'hide'>(SEARCH_TOC_BEHAVIOR_KEY);
\t\tconst hideTocForSearch = tocBehavior === 'hide' && this.searchResultModel;
\t\tif (!hideTocForSearch) {`, '\t\t{');
    contents = replaceOnce(contents, '\tprivate async triggerSearch(query: string, expandResults: boolean): Promise<void> {', `\tprivate async triggerSearch(query: string, expandResults: boolean): Promise<void> {
    this.cancelSettingsSearch();
    const search = this.searchInProgress = new CancellationTokenSource();
    const token = search.token;`);
    contents = replaceOnce(contents, '\t\tconst showAdvanced = this.canShowAdvancedSettings();', '\t\ttry {\n\t\tconst showAdvanced = this.canShowAdvancedSettings();');
    contents = replaceOnce(contents, '\t\tthis.settingsTargetsWidget.updateLanguageFilterIndicators(this.viewState.languageFilter);', '\t\tif (token.isCancellationRequested) return;\n\t\tthis.settingsTargetsWidget.updateLanguageFilterIndicators(this.viewState.languageFilter);');
    contents = replaceOnce(contents, 'await this.triggerFilterPreferences(query, expandResults, progressRunner);', 'await this.triggerFilterPreferences(query, expandResults, token);\n      if (token.isCancellationRequested) return;');
    contents = replaceOnce(contents, `\t\t\tthis.searchDelayer.cancel();
\t\t\tif (this.searchInProgress) {
\t\t\t\tthis.searchInProgress.dispose(true);
\t\t\t\tthis.searchInProgress = null;
\t\t\t}
`, '');
    contents = replaceOnce(contents, '\t\t\tprogressRunner.done();\n\t\t}\n\t}\n\n\t/**\n\t * Return a fake SearchResultModel', `\t\t}
    } catch (error) {
      if (!isCancellationError(error)) throw error;
    } finally { progressRunner.done(); }
\t}

\t/**
\t * Return a fake SearchResultModel`);
    contents = replaceOnce(contents, `\tprivate async triggerFilterPreferences(query: string, expandResults: boolean, progressRunner: IProgressRunner): Promise<void> {
\t\tif (this.searchInProgress) {
\t\t\tthis.searchInProgress.dispose(true);
\t\t\tthis.searchInProgress = null;
\t\t}

\t\tconst searchInProgress = this.searchInProgress = new CancellationTokenSource();`, '\tprivate async triggerFilterPreferences(query: string, expandResults: boolean, token: CancellationToken): Promise<void> {');
    contents = contents.replaceAll('searchInProgress.token', 'token');
    contents = replaceOnce(contents, '\t\t\tthis.disableAiSearchToggle();\n', '');
    contents = replaceOnce(contents, 'this.onDidFinishSearch(expandResults, progressRunner);', 'this.onDidFinishSearch(expandResults, undefined);');
    contents = replaceOnce(contents, `\t\t\tif (this.aiSearchPromise) {
\t\t\t\tthis.aiSearchPromise.cancel();
\t\t\t}

`, '');
    contents = replaceOnce(contents, '\t\t\t\tthis.aiSearchPromise = createCancelablePromise(token => {\n\t\t\t\t\treturn this.doAiSearch(query, token).then((results) => {', '\t\t\t\tvoid this.doAiSearch(query, token).then((results) => {');
    contents = replaceOnce(contents, 'if (results && this.showAiResultsAction) {', 'if (!token.isCancellationRequested && results && this.showAiResultsAction) {');
    contents = replaceOnce(contents, '\t\t\t\t\t});\n\t\t\t\t});\n\t\t\t}\n\n\t\t\tthis.onDidFinishSearch', '\t\t\t\t\t});\n\t\t\t}\n\n\t\t\tthis.onDidFinishSearch');
    contents = replaceOnce(contents, '\tprivate onDidSettingsTargetChange(target: SettingsTarget): void {', '\tprivate onDidSettingsTargetChange(target: SettingsTarget): void {\n    this.cancelSettingsSearch();');
    contents = replaceOnce(contents, '\t\tthis.onConfigUpdate(undefined, true);\n\t}\n\n\tprivate onDidDismissExtensionSetting', '\t\tthis.onConfigUpdate(undefined, true, true);\n\t}\n\n\tprivate onDidDismissExtensionSetting');
    contents = replaceOnce(contents, '\t\t@IWorkbenchEnvironmentService private readonly environmentService: IWorkbenchEnvironmentService,', `\t\t@IWorkbenchEnvironmentService private readonly environmentService: IWorkbenchEnvironmentService,
    @ITargetSettingsContext private readonly targetSettingsContext: ITargetSettingsContext,
    @INotificationService private readonly notificationService: INotificationService,
    @IEditorService private readonly editorService: IEditorService,`);
    contents = replaceOnce(contents, 'const model = await this.input.resolve();', `
    const definition = options as (ISettingsEditorOptions & DefinitionEditorOptions & SettingsSourceSelection) | undefined;
    const selectedSource = definition?.settingsSource;
    const explicit = selectedSource || definition?.settingsCategory || definition?.definitionKind || options?.revealSetting || options?.query !== undefined;
    const restored = explicit ? undefined : (options?.viewState ?? this.editorMemento.loadEditorState(...this.settingsViewSlot(input.resource))) as ISettingsEditor2State | undefined;
    const location = selectedSource?.location ?? restored?.settingsLocation;
    if (location) {
      await input.selectSource(this.instantiationService, location, selectedSource?.document, token);
      this.settingsNavigation.rememberSource();
    }
    this.updateSettingsSourceHeader(restored?.sourceExpanded);
    const model = await input.resolve(this.instantiationService);`);
    contents = replaceOnce(contents, 'if (token.isCancellationRequested || !(model instanceof Settings2EditorModel)) {', 'if (token.isCancellationRequested || this.input !== input || !(model instanceof Settings2EditorModel)) {');
    contents = replaceOnce(contents, 'this.viewState = { settingsTarget: ConfigurationTarget.USER_LOCAL };', 'this.viewState = { settingsTarget: this.targetSettingsContext.target ? ConfigurationTarget.USER_REMOTE : ConfigurationTarget.USER_LOCAL };');
    contents = replaceOnce(contents, 'options = options || validateSettingsEditorOptions({});', 'options = options || validateSettingsEditorOptions({});\n    if (this.targetSettingsContext.target) options = { ...options, target: ConfigurationTarget.USER_REMOTE };');
    contents = replaceOnce(contents, '\t\tthis._setOptions(options);\n\n\t\t// Don\'t block setInput', `    if (restored) {
      const target = typeof restored.settingsTarget === 'object' ? URI.revive(restored.settingsTarget) : restored.settingsTarget;
      this._setOptions({ ...options, viewState: { ...restored, settingsTarget: target }, focusSearch: false });
      this.searchWidget.setValue(restored.searchQuery);
    } else this._setOptions(options);

\t\t// Don't block setInput`);
    contents = replaceOnce(contents, '\t\t\t// Init TOC selection\n\t\t\tthis.updateTreeScrollSync();', `    if (this.input !== input) return;
      if (restored && this.settingsNavigation.selected === restored.settingsCategory && this.settingsSection === restored.settingsSection) {
        if (restored.searchQuery && this.searchWidget.getValue() === restored.searchQuery) void this.onSearchInputChanged(false);
        const anchor = restored.settingsAnchor && this.settingsTreeModel.value?.getElementsByName(restored.settingsAnchor)?.find(item => this.settingsTree.hasElement(item));
        if (anchor && this.isSettingsTreeVisible() && !restored.searchQuery) this.settingsTree.reveal(anchor, 0);
      }
      this.updateTreeScrollSync();`);
    contents = replaceOnce(contents, 'this.settingsTargetsWidget.settingsTarget = ConfigurationTarget.USER_LOCAL;', 'this.settingsTargetsWidget.settingsTarget = this.targetSettingsContext.target ? ConfigurationTarget.USER_REMOTE : ConfigurationTarget.USER_LOCAL;');
    contents = replaceOnce(contents, '\t\tthis.modelDisposables.clear();', `\t\tthis.modelDisposables.clear();
    this.entityView = undefined;
    this.showDefinitions();
    this.settingsWriterInput = input;
    this.modelDisposables.add({ dispose: () => { this.settingsWriterInput = undefined; } });
    this.modelDisposables.add(input.registerSettingsWriter(this.group.id, {
      currentSource: () => this.targetSettingsContext.target,
      pending: () => this.pendingSettingUpdates.size > 0 || !!this.pendingSettingWrite,
      save: () => this.flushSettingsUpdates(), revert: () => this.discardSettingsUpdates(),
    }));
    const source = this.targetSettingsContext.target;
    if (source) this.modelDisposables.add(source.onDidChange(reload => {
      this.settingsContextHeader?.update();
      this.managementView.updateConfiguration(source);
      if (reload) this.cancelSettingsSearch();
      (reload ? this.refreshInstalledExtensionsList() : Promise.resolve())
        .then(() => this.onConfigUpdate(undefined, reload, reload)).catch(error => this.logService.error(error));
    }));`);
    contents = replaceOnce(contents, '\t\tconst installedExtensions = await this.extensionManagementService.getInstalled();', `    if (this.targetSettingsContext.target) {
      this.installedExtensionIds = this.targetSettingsContext.target.groups.flatMap(group => group.extensionInfo?.id ? [group.extensionInfo.id] : []);
      return;
    }
\t\tconst installedExtensions = await this.extensionManagementService.getInstalled();`);
    contents = replaceOnce(contents, "const targetWidgetContainer = DOM.append(headerControlsContainer, $('.settings-target-container'));", `const targetWidgetContainer = DOM.append(headerControlsContainer, $('.settings-target-container'));
    targetWidgetContainer.style.minWidth = '0';`);
    contents = replaceOnce(contents, 'dimension.height - (72 + 11 + 14 /* header height + editor padding */)', 'Math.max(0, dimension.height - (this.headerContainer.offsetHeight + 11 + 14))');
    contents = replaceOnce(contents, '\t\tconst listHeight =', '\t\tthis.settingsNavigation.setNarrow(this.bodyContainer.clientWidth < SettingsEditor2.NARROW_TOTAL_WIDTH);\n\t\tconst listHeight =');
    contents = replaceOnce(contents, '{ enableRemoteSettings: true }', '{ enableRemoteSettings: true, beforeTargetChange: () => this.flushSettingsUpdates() }');
    contents = replaceOnce(contents, '\tprivate async openSettingsFile(options?: ISettingsEditorOptions): Promise<IEditorPane | undefined> {', `\tprivate async openSettingsFile(options?: ISettingsEditorOptions): Promise<IEditorPane | undefined> {
    const source = this.targetSettingsContext.target, groupId = this.group.id;
    await this.flushSettingsUpdates();
    if (source) {
      const reveal = options?.revealSetting;
      const input = { resource: source.resource, options: { pinned: true,
        selection: reveal ? source.settingSelection(reveal.key, !!reveal.edit) : undefined }, languageId: 'jsonc', forceFile: true };
      return this.editorService.openEditor(input, groupId);
    }`);
    contents = replaceOnce(contents, '\t\tconst settingsResult = resolveSettingsTree(tocData, coreSettingsGroups, filter, this.logService);', `    const source = this.targetSettingsContext.target;
    const settingsResult = source ? { tree: { id: 'root', label: '来源设置', children: groups.map(group => ({
      id: group.id, label: group.title, settings: group.sections.flatMap(section => section.settings),
    })) } as ITOCEntry<ISetting>, leftoverSettings: new Set<ISetting>() } : resolveSettingsTree(tocData, coreSettingsGroups, filter, this.logService);`);
    contents = replaceOnce(contents, '\t\tconst additionalGroups: ISettingsGroup[] = [];', '\t\tif (!source) {\n\t\tconst additionalGroups: ISettingsGroup[] = [];');
    contents = replaceOnce(contents, '\t\tif (!this.workspaceTrustManagementService.isWorkspaceTrusted() && (this.viewState.settingsTarget instanceof URI || this.viewState.settingsTarget === ConfigurationTarget.WORKSPACE)) {', '\t\t}\n\t\tif (!source && !this.workspaceTrustManagementService.isWorkspaceTrusted() && (this.viewState.settingsTarget instanceof URI || this.viewState.settingsTarget === ConfigurationTarget.WORKSPACE)) {');
    contents = section(contents, '\tprivate onDidChangeSetting(key:', '\tprivate updateTreeScrollSync()', `  private onDidChangeSetting(key: string, value: unknown, type: SettingValueType | SettingValueType[], manualReset: boolean, scope: ConfigurationScope | undefined): void {
    const languageFilter = this.viewState.languageFilter;
    const source = this.targetSettingsContext.target;
    if (source) {
      try { source.edit(key, value, languageFilter); this.renderTree(key, manualReset); }
      catch (error) { this.notificationService.error(error); }
      return;
    }
    const target = this.settingsTargetsWidget.settingsTarget;
    const destination = { settingsTarget: target, layoutResource: this.configurationService.layoutSettings?.resource };
    const identity = JSON.stringify([key, languageFilter, URI.isUri(target) ? target.toString() : target,
      target === ConfigurationTarget.LAYOUT ? destination.layoutResource?.toString() : undefined]);
    this.pendingSettingUpdates.set(identity, { key, value, languageFilter, manualReset, scope, destination, inFlight: false });
    this.notifySettingsDirty();
    const delayer = SettingsEditor2.shouldSettingUpdateFast(type) ? this.settingFastUpdateDelayer : this.settingSlowUpdateDelayer;
    delayer.trigger(() => this.flushSettingsUpdates(), manualReset ? 0 : undefined).catch(error => {
      if (!isCancellationError(error)) this.logService.error(error);
    });
  }
  private notifySettingsDirty(): void {
    this.settingsWriterInput?.notifySettingsDirty();
  }

  private async discardSettingsUpdates(): Promise<void> {
    this.settingFastUpdateDelayer.cancel();
    this.settingSlowUpdateDelayer.cancel();
    // 用户已明确放弃草稿；旧请求仍结算并保留错误，不声称撤销已经发送的写入。
    await this.pendingSettingWrite?.catch(error => this.logService.error(error));
    for (const [identity, update] of this.pendingSettingUpdates) {
      if (!update.inFlight) this.pendingSettingUpdates.delete(identity);
    }
    this.onConfigUpdate(undefined, true);
  }

  private async flushSettingsUpdates(): Promise<void> {
    this.settingFastUpdateDelayer.cancel();
    this.settingSlowUpdateDelayer.cancel();
    const pending = [...this.pendingSettingUpdates].filter(([, update]) => !update.inFlight);
    if (!pending.length) return this.pendingSettingWrite;
    for (const [, update] of pending) update.inFlight = true;
    const run = async () => {
      try {
        for (const [identity, update] of pending) {
          await this.updateChangedSetting(update.key, update.value, update.manualReset, update.languageFilter, update.scope, update.destination);
          if (this.pendingSettingUpdates.get(identity) === update) this.pendingSettingUpdates.delete(identity);
        }
      } finally {
        for (const [, update] of pending) update.inFlight = false;
        this.notifySettingsDirty();
      }
    };
    const write = (this.pendingSettingWrite ?? Promise.resolve()).then(run, run);
    this.pendingSettingWrite = write;
    try { await write; }
    finally {
      if (this.pendingSettingWrite === write) this.pendingSettingWrite = undefined;
      this.notifySettingsDirty();
    }
  }

`, replaceOnce);
    contents = replaceOnce(contents, '\t\t\tthis.pendingSettingUpdate = null;\n\t\t\treturn Promise.resolve();',
      '\t\t\treturn Promise.reject(new Error(localize("settings.layoutChanged", "The settings layout has changed. Reopen the original layout to save your changes.")));');
    contents = replaceOnce(contents, '\t\t\t\tthis.pendingSettingUpdate = null;\n', '');
  }
  return contents;
}
