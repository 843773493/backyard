import { CancellationToken, CancellationTokenSource } from '../../../upstream/src/vs/base/common/cancellation.js';
import { RunOnceScheduler } from '../../../upstream/src/vs/base/common/async.js';
import { Codicon } from '../../../upstream/src/vs/base/common/codicons.js';
import type { FuzzyScorerCache } from '../../../upstream/src/vs/base/common/fuzzyScorer.js';
import { DisposableStore, MutableDisposable, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { basename } from '../../../upstream/src/vs/base/common/resources.js';
import { ThemeIcon } from '../../../upstream/src/vs/base/common/themables.js';
import { URI } from '../../../upstream/src/vs/base/common/uri.js';
import { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { IContextKeyService } from '../../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IKeybindingService } from '../../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IOpenerService } from '../../../upstream/src/vs/platform/opener/common/opener.js';
import { PickerQuickAccessProvider, TriggerAction, type Pick } from '../../../upstream/src/vs/platform/quickinput/browser/pickerQuickAccess.js';
import { DefaultQuickAccessFilterValue, Extensions, IQuickAccessRegistry, type IQuickAccessProviderDescriptor } from '../../../upstream/src/vs/platform/quickinput/common/quickAccess.js';
import { IQuickInputService, QuickInputHideReason, type IKeyMods, type IQuickPick } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { Registry } from '../../../upstream/src/vs/platform/registry/common/platform.js';
import { PickerEditorState } from '../../../upstream/src/vs/workbench/browser/quickaccess.js';
import { isEditorInput } from '../../../upstream/src/vs/workbench/common/editor.js';
import type { EditorInput } from '../../../upstream/src/vs/workbench/common/editor/editorInput.js';
import type { IResourceEditorInput } from '../../../upstream/src/vs/platform/editor/common/editor.js';
import { extractRangeFromFilter, type IAnythingQuickAccessProviderRunOptions } from '../../../upstream/src/vs/workbench/contrib/search/common/search.js';
import { IEditorService, ACTIVE_GROUP, SIDE_GROUP } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroupsService } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IHistoryService } from '../../../upstream/src/vs/workbench/services/history/common/history.js';
import { IViewsService } from '../../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import type { IRange } from '../../../upstream/src/vs/editor/common/core/range.js';
import { ITextModelService } from '../../../upstream/src/vs/editor/common/services/resolverService.js';
import { ScrollType } from '../../../upstream/src/vs/editor/common/editorCommon.js';
import { GotoSymbolQuickAccessProvider } from '../../../upstream/src/vs/workbench/contrib/codeEditor/browser/quickaccess/gotoSymbolQuickAccess.js';
import { getCodeEditor } from '../../../upstream/src/vs/editor/browser/editorBrowser.js';
import { workspaceRequestKey, type WorkspaceOwner, type WorkspaceRouteOwner } from '../../../../web/src/api/workspaceIdentity.js';
import { isSessionUnavailableError, listThreadDirectory } from '../../../../web/src/api/session/sessions.js';
import { gateway } from '../../workspace/agentApi.js';
import { ThreadInput } from '../../sessions/threadInput.js';
import { bindSearchInvocation, captureSearchOwner, createSearchRootLoader, handoffSearchInput, SearchInvocation, type loadSearchRoots, type SearchInvocationOptions } from '../target.js';
import { editorResourceOwner, rankResourcePicks, sameSearchOwner, type ResourcePick } from './quickAccessPicks.js';
import { searchCategoryLabel, type NameSearchCategory, type ContentSearchCategory, type SearchCategory } from './quickAccessQuery.js';
import { queryFederatedSearchBranches } from './quickAccessFederation.js';
import { errorDiagnostic, errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { copyTextToClipboard } from '../../../../web/src/utils/clipboard.js';
import { chooseSearchOwners, searchOwnerKey } from './quickAccessScope.js';
import type { SessionNavigation } from '../../sessions/navigation/sessionNavigation.js';
import type { ResourceOpenOptions } from '../../resources/resourceOpener.js';
import type { ThreadEditorOptions } from '../../sessions/threadPane.js';
import type { TurnMessageMatchDTO, LLMRequestLogMatchDTO, TraceMatchDTO } from '../../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import type { GatewayDiagnosticLogLocateRequest } from '../../../../web/src/types/protocol_generated/boxteam/gateway/v2/public.js';
import { WorkspaceSymbolsQuickAccess } from './symbolsQuickAccess.js';
import { COPY_RESOURCE_URI, supportsResourceReference } from '../../resources/resourceActions.js';
import { sessionActionCommands, type SessionAction } from '../sessionActions.js';
import { t } from '../../../../shared/core/i18n/index.js';

const contentChoices: readonly { id: string; category: ContentSearchCategory; descriptionKey: string }[] = [
  { id: 'content-category-message', category: '会话消息', descriptionKey: 'quickAccess.content.messages' },
  { id: 'content-category-tool', category: '工具结果', descriptionKey: 'quickAccess.content.tools' },
  { id: 'content-category-request', category: 'LLM 请求记录', descriptionKey: 'quickAccess.content.requests' },
  { id: 'content-category-trace', category: 'Trace', descriptionKey: 'quickAccess.content.traces' },
  { id: 'content-category-runtime-logs', category: '运行日志', descriptionKey: 'quickAccess.content.runtimeLogs' },
  { id: 'content-category-gateway-logs', category: 'Gateway 日志', descriptionKey: 'quickAccess.content.gatewayLogs' },
];

interface AccessRun {
  picker: IQuickPick<ResourcePick, { useSeparators: true }>;
  owner?: WorkspaceOwner;
  owners: readonly WorkspaceOwner[];
  error?: string;
  group: number;
  editorState: PickerEditorState;
  range?: IRange;
  normalized?: string;
  options: AccessOptions;
  cache: FuzzyScorerCache;
  loadRoots: typeof loadSearchRoots;
  symbols?: GotoSymbolQuickAccessProvider;
  globalPicks?: { items: Pick<ResourcePick>[]; active: ResourcePick };
  symbolMode?: boolean;
  token: CancellationToken;
  signal: AbortSignal;
  query?: { disposables: DisposableStore; busy: boolean; publish?: () => void };
  restoreId?: string;
  publishing?: boolean;
  invalidated?: boolean;
  invocation: SearchInvocation;
  visibleRecentThreads?: Promise<ReadonlySet<string>>;
}
interface AccessOptions extends IAnythingQuickAccessProviderRunOptions, SearchInvocationOptions {
  contentCategories?: readonly ContentSearchCategory[];
  searchRestore?: { query: string; activeId?: string };
}

/** 原 Picker 负责交互和取消；本贡献只组织原 owner 的有界候选。 */
export class WorkspaceQuickAccess extends PickerQuickAccessProvider<ResourcePick> {
  static readonly PREFIX: string = '';
  private run?: AccessRun;
  private readonly editorState: PickerEditorState;
  protected get category(): NameSearchCategory | undefined { return undefined; }
  protected get contentMode(): boolean { return false; }

  constructor(
    @IInstantiationService private readonly instantiation: IInstantiationService,
    @IEditorService private readonly editors: IEditorService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @IHistoryService private readonly history: IHistoryService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @IQuickInputService private readonly quickInput: IQuickInputService,
    @IContextKeyService private readonly contexts: IContextKeyService,
    @IKeybindingService private readonly keybindings: IKeybindingService,
    @IOpenerService private readonly opener: IOpenerService,
    @INotificationService private readonly notifications: INotificationService,
    @IViewsService private readonly views: IViewsService,
  ) {
    super(new.target.PREFIX, { canAcceptInBackground: true, shouldSkipTrimPickFilter: new.target.PREFIX === 'content ', noResultsPick: { id: 'empty', label: t('quickAccess.noResults') } });
    this.editorState = this._register(instantiation.createInstance(PickerEditorState));
  }

  get defaultFilterValue() {
    return this.configuration.getValue<boolean>('workbench.quickOpen.preserveInput') ? DefaultQuickAccessFilterValue.LAST : undefined;
  }

  override provide(picker: AccessRun['picker'], token: CancellationToken, options: AccessOptions = {}) {
    options = { ...options, contentCategories: options.contentCategories && [...new Set(options.contentCategories)] };
    const lifetime = new DisposableStore(), editorState = this.editorState;
    // 原 Controller 在调用接受动作前关闭 Picker；恢复对象归 Provider 持有。
    editorState.reset();
    const access = new CancellationTokenSource(token);
    const rootAbort = new AbortController();
    lifetime.add(access.token.onCancellationRequested(() => rootAbort.abort()));
    lifetime.add(toDisposable(() => rootAbort.abort()));
    options.searchInvocation ??= new SearchInvocation();
    const run: AccessRun = { picker, invocation: options.searchInvocation, token: access.token, signal: rootAbort.signal, group: options.searchGroup ?? this.groups.activeGroup.id, owners: [], editorState, options, cache: {},
      loadRoots: createSearchRootLoader(rootAbort.signal, options.searchRoute),
      restoreId: options.searchRestore?.query === picker.value ? options.searchRestore.activeId : undefined };
    // Controller 在 provide 之后才 show，不能等异步请求后再读取焦点。
    if (!options.fileSearchDelegate) {
      try {
        if (options.searchOwnerError && !options.searchOwners) throw new Error(options.searchOwnerError);
        run.owner = options.searchOwner ?? (options.searchOwners ? undefined : captureSearchOwner(this.editors));
        run.owners = options.searchOwners ?? (run.owner ? [run.owner] : []);
      }
      catch (error) { run.error = String(error); }
    }
    this.run = run;
    // 已接受的符号仍由原 resolver 完成；所有列表查询另由 query／Picker 释放。
    lifetime.add(toDisposable(() => access.dispose(true)));
    lifetime.add(toDisposable(() => run.query?.disposables.dispose()));
    lifetime.add(toDisposable(() => { picker.busy = false; }));
    const invalidate = () => {
      if (run.invalidated) return;
      run.invalidated = true;
      access.cancel();
      run.globalPicks = undefined;
      picker.activeItems = picker.selectedItems = [];
      picker.items = [{ id: 'identity-invalidated', label: t('quickAccess.identityChangedReopen') }];
      picker.busy = false;
    };
    bindSearchInvocation(options, lifetime, invalidate);
    picker.placeholder = options.placeholder ?? (this.contentMode
      ? t('quickAccess.contentPlaceholder', options.contentCategories?.map(searchCategoryLabel).join(t('quickAccess.listSeparator')) || t('quickAccess.chooseCategories'), run.owners.map(owner => owner.workspaceId).join(t('quickAccess.listSeparator')))
      : options.filesOnly ? t('quickAccess.findFiles') : t('quickAccess.findPlaceholder', this.category ? searchCategoryLabel(this.category) : t('quickAccess.defaultCategories'), run.owners.map(owner => owner.workspaceId).join(t('quickAccess.listSeparator')) || t('quickAccess.chooseWorkspace')));
    if (!options.filesOnly && !options.fileSearchDelegate && !options.handleAccept && !options.resourceSelection && !picker.quickNavigate) {
      const button = { iconClass: ThemeIcon.asClassName(Codicon.filter), tooltip: t('quickAccess.chooseScope') };
      picker.buttons = [...picker.buttons, button];
      lifetime.add(picker.onDidTriggerButton(selected => { if (selected === button) this.report(this.chooseScope(run)); }));
      lifetime.add(toDisposable(() => { picker.buttons = picker.buttons.filter(item => item !== button); }));
      if (this.contentMode) {
        const categories = { iconClass: ThemeIcon.asClassName(Codicon.listSelection), tooltip: t('quickAccess.chooseContentCategories') };
        picker.buttons = [...picker.buttons, categories];
        lifetime.add(picker.onDidTriggerButton(selected => { if (selected === categories) this.report(this.chooseContentCategories(run)); }));
        lifetime.add(toDisposable(() => { picker.buttons = picker.buttons.filter(item => item !== categories); }));
      }

    }
    lifetime.add(picker.onDidHide(event => {
      if (event.reason === QuickInputHideReason.Gesture) this.report(editorState.restore());
    }));
    const decorations = lifetime.add(new MutableDisposable());
    lifetime.add(picker.onDidChangeActive(() => {
      decorations.clear();
      const control = getCodeEditor(this.editors.activeTextEditorControl), pick = picker.activeItems[0];
      if (!run.publishing && pick?.accept) run.restoreId = undefined;
      if (!pick?.range || !control || control.getModel()?.uri.toString() !== pick.resource?.toString()) return;
      control.revealRangeInCenter(pick.range.selection, ScrollType.Smooth);
      run.symbols?.addDecorations(control, pick.range.decoration);
      decorations.value = toDisposable(() => run.symbols?.clearDecorations(control));
    }));
    lifetime.add(toDisposable(() => { if (this.run === run) this.run = undefined; }));
    run.publishing = true;
    try {
      lifetime.add(super.provide(picker, access.token, options));
      if (run.restoreId) picker.activeItems = picker.items.filter((item): item is ResourcePick => item.type !== 'separator' && item.id === run.restoreId);
    } finally { run.publishing = false; }
    return lifetime;
  }

  protected override _getPicks(original: string, disposables: DisposableStore, token: CancellationToken) {
    const run = this.run!;
    if (run.invalidated) return [{ id: 'identity-invalidated', label: t('quickAccess.identityChangedReopen') }];
    if (run.options.searchRestore?.query !== run.picker.value) run.restoreId = undefined;
    const previousFilter = run.normalized;
    const openLink = !this.contentMode && !this.category && !run.options.filesOnly && !run.options.fileSearchDelegate
      && !run.options.handleAccept && /^[a-z][a-z0-9+.-]+:\/\//i.test(original);
    const resourceLink = openLink || /^boxteam:/i.test(original);
    if (this.contentMode && !run.options.contentCategories?.length) return this.contentCategories(run, original);
    const parsed = this.contentMode || this.category || run.options.filesOnly || resourceLink ? undefined : extractRangeFromFilter(original, ['@']);
    run.range = parsed?.range;
    const filter = parsed?.filter ?? original;
    if (run.normalized === filter && original !== filter && (!run.options.fileSearchDelegate || !run.picker.busy)) {
      run.query?.publish?.();
      return null;
    }
    run.normalized = filter;
    const accepted = (items: Pick<ResourcePick>[]) => {
      const picks = run.options.filter ? items.filter(run.options.filter) : items;
      return run.picker.canSelectMany ? picks.map(item => item.type === 'separator' ? item : { ...item, pickable: !!item.resource }) : picks;
    };
    if (run.picker.quickNavigate) {
      const recent = this.recent(run, filter);
      return recent.pending ? recent.pending.then(accepted) : accepted(recent.items);
    }
    const active = run.picker.activeItems[0];
    if (!run.symbolMode && active?.resource) run.globalPicks = { items: [...run.picker.items], active };
    const global = run.globalPicks?.active;
    const symbolSegments = original.split('@');
    if (!this.contentMode && !this.category && !resourceLink && previousFilter && !run.options.filesOnly && global?.resource?.scheme === 'boxteam-file' && symbolSegments.length > 1
      && (!(global.label.includes('@') || global.description?.includes('@')) || symbolSegments.length > 2)) {
      run.symbolMode = true;
      return this.symbolPicks(run, global, symbolSegments.at(-1)!.trim(), disposables, token).then(accepted)
        .catch(error => token.isCancellationRequested ? [] : [this.failure('文件符号', t('quickAccess.fileSymbols'), error)]);
    }
    // 沿原 AnythingQuickAccess：退出文件符号时恢复原列表和活动项，不重新查询名称。
    if (run.symbolMode) {
      run.symbolMode = false;
      if (!resourceLink) {
        const query = run.query;
        queueMicrotask(() => { if (this.run === run && !run.symbolMode && run.query === query) run.picker.busy = query?.busy ?? false; });
        return run.globalPicks!;
      }
    }
    run.query?.disposables.dispose();
    run.query = undefined;
    const extras = (run.options.additionPicks ?? []).flatMap((pick, index): Pick<ResourcePick>[] => pick.type === 'separator'
      ? [pick] : rankResourcePicks([{ ...pick, id: `addition-${index}` }], filter, run.cache));
    const initial = [...extras, ...(!filter && run.options.includeHelp ? this.help(run) : [])];
    const withRecent = (recent: ResourcePick[]) => accepted([...initial,
      ...(recent.length ? [{ type: 'separator' as const, label: t('quickAccess.recent') }, ...recent] : [])]);
    if (!filter && !run.options.filesOnly && !run.options.fileSearchDelegate && !this.contentMode) {
      const recent = this.recent(run, filter);
      return recent.pending ? recent.pending.then(withRecent) : withRecent(recent.items);
    }
    if (openLink) {
      return accepted([{ id: 'link:' + filter, label: t('quickAccess.openLink'), description: filter,
        accept: (mods, event) => {
          const openToSide = mods.alt || this.openPinned() && mods.ctrlCmd;
          const open = async () => {
            this.assertAccess(run);
            if (openToSide) { await run.editorState.restore(); this.assertAccess(run); }
            const options: ResourceOpenOptions = { fromUserGesture: true, allowContributedOpeners: true,
              openToSide,
              editorOptions: { sourceGroup: run.group, pinned: mods.ctrlCmd || event.inBackground || this.openPinned(), preserveFocus: event.inBackground } };
            await this.opener.open(filter, options);
          };
          return this.report(open());
        } }]);
    }
    const recent = this.recent(run, filter);
    let fast = withRecent(recent.items);
    if (run.options.fileSearchDelegate) {
      const alive = () => !token.isCancellationRequested && this.run === run;
      run.picker.busy = true;
      void run.options.fileSearchDelegate.search(filter, token).then(result => {
        if (!alive()) return;
        const picks = result.results.map(item => this.resourcePick(run, item.resource,
          run.options.fileSearchDelegate?.getItemDescription?.(item.resource)));
        this.publish(run, accepted([...fast, ...rankResourcePicks(picks, filter, run.cache)]));
      }).catch(error => { if (alive()) this.publish(run, [...fast, this.failure('文件', searchCategoryLabel('文件'), error)]); })
        .finally(() => { if (alive()) run.picker.busy = false; });
      return fast;
    }
    if (this.contentMode && !filter) return [{ id: 'content-query-empty', label: t('quickAccess.enterContent') }];
    if (!run.owners.length) return [...fast, { id: 'scope-error', label: run.error ?? t('quickAccess.requireWorkspace') }];

    const categories: readonly SearchCategory[] = this.contentMode ? run.options.contentCategories! : this.category ? [this.category]
      : run.options.filesOnly || run.options.handleAccept ? ['文件'] : ['会话', 'Thread', '文件'];
    const seen = new Set<string>();
    for (const pick of recent.items) seen.add(pick.id);
    // 文件名查询在追加行列／符号时仍是同一次查询；只有新名称或浮层结束才释放其续查操作。
    const queryDisposables = new DisposableStore(), queryCancellation = new CancellationTokenSource(run.token);
    queryDisposables.add(toDisposable(() => queryCancellation.dispose(true)));
    const query: NonNullable<AccessRun['query']> = { disposables: queryDisposables, busy: false };
    run.query = query;
    const queryAlive = () => !queryCancellation.token.isCancellationRequested && this.run === run;
    const includeSymbols = !this.contentMode && !this.category && !run.options.filesOnly && !run.options.handleAccept
      && !run.range && this.configuration.getValue<boolean>('search.quickOpen.includeSymbols');
    let symbolPicks: ResourcePick[] = [], symbolsBusy = Boolean(includeSymbols), branchesBusy = true;
    let branches: ReturnType<typeof queryFederatedSearchBranches> = [];
    const updateBusy = () => {
      query.busy = branchesBusy || (!run.range && symbolsBusy);
      if (queryAlive() && !run.symbolMode) run.picker.busy = query.busy;
    };
    const publish = () => {
      if (!queryAlive()) return;
      updateBusy();
      const items = [...fast];
      for (const category of categories) {
        items.push({ type: 'separator', label: searchCategoryLabel(category) });
        for (const branch of branches.filter(branch => branch.category === category)) {
          items.push(...branch.picks.filter(pick => !seen.has(pick.id)), branch.status);
          if (branch.requestFailure) items.push(branch.requestFailure);
        }
      }
      if (includeSymbols && !run.range) items.push({ type: 'separator', label: t('quickAccess.workspaceSymbols') }, ...symbolPicks);
      if (run.symbolMode) {
        if (run.globalPicks) run.globalPicks.items = accepted(items);
      } else this.publish(run, accepted(items));
    };
    const updates = queryDisposables.add(new RunOnceScheduler(publish, 16));
    const refresh = () => {
      if (!query.busy) { updates.cancel(); publish(); }
      else if (!updates.isScheduled()) updates.schedule();
    };
    query.publish = () => { updates.cancel(); publish(); };
    if (recent.pending) void recent.pending.then(recent => {
      if (!queryAlive()) return;
      for (const pick of recent) seen.add(pick.id);
      fast = withRecent(recent);
      refresh();
    });
    const search = () => {
      branches = queryFederatedSearchBranches(run.owners, categories, filter, queryDisposables, queryCancellation.token, run.cache,
        (item, owner) => item.kind === 'resource' ? this.resourcePick(run, item.resource, item.description, item.title, item.detail, undefined, item.message, item.trace, { uri: item.uri, owner })
          : item.kind === 'session' ? this.sessionPick(run, owner, item.sessionId, item.uri, item.title, item.description, item.detail, item.requestLog)
            : item.kind === 'log' ? this.logPick(run, item.location, item.gatewayConnectionId, item.title, item.description, item.detail)
            : this.folderPick(run, owner, item.nodeId, item.title, item.description, item.detail),
        current => { branches = current; refresh(); },
        value => { branchesBusy = value; updateBusy(); },
        label => { if (queryAlive() && !run.symbolMode) run.picker.placeholder = run.options.placeholder
          ?? (this.contentMode ? t('quickAccess.contentPlaceholder', run.options.contentCategories!.map(searchCategoryLabel).join(t('quickAccess.listSeparator')), label)
            : t('quickAccess.findPlaceholder', run.options.filesOnly ? searchCategoryLabel('文件') : this.category ? searchCategoryLabel(this.category) : t('quickAccess.defaultCategories'), label)); }, this.instantiation, run.loadRoots, run.options.searchRoute);
      if (includeSymbols) {
        const provider = queryDisposables.add(this.instantiation.createInstance(WorkspaceSymbolsQuickAccess));
        void provider.getScopedSymbolPicks(filter, { searchOwners: run.owners }, queryCancellation.token, (picks, busy) => {
          symbolsBusy = busy;
          symbolPicks = picks.map((pick, index) => ({ ...pick,
            id: pick.symbol ? `workspace-symbol:${JSON.stringify([pick.symbol.location.uri.toString(), pick.symbol.location.range, pick.symbol.name, pick.symbol.kind, pick.symbol.containerName])}`
              : `workspace-symbol-status:${index}:${pick.description ?? pick.label}` }));
          refresh();
        }, { skipLocal: true, sourceGroup: run.group, openToken: run.invocation.token, invocation: run.invocation });
      }
    };
    // 打开时已给定查询就立即发出；后续键入沿原 Anything 的延迟合并连续输入。
    if (this.contentMode || (previousFilter === undefined && filter.length > 0)) search();
    else queryDisposables.add(new RunOnceScheduler(search, 200)).schedule();
    updateBusy();
    return accepted([...fast, { id: 'search-pending', label: t('quickAccess.querying') }]);
  }

  private contentCategories(run: AccessRun, filter: string): ResourcePick[] {
    const categories = contentChoices.map(choice => ({ id: choice.id, label: searchCategoryLabel(choice.category), description: t(choice.descriptionKey),
      accept: () => this.report(this.chooseContentCategories(run, [choice.category])) }));
    return [
      ...categories.slice(0, 2),
      { id: 'content-category-file', label: searchCategoryLabel('文件'), description: t('quickAccess.content.files'), accept: () => {
        this.assertAccess(run);
        run.picker.hide();
        const providerOptions: AccessOptions = {
          ...run.options, contentCategories: undefined, searchOwners: run.owners, searchGroup: run.group,
        };
        this.quickInput.quickAccess.show('%' + filter, { preserveValue: true, providerOptions });
      } },
      ...categories.slice(2),
    ];
  }

  private async chooseContentCategories(run: AccessRun, initial = run.options.contentCategories ?? []): Promise<void> {
    this.assertAccess(run);
    const query = run.picker.value, activeId = run.picker.activeItems[0]?.id;
    await handoffSearchInput(run.invocation, this.quickInput, async token => {
      const result = await this.quickInput.pick(contentChoices.map(choice => ({ id: choice.id, category: choice.category,
        label: searchCategoryLabel(choice.category), description: t(choice.descriptionKey), picked: initial.includes(choice.category) })), {
        canPickMany: true, title: t('quickAccess.chooseContentCategories'), placeHolder: t('quickAccess.contentSelectionHint'),
      }, token);
      if (result) {
        if (!result.length) throw new Error(t('quickAccess.requireContentCategory'));
        return result.map(choice => choice.category);
      }
      return undefined;
    }, selected => {
        const providerOptions: AccessOptions = {
          ...run.options, contentCategories: selected ?? run.options.contentCategories, searchOwners: run.owners, searchGroup: run.group,
          searchRestore: selected ? undefined : { query, activeId },
        };
        this.quickInput.quickAccess.show(query, { preserveValue: true, providerOptions });
    });
  }

  private failure(category: string, label: string, error: unknown): ResourcePick {
    return { id: `error-${category}`, label: errorSummary(error, label),
      buttons: [{ iconClass: ThemeIcon.asClassName(Codicon.copy), tooltip: t('shell.copyDiagnostic') }],
      trigger: () => { this.report(copyTextToClipboard(errorDiagnostic(error))); return TriggerAction.NO_ACTION; } };
  }

  private async symbolPicks(run: AccessRun, active: ResourcePick, filter: string, disposables: DisposableStore, token: CancellationToken): Promise<Pick<ResourcePick>[]> {
    run.editorState.set();
    await run.editorState.openTransientEditor({ resource: active.resource!, options: { sourceGroup: run.group, preserveFocus: true, revealIfOpened: true } }, ACTIVE_GROUP);
    if (token.isCancellationRequested) return [];
    const reference = disposables.add(await this.instantiation.invokeFunction(accessor => accessor.get(ITextModelService).createModelReference(active.resource!)));
    if (token.isCancellationRequested) return [];
    run.symbols ??= this.instantiation.createInstance(GotoSymbolQuickAccessProvider);
    const picks = await run.symbols.getSymbolPicks(reference.object.textEditorModel, filter, { extraContainerLabel: active.label }, disposables, token);
    if (token.isCancellationRequested) return [];
    return picks.map(pick => pick.type === 'separator' ? pick : {
      ...pick, attach: undefined, id: `${active.id}:symbol:${pick.index}`, resource: active.resource,
      trigger: (_index, mods) => { this.report(this.open(run, { resource: active.resource! }, mods, false, true, pick.range?.selection)); return TriggerAction.CLOSE_PICKER; },
      accept: (mods, event) => this.report(this.open(run, { resource: active.resource! }, mods, event.inBackground, false, pick.range?.selection)),
    });
  }

  private publish(run: AccessRun, items: Pick<ResourcePick>[]): void {
    const active = run.picker.activeItems[0], keep = run.picker.keepScrollPosition;
    const selectedIds = run.picker.canSelectMany ? new Set(run.picker.selectedItems.map(item => item.id)) : undefined;
    const targets = items.filter((item): item is ResourcePick => item.type !== 'separator' && !!item.accept);
    run.publishing = true;
    try {
      run.picker.keepScrollPosition = true;
      run.picker.items = items;
      if (selectedIds) run.picker.selectedItems = targets.filter(item => selectedIds.has(item.id));
      // 恢复按身份等待原目标；目标消失时清空确认，不能改投新占行对象。
      const activeId = run.restoreId ?? (active?.accept ? active.id : undefined);
      run.picker.activeItems = activeId ? targets.filter(item => item.id === activeId) : targets.slice(0, 1);
      if (activeId && !run.picker.activeItems.length) run.restoreId = activeId;
      if (run.picker.activeItems.some(item => item.id === run.restoreId)) run.restoreId = undefined;
    } finally { run.picker.keepScrollPosition = keep; run.publishing = false; }
  }

  private recent(run: AccessRun, filter: string): { items: ResourcePick[]; pending?: Promise<ResourcePick[]> } {
    if (this.contentMode || this.category === '会话' || run.options.filesOnly || this.configuration.getValue<boolean>('search.quickOpen.includeHistory') === false) return { items: [] };
    const picks = new Map<string, ResourcePick>();
    for (const editor of this.history.getHistory()) {
      const resource = editor.resource;
      const owner = resource && editorResourceOwner(resource);
      if (!resource || !owner || !run.owners.some(target => sameSearchOwner(owner, target))) continue;
      if (this.category === 'Thread' && resource.scheme !== 'boxteam-thread') continue;
      if (run.options.handleAccept && resource.scheme !== 'boxteam-file') continue;
      const description = resource.scheme === 'boxteam-file' ? `${owner.workspaceId} · ${resource.path.split('/').slice(3, -1).join('/')}`
        : isEditorInput(editor) ? editor.getDescription() : editor.description;
      const pick = this.resourcePick(run, resource, description,
        isEditorInput(editor) ? editor.getName() : editor.label, undefined, editor);
      if (!picks.has(pick.id)) picks.set(pick.id, pick);
    }
    const items = [...picks.values()], threads = items.filter(pick => pick.resource?.scheme === 'boxteam-thread');
    const rank = (items: ResourcePick[]) => rankResourcePicks(items, filter, run.cache,
      this.configuration.getValue<string>('search.quickOpen.history.filterSortOrder') === 'recency');
    // 文件与来源沿原历史同步展示；只有 Thread 等待权威可见性确认。
    if (!threads.length) return { items: rank(items) };
    run.visibleRecentThreads ??= this.confirmRecentThreads(run, threads.slice(0, 12));
    return { items: rank(items.filter(pick => pick.resource?.scheme !== 'boxteam-thread')),
      pending: run.visibleRecentThreads.then(visible => rank(items.filter(pick => pick.resource?.scheme !== 'boxteam-thread' || visible.has(pick.id)))) };
  }

  private async confirmRecentThreads(run: AccessRun, picks: readonly ResourcePick[]): Promise<ReadonlySet<string>> {
    const groups = new Map<string, { workspaceKey: string; sessionId: string; threads: Map<string, string> }>();
    for (const pick of picks) {
      const owner = pick.editor instanceof ThreadInput ? pick.editor.owner : ThreadInput.ownerFromResource(pick.resource!);
      const workspaceKey = workspaceRequestKey(this.requestOwner(run, owner));
      const key = JSON.stringify([workspaceKey, owner.sessionId]);
      const group = groups.get(key) ?? { workspaceKey, sessionId: owner.sessionId, threads: new Map() };
      group.threads.set(owner.threadId, pick.id);
      groups.set(key, group);
    }
    const visible = new Set<string>();
    await Promise.all([...groups.values()].map(async ({ workspaceKey, sessionId, threads }) => {
      try {
        const page = await listThreadDirectory(0, workspaceKey, sessionId, {
          recent: [...threads.keys()], limit: 1, signal: run.signal,
        });
        for (const thread of page.recent) {
          const id = threads.get(thread.thread_id);
          if (id) visible.add(id);
        }
      } catch (error) {
        if (run.signal.aborted) return;
        // 权威不存在时仍沿原删除历史入口解释原因并允许移除。
        if (isSessionUnavailableError(error)) for (const id of threads.values()) visible.add(id);
        else this.notifications.error(errorSummary(error));
      }
    }));
    return visible;
  }

  private resourcePick(run: AccessRun, resource: URI, description?: string, title = basename(resource), detail?: string,
    editor?: EditorInput | IResourceEditorInput, message?: TurnMessageMatchDTO, trace?: TraceMatchDTO, reference?: { uri: string; owner: WorkspaceOwner }): ResourcePick {
    if (run.options.resourceSelection === 'thread') return { id: resource.toString(), resource, label: title, description, detail,
      buttons: [], accept: () => {} };
    const side = run.options.includeOpenToSideButton !== false;
    const dirty = editor && isEditorInput(editor) && editor.isDirty() && !editor.isSaving();
    const copyReference = !run.options.fileSearchDelegate && !run.options.handleAccept && supportsResourceReference(resource);
    const forkThread = copyReference && resource.scheme === 'boxteam-thread' && !message && !trace;
    const location: ThreadEditorOptions | undefined = message ? { boxteamMessage: message } : trace ? { boxteamTrace: trace } : undefined;
    const input = editor ?? { resource, label: title, options: location };
    const open = (mods: IKeyMods, background: boolean, side = false) => reference
      ? this.openResource(run, reference.uri, reference.owner, title, mods, background, side, resource.scheme === 'boxteam-file' ? { selection: run.range } : location)
      : this.open(run, input, mods, background, side);
    return { id: message ? `${resource.toString()}#${message.reference!.item_id}/${message.reference!.start_codepoint}`
      : trace ? `${resource.toString()}#trace/${trace.reference!.event_id}/${trace.reference!.start_codepoint}` : resource.toString(), resource, editor, label: title, description, detail,
      ariaLabel: `${title} ${description ?? ''}${dirty ? t('quickAccess.unsavedSuffix') : ''}`,
      iconClass: ThemeIcon.asClassName(resource.scheme === 'boxteam-thread' ? Codicon.commentDiscussion : Codicon.file),
      buttons: [...(side ? [this.sideButton] : []),
        ...(editor ? [{ iconClass: ThemeIcon.asClassName(dirty ? Codicon.circleFilled : Codicon.close), tooltip: t('quickAccess.removeRecent'), alwaysVisible: !!dirty }] : []),
        ...(copyReference ? [{ iconClass: ThemeIcon.asClassName(Codicon.copy), tooltip: t('quickAccess.copyUri') }] : []),
        ...(forkThread ? [{ iconClass: ThemeIcon.asClassName(Codicon.repoForked), tooltip: t('quickAccess.forkContext') }] : [])],
      trigger: (index, mods) => {
        this.assertAccess(run);
        if (side && index === 0) { this.report(open(mods, false, true)); return TriggerAction.CLOSE_PICKER; }
        if (editor && index === Number(side)) { this.history.removeFromHistory(editor); return TriggerAction.REMOVE_ITEM; }
        if (copyReference && index === Number(side) + Number(!!editor)) {
          this.report(this.instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand(COPY_RESOURCE_URI, resource)));
        }
        if (forkThread && index === Number(side) + Number(!!editor) + Number(copyReference)) {
          const owner = editor instanceof ThreadInput ? editor.owner : ThreadInput.ownerFromResource(resource);
          this.report(this.instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand(sessionActionCommands.fork, {
            owner: this.requestOwner(run, reference?.owner ?? owner), sessionId: owner.sessionId, source: { threadId: owner.threadId },
          })));
          return TriggerAction.CLOSE_PICKER;
        }
        return TriggerAction.NO_ACTION;
      },
      accept: (mods, event) => this.report(open(mods, event.inBackground)),
    };
  }

  private sessionPick(run: AccessRun, owner: WorkspaceOwner, sessionId: string, uri: string, title: string, description: string, detail: string, requestLog?: LLMRequestLogMatchDTO): ResourcePick {
    const target = { owner: this.requestOwner(run, owner), sessionId };
    const selection = run.options.resourceSelection === 'session';
    const side = !selection && run.options.includeOpenToSideButton !== false;
    const manage = !selection && !requestLog && !run.options.handleAccept;
    const action = (kind: SessionAction) => {
      this.assertAccess(run);
      this.report(this.instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand(sessionActionCommands[kind], target)));
    };
    const open = (mods: IKeyMods, background: boolean, side = false) => this.openResource(run, uri, owner, title, mods, background, side,
      requestLog ? { boxteamRequestLog: requestLog } : undefined);
    return { id: requestLog ? `request:${searchOwnerKey(owner)}/${sessionId}/${requestLog.reference!.file_name}/${requestLog.reference!.start_codepoint}` : `session:${searchOwnerKey(owner)}/${sessionId}`, sessionTarget: target, label: title, description, detail,
      iconClass: ThemeIcon.asClassName(Codicon.commentDiscussion),
      buttons: [...(side ? [this.sideButton] : []),
        ...(manage ? [{ iconClass: ThemeIcon.asClassName(Codicon.edit), tooltip: t('quickAccess.renameSession') },
          { iconClass: ThemeIcon.asClassName(Codicon.repoForked), tooltip: t('quickAccess.forkContext') },
          { iconClass: ThemeIcon.asClassName(Codicon.trash), tooltip: t('quickAccess.deleteSession') }] : [])],
      trigger: (index, mods) => {
        if (side && index === 0) { this.report(open(mods, false, true)); return TriggerAction.CLOSE_PICKER; }
        if (manage) { action((['rename', 'fork', 'delete'] as const)[index - Number(side)]); return TriggerAction.CLOSE_PICKER; }
        return TriggerAction.NO_ACTION;
      },
      accept: selection ? () => {} : (mods, event) => this.report(open(mods, event.inBackground)) };
  }

  private folderPick(run: AccessRun, owner: WorkspaceOwner, nodeId: string, label: string, description: string, detail: string): ResourcePick {
    if (run.options.resourceSelection) return { id: `folder:${searchOwnerKey(owner)}/${nodeId}`, label, description, detail, pickable: false };
    return { id: `folder:${searchOwnerKey(owner)}/${nodeId}`, label, description, detail,
      iconClass: ThemeIcon.asClassName(Codicon.folder),
      accept: (_mods, event) => this.report((async () => {
        this.assertAccess(run);
        const target = await gateway.resolveWorkspaceTarget(this.requestOwner(run, owner));
        this.assertAccess(run);
        const view = await this.views.openView<SessionNavigation>('boxteam.sessions', !event.inBackground);
        if (!view) throw new Error(t('quickAccess.sessionNavigationUnavailable'));
        await view.revealFolder(target, nodeId, !event.inBackground);
      })()) };
  }

  private logPick(run: AccessRun, location: GatewayDiagnosticLogLocateRequest, gatewayConnectionId: string | undefined,
    label: string, description: string, detail: string): ResourcePick {
    const reference = location.reference!;
    return { id: `log:${reference.gateway_id}/${gatewayConnectionId ? `${gatewayConnectionId}/` : ''}${reference.log_id}/${reference.device}/${reference.inode}/${reference.line_start}/${reference.content_version}/${reference.start_codepoint}`,
      label, description, detail, iconClass: ThemeIcon.asClassName(Codicon.output),
      accept: (_mods, event) => this.report((async () => {
        this.assertAccess(run);
        await this.instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand('boxteam.output.openLog',
          { gateway_id: reference.gateway_id, gateway_connection_id: gatewayConnectionId,
            workspace_id: location.scope?.workspace_ids[0], log_id: reference.log_id, location }));
      })()) };
  }

  private async chooseScope(run: AccessRun): Promise<void> {
    this.assertAccess(run);
    const query = run.picker.value, activeId = run.picker.activeItems[0]?.id;
    await handoffSearchInput(run.invocation, this.quickInput, token => chooseSearchOwners(this.quickInput, run.owners, token), selected => {
        const providerOptions: AccessOptions = { ...run.options, searchGroup: run.group, searchOwners: selected ?? run.owners,
          searchRestore: selected ? undefined : { query, activeId } };
        this.quickInput.quickAccess.show(query, { preserveValue: true, providerOptions });
    });
  }

  private openPinned(): boolean {
    return this.configuration.getValue<boolean>('workbench.editor.enablePreviewFromQuickOpen') === false
      || this.configuration.getValue<boolean>('workbench.editor.enablePreview') === false;
  }

  private get sideButton() {
    const down = this.configuration.getValue<string>('workbench.editor.openSideBySideDirection') === 'down';
    return { iconClass: ThemeIcon.asClassName(down ? Codicon.splitVertical : Codicon.splitHorizontal),
      tooltip: t(down ? 'workbench.fileMenu.openBelow' : 'quickAccess.openToSide') };
  }

  private assertAccess(run: AccessRun): void {
    run.invocation.assert();
  }

  private requestOwner(run: AccessRun, owner: WorkspaceRouteOwner): WorkspaceRouteOwner {
    const route = run.options.searchRoute;
    return {
      gatewayId: owner.gatewayId, workspaceId: owner.workspaceId,
      gatewayConnectionId: route?.gateway_id === owner.gatewayId && route.workspace_id === owner.workspaceId
        ? route.gateway_connection_id : owner.gatewayConnectionId,
    };
  }

  private async openResource(run: AccessRun, uri: string, owner: WorkspaceOwner, title: string, mods: IKeyMods, background: boolean, side: boolean, location?: ResourceOpenOptions['editorOptions']): Promise<void> {
    return run.invocation.run(async () => {
    this.assertAccess(run);
    const openToSide = side || mods.alt || this.openPinned() && mods.ctrlCmd;
    const options: ResourceOpenOptions = { fromUserGesture: true, boxteamResourceOwner: this.requestOwner(run, owner), boxteamResourceLabel: title,
      openToSide,
      editorOptions: { ...location, sourceGroup: run.group, pinned: mods.ctrlCmd || background || this.openPinned(), preserveFocus: background } };
    if (openToSide) {
      await run.editorState.restore();
      this.assertAccess(run);
    }
    // 搜索只交原 owner 的公开地址与独立位置；解析、路由及精确 Thread 归原 Opener。
    if (!this.groups.getGroup(run.group)) throw new Error(t('quickAccess.invokingGroupClosed'));
    await this.opener.open(uri, options);
    });
  }

  private async open(run: AccessRun, editor: EditorInput | IResourceEditorInput, mods: IKeyMods, background: boolean, side = false, selection?: IRange): Promise<void> {
    return run.invocation.run(async () => {
    this.assertAccess(run);
    if (!this.groups.getGroup(run.group)) throw new Error(t('quickAccess.invokingGroupClosed'));
    const group = side || mods.alt || this.openPinned() && mods.ctrlCmd ? SIDE_GROUP : ACTIVE_GROUP;
    const options = { sourceGroup: run.group, pinned: mods.ctrlCmd || background || this.openPinned(), preserveFocus: background,
      selection: editor.resource?.scheme === 'boxteam-thread' ? undefined : selection ?? run.range };
    if (group === SIDE_GROUP) {
      await run.editorState.restore();
      this.assertAccess(run);
    }
    if (!this.groups.getGroup(run.group)) throw new Error(t('quickAccess.invokingGroupClosed'));
    if (isEditorInput(editor)) await this.editors.openEditor(editor, options, group);
    else await this.editors.openEditor({ ...editor, options: { ...editor.options, ...options } }, group);
    });
  }

  private help(run: AccessRun): ResourcePick[] {
    const picks = Registry.as<IQuickAccessRegistry>(Extensions.Quickaccess).getQuickAccessProviders(this.contexts)
      .flatMap(provider => provider.helpEntries.filter(entry => entry.commandCenterOrder !== undefined).map(entry => ({ provider, entry })))
      .sort((left, right) => left.entry.commandCenterOrder! - right.entry.commandCenterOrder!)
      .map(({ provider, entry }): ResourcePick & { order: number } => ({ id: 'help:' + provider.prefix, label: entry.commandCenterLabel ?? entry.description,
        order: entry.commandCenterOrder!,
        description: entry.prefix ?? provider.prefix, ariaLabel: `${entry.commandCenterLabel ?? entry.description}, ${entry.description}`,
        keybinding: entry.commandId ? this.keybindings.lookupKeybinding(entry.commandId) : undefined,
        accept: () => {
          const providerOptions: AccessOptions = { ...run.options, searchOwner: run.owner,
            includeHelp: provider.prefix ? run.options.includeHelp : false };
          this.quickInput.quickAccess.show(provider.prefix, { preserveValue: true, providerOptions });
        } }));
    return picks.sort((left, right) => left.order - right.order);
  }

  private report(operation: Promise<unknown>): Promise<unknown> { return operation.catch(error => this.notifications.error(error)); }
}

export function selectDefaultSearchDescriptor(descriptor: IQuickAccessProviderDescriptor): IQuickAccessProviderDescriptor {
  return { ...descriptor, ctor: WorkspaceQuickAccess, placeholder: t('quickAccess.defaultPlaceholder') };
}
