import { join } from 'node:path';
import { pruneUnusedImportsAndConstants } from '../extensions/extensionManagementTransform.mjs';

export const quickAccessSourcePaths = [
  'src/vs/workbench/services/search/common/queryBuilder.ts',
  'src/vs/workbench/browser/quickaccess.ts',
  'src/vs/platform/quickinput/common/quickAccess.ts',
  'src/vs/platform/quickinput/common/quickInput.ts',
  'src/vs/platform/quickinput/browser/quickInputList.ts',
  'src/vs/platform/quickinput/browser/quickAccess.ts',
  'src/vs/platform/quickinput/browser/pickerQuickAccess.ts',
  'src/vs/platform/quickinput/browser/helpQuickAccess.ts',
  'src/vs/workbench/contrib/search/browser/search.contribution.ts',
  'src/vs/workbench/contrib/search/browser/searchQuickAccess.contribution.ts',
  'src/vs/workbench/contrib/search/browser/searchChatContext.ts',
  'src/vs/workbench/contrib/chat/browser/actions/chatContextActions.ts',
  'src/vs/workbench/contrib/search/browser/searchView.ts',
  'src/vs/workbench/contrib/search/browser/searchTreeModel/searchModel.ts',
  'src/vs/workbench/contrib/search/browser/searchTreeModel/match.ts',
  'src/vs/workbench/contrib/search/browser/quickTextSearch/textSearchQuickAccess.ts',
];

