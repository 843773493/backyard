import { t } from '../../../../shared/core/i18n/index.js';
import { CancellationTokenSource, type CancellationToken } from '../../../upstream/src/vs/base/common/cancellation.js';
import { DisposableStore, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { Codicon } from '../../../upstream/src/vs/base/common/codicons.js';
import { pieceToQuery, prepareQuery } from '../../../upstream/src/vs/base/common/fuzzyScorer.js';
import { ThemeIcon } from '../../../upstream/src/vs/base/common/themables.js';
import { TriggerAction } from '../../../upstream/src/vs/platform/quickinput/browser/pickerQuickAccess.js';
import type { IQuickAccessProviderDescriptor } from '../../../upstream/src/vs/platform/quickinput/common/quickAccess.js';
import { SymbolsQuickAccessProvider, type ISymbolQuickPickItem } from '../../../upstream/src/vs/workbench/contrib/search/browser/symbolsQuickAccess.js';
import { coalesceWorkspaceSymbols, getWorkspaceSymbols, WorkspaceSymbolProviderRegistry, type IWorkspaceSymbolProvider, type WorkspaceSymbolItem } from '../../../upstream/src/vs/workbench/contrib/search/common/search.js';
import { gatewayWorkspaceKey } from '../../../../web/src/api/workspaceIdentity.js';
import { workspaceFileSource } from '../../workspace/workspaceFiles.js';
import { bindSearchInvocation, SearchInvocation, type SearchInvocationOptions } from '../target.js';
import { errorDiagnostic, errorMessage, errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { failureSummary } from '../../../../shared/core/failurePresentation.js';
import { copyTextToClipboard } from '../../../../web/src/utils/clipboard.js';

/** 明确范围只查询完整窗口工作区；原 Provider、评分与接受动作继续由上游持有。 */
export class WorkspaceSymbolsQuickAccess extends SymbolsQuickAccessProvider {
  private openToken?: CancellationToken;
  private sourceGroup?: number;
  private picker?: Parameters<SymbolsQuickAccessProvider['provide']>[0];
  private invocation?: SearchInvocation;

  private async copyDiagnostic(error: unknown, token: CancellationToken): Promise<void> {
    const picker = this.picker;
    try { await copyTextToClipboard(errorDiagnostic(error)); }
    catch (copyError) {
      if (picker && this.picker === picker && !token.isCancellationRequested) picker.validationMessage = errorSummary(copyError);
    }
  }

  override provide(picker: Parameters<SymbolsQuickAccessProvider['provide']>[0], token: CancellationToken, options: SearchInvocationOptions = {}) {
    if (options.searchOwners || options.searchOwner || options.searchOwnerError) picker.placeholder = t('quickAccess.symbols.placeholder', options.searchOwners?.map(owner => owner.workspaceId).join(t('quickAccess.listSeparator')) ?? options.searchOwner?.workspaceId ?? t('quickAccess.symbols.ownerUnavailable'));
    this.sourceGroup = options.searchGroup ?? this.editorGroupService.activeGroup.id;
    this.picker = picker;
    const access = new CancellationTokenSource(token);
    const lifetime = new DisposableStore();
    const invocation = this.invocation = bindSearchInvocation(options, lifetime, () => {
      access.cancel();
      picker.activeItems = picker.selectedItems = [];
      picker.items = [{ label: t('quickAccess.identityChangedReopen') }];
      picker.busy = false;
    });
    const opening = new CancellationTokenSource(invocation.token);
    const cancelOpening = token.onCancellationRequested(() => opening.cancel());
    const releaseOpening = opening.token.onCancellationRequested(() => { opening.dispose(); cancelOpening.dispose(); releaseOpening.dispose(); });
    this.openToken = opening.token;
    lifetime.add(super.provide(picker, access.token, options));
    return toDisposable(() => {
      access.dispose(true);
      lifetime.dispose();
      if (!picker.selectedItems.length) opening.cancel();
      if (this.picker === picker) this.picker = undefined;
    });
  }

  protected override _getPicks(filter: string, disposables: DisposableStore, token: CancellationToken, options?: SearchInvocationOptions) {
    if (token.isCancellationRequested) return [];
    if (!options?.searchOwners && !options?.searchOwner && !options?.searchOwnerError) {
      return this.getSymbolPicks(filter, { openToken: this.openToken, sourceGroup: this.sourceGroup, invocation: this.invocation }, token);
    }
    const picker = this.picker!;
    disposables.add(toDisposable(() => { if (this.picker === picker) picker.busy = false; }));
    let initial: ISymbolQuickPickItem[] = [];
    void this.getScopedSymbolPicks(filter, options, token, (picks, busy) => {
      initial = picks;
      if (token.isCancellationRequested || this.picker !== picker) return;
      const active = picker.activeItems[0];
      picker.busy = busy;
      picker.items = picks;
      if (active?.symbol) picker.activeItems = picks.filter(pick => pick.symbol === active.symbol);
    }, { openToken: this.openToken, sourceGroup: this.sourceGroup, invocation: this.invocation });
    return initial;
  }

  /** 两个入口共用范围准入、Provider 结果、失败重试与原评分／打开逻辑。 */
  async getScopedSymbolPicks(filter: string, options: SearchInvocationOptions, token: CancellationToken,
    progress: (picks: ISymbolQuickPickItem[], busy: boolean) => void,
    pickOptions?: { skipLocal?: boolean; sourceGroup?: number; openToken?: CancellationToken; invocation?: SearchInvocation }): Promise<void> {
    try {
      if (options.searchOwnerError && !options.searchOwners) throw new Error(options.searchOwnerError);
      const owners = options.searchOwners ?? (options.searchOwner ? [options.searchOwner] : []);
      const selected = new Set(owners.map(gatewayWorkspaceKey));
      const roots = this.workspaceContextService.getWorkspace().folders;
      const windowOwners = new Set(roots.map(folder => gatewayWorkspaceKey(workspaceFileSource(folder.uri))));
      if (!selected.size || !windowOwners.size || selected.size !== windowOwners.size || [...windowOwners].some(owner => !selected.has(owner))) {
        throw new Error(t('quickAccess.symbols.fullScopeRequired'));
      }
      const providers = WorkspaceSymbolProviderRegistry.all();
      if (!providers.length) throw new Error(t('quickAccess.symbols.providerMissing'));
      const results = new Map<IWorkspaceSymbolProvider, readonly WorkspaceSymbolItem[]>();
      const failures = new Map<IWorkspaceSymbolProvider, unknown>();
      const pending = new Set(providers);
      const target = owners.map(gatewayWorkspaceKey).join(t('quickAccess.listSeparator'));
      const prepared = prepareQuery(filter);
      const symbolQuery = prepared.values && prepared.values.length > 1 ? pieceToQuery(prepared.values[0]) : prepared;
      const publish = () => {
        if (token.isCancellationRequested) return;
        const picks = this.toSymbolPicks(prepared, pickOptions, token, coalesceWorkspaceSymbols([...results.values()].flat()));
        for (const [provider, error] of failures) picks.push({
          label: failureSummary(t('quickAccess.symbols.unavailable', errorMessage(error))),
          description: `${target} · Provider ${providers.indexOf(provider) + 1}`,
          buttons: [{ iconClass: ThemeIcon.asClassName(Codicon.refresh), tooltip: t('quickAccess.symbols.retry') },
            { iconClass: ThemeIcon.asClassName(Codicon.copy), tooltip: t('shell.copyDiagnostic') }],
          trigger: async index => {
            if (index === 1) { await this.copyDiagnostic(error, token); return TriggerAction.NO_ACTION; }
            if (!token.isCancellationRequested && failures.has(provider)) await query([provider]);
            return TriggerAction.NO_ACTION;
          },
        });
        if (!picks.length) picks.push({ label: pending.size ? t('quickAccess.symbols.loading') : t('quickAccess.symbols.noResults') });
        progress(picks, pending.size > 0);
      };
      const query = async (selected: readonly IWorkspaceSymbolProvider[]) => {
        if (token.isCancellationRequested) return [];
        for (const provider of selected) { failures.delete(provider); pending.add(provider); }
        publish();
        const onProviderError = (provider: IWorkspaceSymbolProvider, error: unknown) => {
          failures.set(provider, error); pending.delete(provider); publish();
        };
        const onProviderResult = (provider: IWorkspaceSymbolProvider, items: readonly WorkspaceSymbolItem[]) => {
          results.set(provider, items); pending.delete(provider); publish();
        };
        await getWorkspaceSymbols(symbolQuery.original, token, selected, onProviderError, onProviderResult);
        return [];
      };
      publish();
      await this.delayer.trigger(() => query(providers));
    } catch (error) {
      if (!token.isCancellationRequested) progress([{ label: failureSummary(t('quickAccess.symbols.unavailable', errorMessage(error))),
        buttons: [{ iconClass: ThemeIcon.asClassName(Codicon.copy), tooltip: t('shell.copyDiagnostic') }],
        trigger: async () => { await this.copyDiagnostic(error, token); return TriggerAction.NO_ACTION; } }], false);
    }
  }
}

export function selectSymbolSearchDescriptor(descriptor: IQuickAccessProviderDescriptor): IQuickAccessProviderDescriptor {
  return { ...descriptor, ctor: WorkspaceSymbolsQuickAccess };
}
