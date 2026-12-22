import { t } from '../../../../shared/core/i18n/index.js';
import actionTitles from '../../../../shared/core/i18n/actionTitles.en.json';
import { CancellationToken, CancellationTokenSource } from '../../../upstream/src/vs/base/common/cancellation.js';
import { Codicon } from '../../../upstream/src/vs/base/common/codicons.js';
import { matchesFuzzy } from '../../../upstream/src/vs/base/common/filters.js';
import { DisposableStore, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { ThemeIcon } from '../../../upstream/src/vs/base/common/themables.js';
import { Action2, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { PickerQuickAccessProvider, TriggerAction, type IPickerQuickAccessItem, type Picks } from '../../../upstream/src/vs/platform/quickinput/browser/pickerQuickAccess.js';
import { DefaultQuickAccessFilterValue, Extensions, type IQuickAccessRegistry } from '../../../upstream/src/vs/platform/quickinput/common/quickAccess.js';
import { IQuickInputService, type IQuickPick } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { Registry } from '../../../upstream/src/vs/platform/registry/common/platform.js';
import { discoverGatewayWorkspaces } from '../../../../web/src/api/gateway/catalogSearch.js';
import { errorDiagnostic, errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { failureSummary } from '../../../../shared/core/failurePresentation.js';
import { copyTextToClipboard } from '../../../../web/src/utils/clipboard.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget, type WorkspaceOwner } from '../../../../web/src/api/workspaceIdentity.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { chooseSearchOwners } from './quickAccessScope.js';
import { bindSearchInvocation, handoffSearchInput, SearchInvocation, type SearchInvocationOptions } from '../target.js';
import { workspaceActionCommands, type WorkspaceAction } from '../workspaceActions.js';
import { beginSearchPage, completeSearchPage, failSearchPage, mergeSearchPage, searchPageFailure, type SearchPageState } from './quickAccessPage.js';

interface WorkspacePick extends IPickerQuickAccessItem { id: string }
interface WorkspaceOptions extends SearchInvocationOptions { workspaceRestore?: { value: string; id?: string } }
interface WorkspaceRun {
  picker: IQuickPick<WorkspacePick, { useSeparators: true }>;
  gatewayId: string | null;
  owners: readonly WorkspaceOwner[];
  options: WorkspaceOptions;
  invocation: SearchInvocation;
}

/** 工作区模式只发现控制面元数据；选择候选后才明确选择范围或业务动作。 */
export class WorkspaceControlQuickAccess extends PickerQuickAccessProvider<WorkspacePick> {
  static readonly PREFIX = 'workspace ';
  private run?: WorkspaceRun;
  constructor(
    @IQuickInputService private readonly quickInput: IQuickInputService,
    @ICommandService private readonly commands: ICommandService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @INotificationService private readonly notifications: INotificationService,
  ) { super(WorkspaceControlQuickAccess.PREFIX, { noResultsPick: { id: 'empty-workspaces', label: t('quickAccess.workspace.noResults') } }); }

  get defaultFilterValue() {
    return this.configuration.getValue<boolean>('workbench.quickOpen.preserveInput') ? DefaultQuickAccessFilterValue.LAST : undefined;
  }

  override provide(picker: WorkspaceRun['picker'], token: CancellationToken, options: WorkspaceOptions = {}) {
    const lifetime = new DisposableStore(), access = new CancellationTokenSource(token);
    options.searchInvocation ??= new SearchInvocation();
    const run: WorkspaceRun = { picker, options, invocation: options.searchInvocation, gatewayId: options.searchInvocation.gatewayId,
      owners: options.searchOwners ?? (options.searchOwner ? [options.searchOwner] : []) };
    this.run = run;
    const invalidate = () => {
      access.cancel();
      picker.activeItems = picker.selectedItems = [];
      picker.items = [{ id: 'workspace-identity-invalidated', label: t('workbench.workspaceAction.identityChanged') }];
      picker.busy = false;
    };
    bindSearchInvocation(options, lifetime, invalidate);
    const scope = { iconClass: ThemeIcon.asClassName(Codicon.filter), tooltip: t('quickAccess.workspace.chooseScope') };
    picker.buttons = [...picker.buttons, scope];
    picker.placeholder = t('quickAccess.workspace.placeholder');
    lifetime.add(picker.onDidTriggerButton(button => { if (button === scope) this.report(this.chooseScope(run)); }));
    lifetime.add(toDisposable(() => { picker.buttons = picker.buttons.filter(button => button !== scope); access.dispose(true); picker.busy = false; }));
    lifetime.add(super.provide(picker, access.token, options));
    lifetime.add(toDisposable(() => { if (this.run === run) this.run = undefined; }));
    return lifetime;
  }

  protected override _getPicks(filter: string, disposables: DisposableStore, token: CancellationToken): Promise<Picks<WorkspacePick>> {
    const run = this.run!, controller = new AbortController();
    const state: SearchPageState<WorkspacePick> = { picks: [], pending: false };
    disposables.add(token.onCancellationRequested(() => controller.abort()));
    disposables.add(toDisposable(() => controller.abort()));
    const alive = () => !token.isCancellationRequested && !run.invocation.token.isCancellationRequested;
    const publish = async (cursor?: string): Promise<TriggerAction> => {
      if (state.pending || !alive()) return TriggerAction.NO_ACTION;
      const active = run.picker.activeItems[0];
      run.picker.busy = true;
      const items = await load(cursor);
      if (alive()) {
        run.picker.items = items;
        run.picker.activeItems = active ? items.filter(item => item.id === active.id && !!item.accept) : [];
        run.picker.busy = false;
      }
      return TriggerAction.NO_ACTION;
    };
    const load = async (cursor?: string): Promise<WorkspacePick[]> => {
      beginSearchPage(state, cursor);
      try {
        this.assertAccess(run);
        const page = await discoverGatewayWorkspaces(0, filter, { cursor, signal: controller.signal });
        if (!alive()) return [];
        this.assertAccess(run);
        if (page.gateway_id !== run.gatewayId) throw new Error(t('quickAccess.workspace.gatewayMismatch'));
        const picks = page.items.map((item): WorkspacePick => {
          if (!item.owner) throw new Error(t('quickAccess.workspace.ownerMissing'));
          const owner = gatewayWorkspaceOwner(item.owner), id = gatewayWorkspaceKey(owner);
          const target = workspaceContext.getSnapshot().workspaces.find(workspace => gatewayWorkspaceKey(workspace) === id);
          const description = `${owner.gatewayId} · ${target?.status ?? t('quickAccess.workspace.registrationStatusPending')}`;
          return { id, label: item.name, description, detail: `${item.breadcrumb_names.join('/')} · ${owner.workspaceId}`,
            highlights: { label: matchesFuzzy(filter, item.name) ?? undefined, description: matchesFuzzy(filter, description) ?? undefined },
            accept: () => this.report(this.chooseAction(run, owner, item.name)) };
        });
        if (!page.complete && !page.cursor) throw new Error(t('quickAccess.workspace.cursorMissing'));
        mergeSearchPage(state, picks);
        completeSearchPage(state, page.complete ? undefined : page.cursor!);
        const items = [...state.picks];
        if (!page.complete) {
          items.push({ id: 'workspace-discovery-more', label: t('quickAccess.workspace.more'),
            buttons: [{ iconClass: ThemeIcon.asClassName(Codicon.more), tooltip: t('quickAccess.workspace.continue') }], trigger: () => publish(page.cursor) });
        }
        return items;
      } catch (error) {
        if (!alive()) return [];
        failSearchPage(state, searchPageFailure(error));
        const action = state.action;
        return [...state.picks, { id: 'workspace-discovery-failed', label: failureSummary(t('quickAccess.workspace.failed', errorMessage(error))),
          buttons: [...(action ? [{ iconClass: ThemeIcon.asClassName(Codicon.refresh), tooltip: t(action.kind === 'requery' ? 'quickAccess.workspace.requery' : 'quickAccess.workspace.retry') }] : []),
            { iconClass: ThemeIcon.asClassName(Codicon.copy), tooltip: t('shell.copyDiagnostic') }],
          trigger: (index = 0) => { if (action && index === 0) return publish(action.cursor); this.report(copyTextToClipboard(errorDiagnostic(error))); return TriggerAction.NO_ACTION; } }];
      } finally { state.pending = false; }
    };
    return load().then(items => ({ items, active: run.options.workspaceRestore?.value === run.picker.value
      ? items.find(item => item.id === run.options.workspaceRestore?.id) : undefined }));
  }

  private assertAccess(run: WorkspaceRun): void {
    run.invocation.assert();
    if (!run.gatewayId) throw new Error(t('quickAccess.workspace.accessUnavailable'));
  }

  private restore(run: WorkspaceRun, value: string, activeId?: string): void {
    this.assertAccess(run);
    const providerOptions: WorkspaceOptions = { ...run.options, workspaceRestore: { value, id: activeId } };
    this.quickInput.quickAccess.show(value, { preserveValue: true, providerOptions });
  }

  private search(run: WorkspaceRun, owners: readonly WorkspaceOwner[]): void {
    this.assertAccess(run);
    const providerOptions: WorkspaceOptions = { ...run.options, searchOwners: owners, searchOwnerError: undefined };
    this.quickInput.quickAccess.show('', { providerOptions });
  }

  private async chooseScope(run: WorkspaceRun): Promise<void> {
    this.assertAccess(run);
    const value = run.picker.value, activeId = run.picker.activeItems[0]?.id;
    await handoffSearchInput(run.invocation, this.quickInput, token => chooseSearchOwners(this.quickInput, run.owners, token), selected => {
      if (selected) this.search(run, selected); else this.restore(run, value, activeId);
    });
  }

  private async chooseAction(run: WorkspaceRun, owner: WorkspaceOwner, name: string): Promise<void> {
    this.assertAccess(run);
    const value = run.picker.value, target = requireGatewayWorkspaceRequestTarget(workspaceContext.getSnapshot().workspaces, owner);
    const choices: { label: string; description?: string; action: WorkspaceAction | 'search' | 'connections' }[] = [
      { label: t('workbench.workspaceAction.details'), action: 'details' },
      { label: t('quickAccess.workspace.searchHere'), description: t('quickAccess.workspace.searchHereHint'), action: 'search' },
    ];
    if (target.status === 'ready') choices.push({ label: t('quickAccess.workspace.switchHere'), action: 'activate' });
    if (target.runtime_action === 'reconnect_remote_gateway') {
      if (target.remote_gateways.length === 1) choices.push({ label: t('workbench.workspaceAction.reconnect'), action: 'reconnect' });
      else choices.push({ label: t('navigation.workspace.connections'), action: 'connections' });
    } else if (target.managed) choices.push({ label: t('navigation.workspace.manageBackend'), action: 'manageBackend' });
    await handoffSearchInput(run.invocation, this.quickInput,
      token => this.quickInput.pick(choices, { title: t('quickAccess.workspace.actionsTitle', name), placeHolder: `${owner.gatewayId} · ${owner.workspaceId}` }, token), async selected => {
      if (!selected) { this.restore(run, value, gatewayWorkspaceKey(owner)); return; }
      if (selected.action === 'search') this.search(run, [owner]);
      else if (selected.action === 'connections') await this.commands.executeCommand('backyard.gateway.connections');
      else await this.commands.executeCommand(workspaceActionCommands[selected.action], owner);
    });
  }

  private report(operation: Promise<unknown>): Promise<unknown> { return operation.catch(error => this.notifications.error(error)); }
}

Registry.as<IQuickAccessRegistry>(Extensions.Quickaccess).registerQuickAccessProvider({
  ctor: WorkspaceControlQuickAccess, prefix: WorkspaceControlQuickAccess.PREFIX,
  placeholder: t('quickAccess.workspace.registeredPlaceholder'),
  helpEntries: [{ description: t('quickAccess.workspace.actionTitle'), commandId: 'backyard.quickAccess.workspaces', commandCenterOrder: 44 }],
});
registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.quickAccess.workspaces', title: { value: t('quickAccess.workspace.actionTitle'), original: actionTitles['quickAccess.workspace.actionTitle'] }, f1: true }); }
  run(accessor: ServicesAccessor): void { accessor.get(IQuickInputService).quickAccess.show(WorkspaceControlQuickAccess.PREFIX); }
});