export function transformQuickAccess(root, path, contents, replaceOnce) {
    const upstream = join(root, 'upstream');
    if (path === join(upstream, 'src/vs/workbench/services/search/common/queryBuilder.ts')) {
      const commonQuery = 'private commonQuery(folderResources: (IWorkspaceFolderData | URI)[] = [], options: ICommonQueryBuilderOptions = {}): ICommonQueryProps<uri> {';
      contents = replaceOnce(contents, commonQuery, `${commonQuery}\noptions = scopeQueryOptions(this.workspaceContextService, folderResources, options);`);
      const queryProps = 'const queryProps: ICommonQueryProps<uri> = {';
      contents = replaceOnce(contents, queryProps, `assertSearchFolders(this.workspaceContextService, folderQueries);\n${queryProps}`);
      // 业务 Provider 按完整 URI 选精确已打开文件，避免原 fsPath 分支重建为其它 authority 的根。
      contents = replaceOnce(contents, 'if (options.onlyOpenEditors) {', 'if (options.onlyOpenEditors && !scopedSearch(this.workspaceContextService)) {');
      contents = `import { scopeQueryOptions, assertSearchFolders, scopedSearch } from ${JSON.stringify(join(root, 'src/search/scope.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/browser/quickaccess.ts')) {
      // 文本、Thread 和其它编辑器共用原 Pane 视图态合同，不限定 Monaco 控件。
      contents = replaceOnce(contents, "import { getIEditor } from '../../editor/browser/editorBrowser.js';\n", '');
      contents = replaceOnce(contents, "import { ICodeEditorViewState, IDiffEditorViewState } from '../../editor/common/editorCommon.js';\n", '');
      contents = replaceOnce(contents, 'state: ICodeEditorViewState | IDiffEditorViewState | undefined;', 'state: object | undefined;');
      contents = replaceOnce(contents, 'getIEditor(activeEditorPane.getControl())?.saveViewState() ?? undefined', 'activeEditorPane.getViewState()');
      // hide 会释放 Provider；异步关闭前先消费本次状态，不能在 await 后读取已 reset 的字段。
      contents = replaceOnce(contents, '\tasync restore(): Promise<void> {\n\t\tif (this.editorViewState) {\n\t\t\tfor (const editor of this.openedTransientEditors) {',
        '\tasync restore(): Promise<void> {\n\t\tconst editorViewState = this.editorViewState;\n\t\tconst openedTransientEditors = [...this.openedTransientEditors];\n\t\tthis.reset();\n\t\tif (editorViewState) {\n\t\t\tfor (const editor of openedTransientEditors) {');
      contents = replaceOnce(contents, '\t\t\tawait this.editorViewState.group.openEditor(this.editorViewState.editor, {\n\t\t\t\tviewState: this.editorViewState.state,',
        '\t\t\tawait editorViewState.group.openEditor(editorViewState.editor, {\n\t\t\t\tviewState: editorViewState.state,');
      contents = replaceOnce(contents, '\n\t\t\tthis.reset();\n\t\t}\n\t}\n\n\treset()', '\n\t\t}\n\t}\n\n\treset()');
    }
    if (path === join(upstream, 'src/vs/platform/quickinput/common/quickAccess.ts')) {
      contents = replaceOnce(contents, 'export interface IQuickAccessOptions {',
        'export interface IQuickAccessOptions {\n/** 仅 pick 显式启用原 QuickPick 多选，show 保持原打开行为。 */\nreadonly canPickMany?: boolean;');
    }
    if (path === join(upstream, 'src/vs/platform/quickinput/common/quickInput.ts')) {
      contents = replaceOnce(contents, "\ttype?: 'item';", "\ttype?: 'item';\n\t/** 诊断项仍可展示和操作，但不计入搜索结果。 */\n\texcludeFromResultCount?: boolean;");
    }
    if (path === join(upstream, 'src/vs/platform/quickinput/browser/quickInputList.ts')) {
      // CountBadge 与 aria-live 共用原 visibleCount，不另建搜索计数状态。
      contents = replaceOnce(contents, 'this._itemElements.filter(e => !e.hidden).length',
        'this._itemElements.filter(e => !e.hidden && !e.item.excludeFromResultCount).length');
    }
    if (path === join(upstream, 'src/vs/platform/quickinput/browser/quickAccess.ts')) {
      contents = replaceOnce(contents, '@IContextKeyService private readonly contextKeyService: IContextKeyService',
        '@IContextKeyService private readonly contextKeyService: IContextKeyService,\n@IEditorService private readonly editors: IEditorService,\n@IEditorGroupsService private readonly groups: IEditorGroupsService');
      // 只选择需要自己的完成回执；同前缀的展示浮层不能替它接受结果。
      contents = replaceOnce(contents, 'if (visibleQuickAccess && descriptor && visibleDescriptor === descriptor) {',
        'if (!pick && visibleQuickAccess && descriptor && visibleDescriptor === descriptor) {');
      contents = replaceOnce(contents, '\t\t// Rewrite the filter value based on certain rules unless disabled', 'options = prepareSearchInvocation(options, this.editors, this.editors.activeEditorPane?.scopedContextKeyService || this.contextKeyService, this.groups.activeGroup.id);\n\t\t// Rewrite the filter value based on certain rules unless disabled');
      const picker = 'const picker = disposables.add(this.quickInputService.createQuickPick({ useSeparators: true }));';
      contents = replaceOnce(contents, picker, `${picker}\nconst canPickMany = pick && options?.canPickMany === true;\npicker.canSelectMany = canPickMany;`);
      contents = replaceOnce(contents, 'const disposables = new DisposableStore();\n\t\tconst picker', 'const disposables = new DisposableStore();\nconst invocation = (options?.providerOptions as SearchInvocationOptions).searchInvocation!;\ndisposables.add(invocation.retain());\n\t\tconst picker');
      contents = replaceOnce(contents, 'let pickPromise: DeferredPromise<IQuickPickItem[]> | undefined = undefined;',
        'let pickPromise: DeferredPromise<IQuickPickItem[]> | undefined = undefined;\nlet didAccept = false;');
      contents = replaceOnce(contents, 'e.veto();\n\t\t\t\tpicker.hide();', 'e.veto();\n\t\t\t\tdidAccept = true;\n\t\t\t\tpicker.hide();');
      // 勾选会提前写 selectedItems，只有明确接受才能将多选结果交给调用方。
      contents = replaceOnce(contents, 'if (picker.selectedItems.length === 0) {',
        'const selectedItems = canPickMany && !didAccept ? [] : picker.selectedItems.slice(0);\nif (selectedItems.length === 0) {');
      contents = replaceOnce(contents, 'pickPromise?.complete(picker.selectedItems.slice(0));', 'pickPromise?.complete(selectedItems);');
      contents = `import { prepareSearchInvocation, type SearchInvocationOptions } from ${JSON.stringify(join(root, 'src/search/target.js'))};\nimport { IEditorService } from ${JSON.stringify(join(root, 'upstream/src/vs/workbench/services/editor/common/editorService.js'))};\nimport { IEditorGroupsService } from ${JSON.stringify(join(root, 'upstream/src/vs/workbench/services/editor/common/editorGroupsService.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/platform/quickinput/browser/pickerQuickAccess.ts')) {
      contents = replaceOnce(contents, 'runOptions.handleAccept?.(picker.activeItems[0], event.inBackground);',
        'runSearchAction(runOptions, () => runOptions.handleAccept?.(picker.activeItems[0], event.inBackground));');
      contents = replaceOnce(contents, 'item.accept(picker.keyMods, event);', 'runSearchAction(runOptions, () => item.accept!({ ...picker.keyMods }, { ...event }));');
      contents = replaceOnce(contents, 'item.attach!(picker.keyMods, event);', 'runSearchAction(runOptions, () => item.attach!({ ...picker.keyMods }, { ...event }));');
      contents = replaceOnce(contents, 'const result = item.trigger(buttonIndex, picker.keyMods);',
        'const result = runSearchAction(runOptions, () => item.trigger!(buttonIndex, { ...picker.keyMods }));');
      contents = `import { runSearchAction } from ${JSON.stringify(join(root, 'src/search/quickAccess/quickAccessInvocation.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/platform/quickinput/browser/helpQuickAccess.ts')) {
      contents = replaceOnce(contents, 'provide(picker: IQuickPick<IHelpQuickAccessPickItem, { useSeparators: true }>): IDisposable {',
        'provide(picker: IQuickPick<IHelpQuickAccessPickItem, { useSeparators: true }>, _token: CancellationToken, options?: AnythingQuickAccessProviderRunOptions): IDisposable {');
      contents = replaceOnce(contents, 'this.quickInputService.quickAccess.show(item.prefix, { preserveValue: true });',
        'const providerOptions: AnythingQuickAccessProviderRunOptions = { ...options, includeHelp: item.prefix ? options?.includeHelp : false };\nthis.quickInputService.quickAccess.show(item.prefix, { preserveValue: true, providerOptions });');
      contents = replaceOnce(contents, 'this.quickInputService.quickAccess.show(providerDescriptor.prefix, { preserveValue: true });',
        'this.quickInputService.quickAccess.show(providerDescriptor.prefix, { preserveValue: true, providerOptions: options });');
      contents = `import type { CancellationToken } from '../../../base/common/cancellation.js';\nimport type { AnythingQuickAccessProviderRunOptions } from '../common/quickAccess.js';\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/search.contribution.ts')) {
      contents = replaceOnce(contents, 'ctorDescriptor: new SyncDescriptor(SearchView),', 'ctorDescriptor: new SyncDescriptor(ScopedSearchView),');
      contents = replaceOnce(contents, "import { SearchView } from './searchView.js';",
        `import { ScopedSearchView } from ${JSON.stringify(join(root, 'src/search/searchView.js'))};`);
      contents = replaceOnce(contents, 'quickAccessRegistry.registerQuickAccessProvider({', 'quickAccessRegistry.registerQuickAccessProvider(selectTextSearchDescriptor({');
      contents = replaceOnce(contents, '\n});\n\n// Configuration', '\n}));\n\n// Configuration');
      const symbolsSetting = contents.indexOf("\t\t'search.quickOpen.includeSymbols': {");
      const historySetting = contents.indexOf("\t\t'search.quickOpen.includeHistory': {", symbolsSetting);
      if (symbolsSetting < 0 || historySetting < 0) throw new Error('缺少固定上游的工作区符号设置');
      contents = contents.slice(0, symbolsSetting) + contents.slice(historySetting);
      contents = `import { selectTextSearchDescriptor } from ${JSON.stringify(join(root, 'src/search/quickAccess/textQuickAccess.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/searchQuickAccess.contribution.ts')) {
      const symbolRegistration = contents.indexOf('\n\nquickAccessRegistry.registerQuickAccessProvider({\n\tctor: SymbolsQuickAccessProvider,');
      if (symbolRegistration < 0) throw new Error('缺少固定上游的工作区符号注册');
      contents = contents.slice(0, symbolRegistration);
      contents = replaceOnce(contents, 'ctor: AnythingQuickAccessProvider,', 'ctor: WorkspaceQuickAccess,');
      contents = replaceOnce(contents, 'prefix: AnythingQuickAccessProvider.PREFIX,', "prefix: '',");
      const placeholder = contents.split('\n').find(line => line.includes("nls.localize('anythingQuickAccessPlaceholder'"));
      contents = replaceOnce(contents, placeholder, "\tplaceholder: t('quickAccess.defaultPlaceholder'),");
      contents = replaceOnce(contents, "import { SymbolsQuickAccessProvider } from './symbolsQuickAccess.js';\nimport './searchActionsSymbol.js';\n", '');
      contents = `import { WorkspaceQuickAccess } from ${JSON.stringify(join(root, 'src/search/quickAccess/quickAccess.js'))};
import { t } from ${JSON.stringify(join(root, '../shared/core/i18n/index.js'))};
import { CommandsRegistry } from '../../../../platform/commands/common/commands.js';
` + contents + `\nCommandsRegistry.registerCommand('workbench.action.showAllSymbols', () => { throw new Error(t('quickAccess.workspaceSymbolsRemoved')); });\n`;
      contents = pruneUnusedImportsAndConstants(path, contents);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/searchChatContext.ts')) {
      contents = replaceOnce(contents, '\t\tthis._store.add(chatContextPickService.registerChatContextItem(this._store.add(instantiationService.createInstance(SymbolsContextPickerPick))));\n', '');
      const start = contents.indexOf('class SymbolsContextPickerPick');
      const end = contents.indexOf('class FilesAndFoldersPickerPick', start);
      if (start < 0 || end < 0) throw new Error('缺少固定上游的会话符号选择器');
      contents = pruneUnusedImportsAndConstants(path, contents.slice(0, start) + contents.slice(end));
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/chat/browser/actions/chatContextActions.ts')) {
      contents = replaceOnce(contents, '\t\t\t\tAnythingQuickAccessProvider.PREFIX,\n\t\t\t\tSymbolsQuickAccessProvider.PREFIX,', "\t\t\t\t'',");
      contents = pruneUnusedImportsAndConstants(path, contents);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/searchView.ts')) {
      contents = replaceOnce(contents, '@IWorkspaceContextService private readonly contextService: IWorkspaceContextService,',
        '@IWorkspaceContextService protected readonly contextService: IWorkspaceContextService,');
      contents = replaceOnce(contents, 'private pauseSearching = false;', 'protected pauseSearching = false;');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/searchTreeModel/searchModel.ts')) {
      const declaration = 'export class SearchModelImpl extends Disposable implements ISearchModel {';
      contents = replaceOnce(contents, declaration, `${declaration}\npublic ownSearchContext(context: IDisposable): void { this._register(context); }`);
      // 只刷新本代文件分支已交付的原队列，仍拒绝原错误；旧代不能提交到新查询。
      contents = replaceOnce(contents, 'const asyncResults = req.asyncResults;', 'const asyncResults = req.asyncResults;\nconst searchTokenSource = this.currentCancelTokenSource;');
      contents = replaceOnce(contents, 'this.onSearchError(e, Date.now() - start, false);', `const branchErrors = workspaceSearchBranchErrors(e);
if (branchErrors && this.currentCancelTokenSource === searchTokenSource && !callerToken?.isCancellationRequested) {
  this.onSearchCompleted(undefined, Date.now() - start, searchInstanceID, false);
  withdrawSearchHits(this.searchResult, branchErrors);
} else {
  this.onSearchError(e, Date.now() - start, false);
}`);
      // 首次渲染遥测只观察结算；主 asyncResults 仍向调用方传播原拒绝。
      contents = replaceOnce(contents, 'Promise.race([asyncResults, progressEmitterPromise]).finally', 'Promise.race([asyncResults.then(() => undefined, () => undefined), progressEmitterPromise]).finally');
      contents = `import { workspaceSearchBranchErrors, withdrawSearchHits } from ${JSON.stringify(join(root, 'src/search/fileProvider.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/searchTreeModel/match.ts')) {
      // lcut 允许整词超出长度；有界片段的长前缀不能耗尽额度并隐藏真正命中。
      const before = "const fullBefore = this._oneLinePreviewText.substring(0, this._rangeInPreviewText.startColumn - 1), before = lcut(fullBefore, 26, '…');";
      contents = replaceOnce(contents, before, `const fullBefore = this._oneLinePreviewText.substring(0, this._rangeInPreviewText.startColumn - 1);
let before = lcut(fullBefore, 26, '…');
if (before.length > 26) before = '…' + Array.from(before).slice(-26).join('');`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/search/browser/quickTextSearch/textSearchQuickAccess.ts')) {
      contents = replaceOnce(contents, 'private editorSequencer: Sequencer;', 'private editorSequencer: Sequencer;\nprivate searchInvocationOptions?: SearchInvocationOptions;');
      contents = replaceOnce(contents, '\t\tconst disposables = new DisposableStore();', '\t\tthis.searchInvocationOptions = runOptions as SearchInvocationOptions;\n\t\tconst disposables = new DisposableStore();');
      contents = replaceOnce(contents, 'options: { preserveFocus: true, revealIfOpened: true, ignoreError: true, selection: itemMatch.range() }', 'options: { sourceGroup: this.searchInvocationOptions?.searchGroup, preserveFocus: true, revealIfOpened: true, ignoreError: true, selection: itemMatch.range() }');
      contents = replaceOnce(contents, '\t\tconst editorOptions = {', '\t\tthis.searchInvocationOptions?.searchInvocation?.assert();\n\t\tconst editorOptions = {\nsourceGroup: this.searchInvocationOptions?.searchGroup,');
      contents = replaceOnce(contents, '\t\t// this function takes this._searchModel', '\t\tthis.searchInvocationOptions?.searchInvocation?.assert();\n\t\t// this function takes this._searchModel');
      // 子类消费同一次原搜索的消息，不额外发起查询或维护另一份完成状态。
      contents = replaceOnce(contents, 'private currentAsyncSearch: Promise<ISearchComplete>', 'protected currentAsyncSearch: Promise<ISearchComplete>');
      contents = replaceOnce(contents, 'private searchModel: SearchModelImpl;', 'protected searchModel: SearchModelImpl;');
      contents = replaceOnce(contents, 'const MAX_FILES_SHOWN = 30;', 'export const MAX_FILES_SHOWN = 30;');
      contents = replaceOnce(contents, 'private _getPicksFromMatches(matches: ISearchTreeFileMatch[], limit: number,', 'protected _getPicksFromMatches(matches: ISearchTreeFileMatch[], limit = MAX_FILES_SHOWN,');
      // 达到同步文件展示上限时仍消费同一次远端结算，避免丢失失败或警告。
      contents = replaceOnce(contents, `\t\tif (matches.length >= MAX_FILES_SHOWN) {
\t\t\treturn syncResult;
\t\t}`, `if (matches.length >= MAX_FILES_SHOWN) {
  return { picks: syncResult, additionalPicks: allMatches.asyncResults.then(() => []) };
}`);
      // 由原 QueryBuilder 消费用户的 search.useIgnoreFiles，交目标文件 owner 解释规则。
      contents = replaceOnce(contents, '\tdisregardIgnoreFiles: false,\n', '');
      const transfer = `\t\tthis._viewsService.openView(VIEW_ID, false);
\t\tconst viewlet: SearchView | undefined = this._viewsService.getActiveViewWithId(VIEW_ID) as SearchView;
\t\tawait viewlet.replaceSearchModel(this.searchModel, this.currentAsyncSearch);

\t\tthis.searchModel = this._instantiationService.createInstance(SearchModelImpl);
\t\tthis.searchModel.location = SearchModelLocation.QUICK_ACCESS;`;
      contents = replaceOnce(contents, transfer, `const transferredModel = this.searchModel;
this._store.deleteAndLeak(transferredModel);
transferSearchContext(this._contextService, transferredModel);
const asyncSearch = this.currentAsyncSearch;
this.searchModel = this._register(this._instantiationService.createInstance(SearchModelImpl));
this.searchModel.location = SearchModelLocation.QUICK_ACCESS;
let viewlet: SearchView;
try {
  const view = await this._viewsService.openView<SearchView>(VIEW_ID, false);
  if (!view) throw new Error('原搜索视图不可用');
  viewlet = view;
  await viewlet.replaceSearchModel(transferredModel, asyncSearch);
} catch (error) {
  transferredModel.dispose();
  throw error;
}`);
      contents = `import type { SearchInvocationOptions } from ${JSON.stringify(join(root, 'src/search/target.js'))};\nimport { transferSearchContext } from ${JSON.stringify(join(root, 'src/search/scope.js'))};\n` + contents;
    }
    return contents;
}
