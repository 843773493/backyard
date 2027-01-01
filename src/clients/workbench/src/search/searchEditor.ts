import { waitForWorkspaceStartup } from '../workspace/workspaceContext.js';
import { LIFECYCLE_REQUEST_TIMEOUT_MS } from '../../../web/src/api/http.js';
import { t } from '../../../shared/core/i18n/index.js';
import { Button } from '../../upstream/src/vs/base/browser/ui/button/button.js';
import { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { isCancellationError } from '../../upstream/src/vs/base/common/errors.js';
import type { IMarkdownString } from '../../upstream/src/vs/base/common/htmlContent.js';
import { ServiceCollection } from '../../upstream/src/vs/platform/instantiation/common/serviceCollection.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { defaultButtonStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { IWorkspaceContextService } from '../../upstream/src/vs/platform/workspace/common/workspace.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { createEditorOpenError, type IEditorOpenContext } from '../../upstream/src/vs/workbench/common/editor.js';
import { SearchEditor } from '../../upstream/src/vs/workbench/contrib/searchEditor/browser/searchEditor.js';
import { SearchEditorInput } from '../../upstream/src/vs/workbench/contrib/searchEditor/browser/searchEditorInput.js';
import type { SearchConfiguration } from '../../upstream/src/vs/workbench/contrib/searchEditor/browser/constants.js';
import { QueryBuilder, type ITextQueryBuilderOptions } from '../../upstream/src/vs/workbench/services/search/common/queryBuilder.js';
import type { IPatternInfo, ITextQuery } from '../../upstream/src/vs/workbench/services/search/common/search.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { parseSearchEditorScope, searchEditorScopeKey, type SearchEditorScope } from './editorScope.js';
import { SearchWorkspaceContext, type SearchScope } from './scope.js';
import { captureSearchOwner, loadSearchScope } from './target.js';
import { errorMessage, errorSummary, isErrorReported } from '../../../web/src/utils/errorMessage.js';

/** 发起时捕获，恢复／factory 入口不得调用它来猜历史范围。 */
export function captureNewSearchEditorScope(editors: IEditorService, supplied?: SearchEditorScope): Promise<SearchEditorScope> {
  const explicit = parseSearchEditorScope(supplied);
  if (explicit) return Promise.resolve(explicit);
  if (editors.activeEditor instanceof SearchEditorInput) {
    const existing = parseSearchEditorScope(editors.activeEditor.tryReadConfigSync()?.scope);
    if (existing) return Promise.resolve(existing);
  }
  const owner = captureSearchOwner(editors);
  return loadSearchScope([owner], new AbortController().signal).then(scope => ({ ...scope, kind: 'workspace' }));
}

/** 原 Pane／Input／模型不变；每个 Pane 的 QueryBuilder 只观察这个输入的范围。 */
export class ScopedSearchEditor extends SearchEditor {
  private readonly searchContext = this._register(new SearchWorkspaceContext());
  private readonly scopedInstantiation = this._register(this.instantiationService.createChild(
    new ServiceCollection([IWorkspaceContextService, this.searchContext])));
  private scopeButton?: Button;
  private scopeGeneration = 0;
  private inputGeneration = 0;
  private scopeKey: string | undefined;
  private pendingScope = Promise.resolve();
  private scopeFailure: unknown;
  private scopeRequest?: AbortController;

  protected override createEditor(parent: HTMLElement): void {
    super.createEditor(parent);
    this.scopeButton = this._register(new Button(this.queryEditorContainer, { ...defaultButtonStyles, secondary: true }));
    this.scopeButton.element.classList.add('backyard-search-scope');
    this.scopeButton.label = t('quickAccess.editor.chooseScope');
    this._register(this.scopeButton.onDidClick(() => { void this.chooseScope().catch(error => this.reportFailure(error)); }));
  }

  private reportFailure(error: unknown): void {
    if (!isCancellationError(error) && !isErrorReported(error)) this.instantiationService.invokeFunction(accessor =>
      accessor.get(INotificationService).error(error instanceof Error ? error : errorMessage(error)));
  }

  protected override getReadonlyConfiguration(isReadonly: boolean | IMarkdownString | undefined) {
    return super.getReadonlyConfiguration(!this.scopeKey || this.scopeFailure !== undefined ? true : isReadonly);
  }

  private bindScope(scope: SearchEditorScope | undefined): Promise<void> {
    const key = searchEditorScopeKey(scope);
    if (key === this.scopeKey) return this.pendingScope;
    this.cancelInputSearch();
    const generation = ++this.scopeGeneration;
    this.scopeRequest?.abort();
    const controller = this.scopeRequest = new AbortController();
    this.scopeKey = key;
    this.scopeFailure = new Error(t('quickAccess.editor.validating'));
    if (this.input) this.updateReadonly(this.input);
    if (this.scopeButton) this.scopeButton.label = t('quickAccess.editor.validatingProgress');
    this.pendingScope = (async () => {
      if (!scope) throw new Error(t('quickAccess.editor.historyScopeMissing'));
      let resolved = scope;
      if (scope.kind === 'workspace') {
        // 只重解已登记路由；不启动、连接目标，也不使用现在的配置推测旧根。
        const workspaces = await Promise.all(scope.workspaces.map(async target => {
          const current = await gateway.resolveWorkspaceTarget(target, controller.signal);
          if (current.starting) await waitForWorkspaceStartup(current, controller.signal, performance.now() + LIFECYCLE_REQUEST_TIMEOUT_MS);
          else if (current.status !== 'ready') throw new Error(t('quickAccess.editor.workspaceUnavailable', current.name, current.status));
          const folder = target.folderUri && decodeURIComponent(target.folderUri.slice(target.rootUri.length + 1));
          return { ...target, label: folder ? `${current.name} › ${folder}` : current.name };
        }));
        if (generation !== this.scopeGeneration) return;
        resolved = { ...scope, workspaces };
      }
      await this.searchContext.updateScope(resolved.kind === 'workspace' ? resolved : { version: 1, workspaces: [] });
      if (generation !== this.scopeGeneration) return;
      this.scopeFailure = undefined;
      if (this.input) this.updateReadonly(this.input);
      if (this.scopeButton) this.scopeButton.label = resolved.kind === 'native' ? t('quickAccess.editor.nativeScope')
        : t('quickAccess.editor.scope', resolved.workspaces.map(target => target.label).join(t('quickAccess.listSeparator')));
    })().catch(error => {
      if (generation !== this.scopeGeneration) return;
      controller.abort();
      this.scopeFailure = error;
      if (this.input) this.updateReadonly(this.input);
      if (this.scopeButton) this.scopeButton.label = errorSummary(error);
    });
    return this.pendingScope;
  }

  override async setInput(input: SearchEditorInput, options: IEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken): Promise<void> {
    const generation = ++this.inputGeneration;
    this.cancelInputSearch();
    this.invalidateScope();
    try {
      const { configurationModel } = await input.resolveModels();
      if (token.isCancellationRequested || generation !== this.inputGeneration) return;
      await this.bindScope(parseSearchEditorScope(configurationModel.config.scope));
      if (token.isCancellationRequested || generation !== this.inputGeneration) return;
      await super.setInput(input, options, context, token);
    } catch (error) {
      if (token.isCancellationRequested || generation !== this.inputGeneration) return;
      throw createEditorOpenError(error instanceof Error ? error : String(error), [], { forceMessage: true });
    }
  }

  override setSearchConfig(config: Partial<Readonly<SearchConfiguration>>): void {
    const paused = this.pauseSearching;
    this.pauseSearching = true;
    try {
      super.setSearchConfig(config);
      void this.bindScope(parseSearchEditorScope(this.input instanceof SearchEditorInput ? this.input.tryReadConfigSync()?.scope : undefined));
    } finally { this.pauseSearching = paused; }
  }

  override async triggerSearch(options?: Parameters<SearchEditor['triggerSearch']>[0]): Promise<void> {
    if (this.pauseSearching) return;
    const input = this.input, generation = this.scopeGeneration;
    await this.pendingScope;
    if (input !== this.input || generation !== this.scopeGeneration) return;
    try {
      if (this.scopeFailure) throw this.scopeFailure;
      await super.triggerSearch(options);
    } catch (error) { this.reportFailure(error); }
  }

  protected override buildTextQuery(content: IPatternInfo, options: ITextQueryBuilderOptions, config: SearchConfiguration): ITextQuery {
    const scope = parseSearchEditorScope(config.scope);
    if (!scope || this.scopeFailure) throw this.scopeFailure ?? new Error(t('quickAccess.editor.scopeRequired'));
    return scope.kind === 'native' ? super.buildTextQuery(content, options, config)
      : this.scopedInstantiation.createInstance(QueryBuilder).text(content, this.searchContext.getWorkspace().folders.map(folder => folder.uri), options);
  }

  private async chooseScope(): Promise<void> {
    const input = this.input, generation = this.inputGeneration;
    const snapshot = workspaceContext.getSnapshot();
    if (snapshot.loading || snapshot.error || !snapshot.gatewayId) throw new Error(snapshot.error ?? t('quickAccess.scope.registrationPending'));
    const current = input instanceof SearchEditorInput ? parseSearchEditorScope(input.tryReadConfigSync()?.scope) : undefined;
    const picks = snapshot.workspaces.map(target => {
      const owner = gatewayWorkspaceOwner(target);
      return { label: target.name, description: target.status, target: owner, picked: current?.kind === 'workspace'
        && current.workspaces.some(item => item.workspaceId === owner.workspaceId && item.gatewayId === owner.gatewayId) };
    });
    const selected = await this.instantiationService.invokeFunction(accessor => accessor.get(IQuickInputService).pick(picks,
      { canPickMany: true, title: t('quickAccess.editor.workspacesTitle'), placeHolder: t('quickAccess.editor.workspacesHint') }));
    if (!selected?.length || !(input instanceof SearchEditorInput) || this.input !== input || generation !== this.inputGeneration) return;
    this.cancelInputSearch();
    const scopeGeneration = ++this.scopeGeneration;
    this.scopeRequest?.abort();
    const controller = this.scopeRequest = new AbortController();
    this.scopeKey = undefined;
    this.scopeFailure = new Error(t('quickAccess.editor.validatingNew'));
    this.updateReadonly(input);
    if (this.scopeButton) this.scopeButton.label = t('quickAccess.editor.validatingNewProgress');
    const data = await input.resolveModels();
    if (this.input !== input || generation !== this.inputGeneration || scopeGeneration !== this.scopeGeneration) return;
    data.resultsModel.setValue('');
    input.setMatchRanges([]);
    input.setDirty(true);
    let selectedScope: SearchScope;
    try {
      selectedScope = await loadSearchScope(selected.map(item => item.target), controller.signal);
    } catch (error) {
      controller.abort();
      if (this.input !== input || generation !== this.inputGeneration || scopeGeneration !== this.scopeGeneration) return;
      this.scopeFailure = error;
      if (this.scopeButton) this.scopeButton.label = errorSummary(error);
      throw error;
    }
    if (this.input !== input || generation !== this.inputGeneration || scopeGeneration !== this.scopeGeneration) return;
    const scope: SearchEditorScope = { ...selectedScope, kind: 'workspace' };
    this.setSearchConfig({ scope });
    await this.pendingScope;
    if (this.scopeFailure) throw this.scopeFailure;
    await this.triggerSearch();
  }

  private invalidateScope(): void {
    ++this.scopeGeneration;
    this.scopeRequest?.abort();
    this.scopeKey = undefined;
    this.scopeFailure = new Error(t('quickAccess.editor.unbound'));
    this.pendingScope = this.searchContext.updateScope({ version: 1, workspaces: [] });
  }

  override clearInput(): void { ++this.inputGeneration; this.invalidateScope(); super.clearInput(); }
  override dispose(): void { ++this.inputGeneration; this.cancelInputSearch(); this.invalidateScope(); super.dispose(); }
}
