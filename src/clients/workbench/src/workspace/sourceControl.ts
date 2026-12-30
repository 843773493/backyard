import { getActiveElement, isHTMLElement } from '../../upstream/src/vs/base/browser/dom.js';
import { AnchorAlignment } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { IActionViewItemService } from '../../upstream/src/vs/platform/actions/browser/actionViewItemService.js';
import { MenuEntryActionViewItem } from '../../upstream/src/vs/platform/actions/browser/menuEntryActionViewItem.js';
import { workspaceRequestKey, type WorkspaceRouteOwner } from "../../../web/src/api/workspaceIdentity.js";
import { getLocale, t } from '../../../shared/core/i18n/index.js';
import { RunOnceScheduler } from '../../upstream/src/vs/base/common/async.js';
import { Disposable, MutableDisposable, toDisposable, type IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Emitter, Event } from '../../upstream/src/vs/base/common/event.js';
import { autorun, autorunWithStore, constObservable, derived, observableFromEvent, observableValue, observableValueOpts } from '../../upstream/src/vs/base/common/observable.js';
import { ResourceTree } from '../../upstream/src/vs/base/common/resourceTree.js';
import { basename } from '../../upstream/src/vs/base/common/resources.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { Schemas } from '../../upstream/src/vs/base/common/network.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ConfigurationTarget, IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { Action2, MenuId, MenuItemAction, MenuRegistry, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr, IContextKeyService, RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { ILanguageService } from '../../upstream/src/vs/editor/common/languages/language.js';
import { IModelService } from '../../upstream/src/vs/editor/common/services/model.js';
import { ILanguageFeaturesService } from '../../upstream/src/vs/editor/common/services/languageFeatures.js';
import { IMarkerService } from '../../upstream/src/vs/platform/markers/common/markers.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import { INotificationService, Severity } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IProgressService } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { IInstantiationService, type ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { getWorkbenchContribution, registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import { Extensions, type IViewsRegistry } from '../../upstream/src/vs/workbench/common/views.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IDecorationsService, type IDecorationData } from '../../upstream/src/vs/workbench/services/decorations/common/decorations.js';
import { HISTORY_VIEW_PANE_ID, REPOSITORIES_VIEW_PANE_ID, ISCMService, ISCMViewService, VIEW_PANE_ID, type ISCMActionButtonDescriptor, type ISCMProvider, type ISCMResource, type ISCMResourceGroup } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { TimelinePaneId } from '../../upstream/src/vs/workbench/contrib/timeline/common/timeline.js';
import { IQuickDiffService } from '../../upstream/src/vs/workbench/contrib/scm/common/quickDiff.js';
import { openParentsCommand, openRepositoriesInParentFolders, refresh, refreshCommand } from '../../upstream/extensions/git/src/commands.js';
import { showParentRepositoryNotification, showUnsafeRepositoryNotification } from '../../upstream/extensions/git/src/model.js';
import { gitPostCommitCommands, gitPrimaryCommit, type GitBranchProtectionPrompt } from '../../upstream/extensions/git/src/postCommitCommands.js';
import { gitCountBadge } from '../../upstream/extensions/git/src/sourceControl.js';
import { gitStatusIcon, gitStatusText, gitSyncTooltip } from '../../upstream/extensions/git/src/repository.js';
import { gitActionNetworkButtons, gitHasChangesToCommit } from '../../upstream/extensions/git/src/actionButton.js';
import { gitStatusCommands, type GitHead, type GitOperation } from '../../upstream/extensions/git/src/statusbar.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import type { WorkspaceGitBranchesDTO, WorkspaceGitChangeDTO, WorkspaceGitLocalActionRequest, WorkspaceGitRepositoryDTO } from '@backyard/protocol/json/workspace/v2/public';
import { GitComparisonDocuments, gitComparisonUri, gitDiffResources, type GitComparison, type GitGroup } from '../resources/gitComparisonDocuments.js';
import { IWorkspaceBrowser } from './browseWorkspace.js';
import { workspaceFileConnection, workspaceFileSource, workspaceFileUri } from './workspaceFiles.js';
import { gitDecoration, gitRepositoryForFile, gitResourceStatus } from './gitDecorations.js';
import { closeGitDiffEditors } from './gitDiffActions.js';
import { gitProtectedBranch, gitProviderForUri, gitResourcesForUri, readCommitTemplate, registerLocalGitCommands, runLocalGitAction } from './gitLocalActions.js';
import { registerCloneGitCommands, registerNetworkGitCommands } from './gitNetworkActions.js';
import { WorkspaceGitHistory } from './gitHistory.js';
import { WorkspaceGitArtifacts } from './gitArtifacts.js';
import { WorkspaceGitTimeline } from './gitTimeline.js';
import { configureGitRealtime } from './gitRealtime.js';
import { WorkspaceGitBlame } from './gitBlame.js';
import { observeGitInputDiagnostics } from './gitInputDiagnostics.js';
import { gitWindowParameter, gitWindowTarget } from './gitWindow.js';
import { workspaceContext } from './workspaceContext.js';
import './gitDiffActions.js';
import { gateway } from './agentApi.js';
import gitChinese from '../../resources/localization/extensions/vscode.git.i18n.json';

const chinese: Readonly<Record<string, string>> = gitChinese.contents.bundle;
const gitText = (message: string) => getLocale() === 'zh-cn' ? chinese[message] ?? message : message;
const gitTranslate = (message: string, ...args: (string | number)[]) =>
  gitText(message).replace(/\{(\d+)\}/g, (_, index: string) => String(args[Number(index)] ?? ''));
const nativeCommand = ({ command: id, ...rest }: { command: string; title: string; tooltip?: string; arguments?: unknown[]; shortTitle?: string }) =>
  ({ id, ...rest });

type GitPresentationSettings = {
  buttons: { commit: boolean; publish: boolean; sync: boolean };
  syncStatus: boolean;
  smartCommit: boolean;
  suggestSmartCommit: boolean;
  smartCommitChanges: 'all' | 'tracked';
  branchProtection: unknown;
  branchProtectionPrompt: GitBranchProtectionPrompt;
};

const groupDefinition = {
  conflict: ['merge', 'Merge Changes'], staged: ['index', 'Staged Changes'],
  unstaged: ['workingTree', 'Changes'], untracked: ['untracked', 'Untracked Changes'],
} as const;
const sourceControlState = new RawContextKey<string>('backyard.scmState', 'loading');
const selectBrowseWorkspace = 'backyard.workspaceFiles.selectWorkspace';
const openRepositoryCount = new RawContextKey<number>('gitOpenRepositoryCount', 0);
const parentRepositoryCount = new RawContextKey<number>('git.parentRepositoryCount', 0);
const closedRepositoryCount = new RawContextKey<number>('git.closedRepositoryCount', 0);
const unsafeRepositoryCount = new RawContextKey<number>('git.unsafeRepositoryCount', 0);
const gitState = new RawContextKey<string>('git.state', 'uninitialized');
const gitMergeInProgress = new RawContextKey<boolean>('gitMergeInProgress', false);
const gitRebaseInProgress = new RawContextKey<boolean>('gitRebaseInProgress', false);
const gitCherryPickInProgress = new RawContextKey<boolean>('gitCherryPickInProgress', false);
const activeResourceStaged = new RawContextKey<boolean>('git.activeResourceHasStagedChanges', false);
const activeResourceUnstaged = new RawContextKey<boolean>('git.activeResourceHasUnstagedChanges', false);
const activeResourceConflicted = new RawContextKey<boolean>('git.activeResourceHasMergeConflicts', false);
const mergeChanges = new RawContextKey<string[]>('git.mergeChanges', []);
const viewsRegistry = Registry.as<IViewsRegistry>(Extensions.ViewsRegistry);
for (const [value, key] of [
  ['loading', 'workbench.files.loading'], ['unavailable', 'workbench.git.unavailable'],
  ['parent-denied', 'workbench.git.parentDenied'],
] as const) {
  viewsRegistry.registerViewWelcomeContent(VIEW_PANE_ID, {
    content: `${t(key)}\n[${t('workbench.files.selectWorkspace')}](command:${selectBrowseWorkspace})`, when: ContextKeyExpr.and(sourceControlState.isEqualTo(value), ContextKeyExpr.equals('scm.providerCount', 0), ContextKeyExpr.has('config.git.enabled')),
  });
}

export class GitResourceGroup implements ISCMResourceGroup {
  readonly onDidChange = Event.None;
  hideWhenEmpty = true;
  readonly contextValue = undefined;
  readonly resourceTree: ResourceTree<ISCMResource, ISCMResourceGroup>;
  resources: WorkspaceGitResource[] = [];

  constructor(readonly kind: GitGroup, readonly provider: WorkspaceGitProvider) {
    this.resourceTree = new ResourceTree(this, provider.rootUri);
  }
  get id() { return groupDefinition[this.kind][0]; }
  get label() { return gitText(groupDefinition[this.kind][1]); }
  get multiDiffEditorEnableViewChanges() { return this.kind !== 'conflict'; }
  get onDidChangeResources() { return this.provider.onDidChangeResources; }
}

export type WorkspaceGitResource = ISCMResource & {
  readonly resourceGroup: GitResourceGroup;
  readonly entry: WorkspaceGitChangeDTO;
  readonly file: URI;
  readonly gitComparisonUri?: URI;
  readonly gitRenamed: boolean;
  openChange(preserveFocus: boolean, forceMergeEditor?: boolean): Promise<void>;
};

// 切回工作区时原生编辑器仍可能持有旧对象侧；窗口内不复用它的文档地址。
let nextBaselineVersion = 0;

export class WorkspaceGitProvider extends Disposable implements ISCMProvider {
  get realtimeState() { return this.snapshot.get()?.watch_state; }
  get realtimeError() { return this.snapshot.get()?.watch_error; }
  readonly providerId = 'git';
  readonly label = 'Git';
  readonly iconPath = Codicon.sourceControl;
  readonly contextValue;
  readonly activeRepositoryName = constObservable(undefined);
  private readonly artifacts;
  readonly artifactProvider;
  readonly historyProvider;
  readonly history;
  readonly acceptInputCommand = { id: 'git.commit', title: gitText('Commit'), arguments: [this] };
  private readonly operation = observableValue<GitOperation | undefined>(this, undefined);
  private readonly presentation = observableValue<GitPresentationSettings | undefined>(this, undefined);
  private readonly snapshot = observableValueOpts<WorkspaceGitRepositoryDTO | undefined>({ owner: this, equalsFn: () => false }, undefined);
  private readonly templateRevision = derived(this, reader => this.snapshot.read(reader)?.refs_revision);
  private loadedTemplate?: { revision: number; value: string };
  readonly commitTemplate = observableFromEvent<string, void>(this, listener => autorunWithStore((reader, store) => {
    const revision = this.templateRevision.read(reader);
    if (revision === undefined || revision === this.loadedTemplate?.revision) return;
    const controller = new AbortController();
    store.add(toDisposable(() => controller.abort()));
    void readCommitTemplate(this, controller.signal).then(value => {
      if (controller.signal.aborted) return;
      this.loadedTemplate = { revision, value };
      listener();
    }).catch(error => {
      if (!controller.signal.aborted) this.reportError(error);
    });
  }), () => this.loadedTemplate?.value ?? '');
  private readonly head = derived<GitHead | undefined>(this, reader => {
    const snapshot = this.snapshot.read(reader);
    return snapshot && { name: snapshot.branch ?? undefined, commit: snapshot.commit ?? undefined, upstream: snapshot.upstream ?? undefined,
      ahead: snapshot.ahead ?? 0, behind: snapshot.behind ?? 0 };
  });
  private readonly postCommitSetting = observableValue<string | undefined>(this, undefined);
  private readonly rememberedCommit = observableValue<string | null | undefined>(this, undefined);
  readonly integration = derived<'merge' | 'rebase' | undefined>(this, reader => {
    const snapshot = this.snapshot.read(reader);
    return snapshot?.rebasing ? 'rebase' : snapshot?.merging ? 'merge' : undefined;
  });
  readonly actionButton = derived<ISCMActionButtonDescriptor | undefined>(this, reader => {
    const settings = this.presentation.read(reader);
    const head = this.head.read(reader);
    if (!settings || !head) return undefined;
    const integration = this.integration.read(reader);
    const operation = this.operation.read(reader);
    const running = operation === 'commit';
    const hasChanges = gitHasChangesToCommit(this.groupResources('staged'), this.groupResources('unstaged'),
      ({ entry }) => !entry.untracked || !!entry.unstaged, settings.smartCommit, settings.suggestSmartCommit, settings.smartCommitChanges);
    if (!settings.buttons.commit || !hasChanges) {
      const network = gitActionNetworkButtons(this, head, operation, integration, settings.buttons, gitSyncTooltip(head, gitTranslate), gitTranslate);
      if (network) return { ...network, command: nativeCommand(network.command) };
      if (!settings.buttons.commit) return undefined;
    }
    const enabled = !operation && this.groupResources('conflict').length === 0 && (hasChanges || !!integration);
    if (integration) return { command: { ...this.acceptInputCommand, arguments: [this, null],
      title: gitText('{0} Continue').replace('{0}', '$(check)'),
      tooltip: gitText(integration === 'rebase' ? running ? 'Continuing Rebase...' : 'Continue Rebase'
        : running ? 'Continuing Merge...' : 'Continue Merge'),
    }, enabled };
    const branch = head.name;
    const groups = gitPostCommitCommands(this, branch, running, settings.branchProtectionPrompt,
      gitProtectedBranch(settings.branchProtection, branch), gitTranslate);
    const command = branch ? gitPrimaryCommit(groups, this.rememberedCommit.read(reader), this.postCommitSetting.read(reader))
      : groups[0][0];
    return { command: nativeCommand(command), secondaryCommands: branch ? groups.map(group => group.map(nativeCommand)) : undefined, enabled };
  });
  readonly statusBarCommands = derived(this, reader => {
    const settings = this.presentation.read(reader);
    const head = this.head.read(reader);
    const snapshot = this.snapshot.read(reader);
    if (!settings || !head || !snapshot) return undefined;
    const unstaged = this.groupResources('unstaged').length + this.groupResources('untracked').length;
    return gitStatusCommands(this, head, snapshot.has_remotes ?? false, settings.syncStatus, this.operation.read(reader),
      this.groupResources('staged').length, unstaged, this.integration.read(reader), gitSyncTooltip(head, gitTranslate), gitTranslate)
      .map(nativeCommand);
  });
  readonly count = observableValue<number>(this, 0);
  readonly onDidChangeResourceGroups = Event.None;
  private readonly changes = this._register(new Emitter<void>());
  readonly onDidChangeResources = this.changes.event;
  readonly groups: GitResourceGroup[] = (Object.keys(groupDefinition) as GitGroup[]).map(kind => new GitResourceGroup(kind, this));
  private readonly decorations = this._register(new Emitter<readonly URI[]>());
  private badges = new Map<string, { uri: URI; data: IDecorationData }>();
  private baselineVersion = nextBaselineVersion++;

  constructor(readonly id: string, readonly name: string, readonly rootUri: URI, readonly inputBoxTextModel: ITextModel,
    readonly owner: WorkspaceRouteOwner, private readonly root: string, readonly repositoryId: string, readonly linkedWorktree: boolean,
    decorate: IDecorationsService, inputDiagnostics: IDisposable, private readonly configuration: IConfigurationService,
    private readonly storage: IStorageService, private readonly progress: IProgressService,
    private readonly editors: IEditorService, private readonly reportError: (error: unknown) => void, readonly refresh: () => Promise<void>,
    private readonly open: (spec: GitComparison, name: string, preserveFocus: boolean, file?: URI, rebasing?: boolean,
      forceMergeEditor?: boolean) => Promise<void>,
  ) {
    super();
    this.contextValue = constObservable(linkedWorktree ? 'worktree' : 'repository');
    this.history = this._register(new WorkspaceGitHistory(owner, repositoryId, root, rootUri, configuration));
    this.historyProvider = constObservable(this.history);
    this.artifacts = this._register(new WorkspaceGitArtifacts(this, configuration, gitText));
    this.artifactProvider = constObservable(this.artifacts);
    const configure = () => {
      const overrides = { resource: this.rootUri };
      this.presentation.set({
        buttons: { commit: true, publish: true, sync: true, ...configuration.getValue<Partial<GitPresentationSettings['buttons']>>('git.showActionButton', overrides) },
        syncStatus: configuration.getValue<boolean>('git.enableStatusBarSync', overrides) !== false,
        smartCommit: configuration.getValue<boolean>('git.enableSmartCommit', overrides) === true,
        suggestSmartCommit: configuration.getValue<boolean>('git.suggestSmartCommit', overrides) === true,
        smartCommitChanges: configuration.getValue<'all' | 'tracked'>('git.smartCommitChanges', overrides) ?? 'all',
        branchProtection: configuration.getValue('git.branchProtection', overrides),
        branchProtectionPrompt: configuration.getValue<GitBranchProtectionPrompt>('git.branchProtectionPrompt', overrides),
      }, undefined);
      const setting = configuration.getValue<string>('git.postCommitCommand', overrides);
      this.postCommitSetting.set(setting === 'push' || setting === 'sync' ? 'git.' + setting : undefined, undefined);
      if (!configuration.getValue<boolean>('git.rememberPostCommitCommand', overrides)) this.rememberPostCommit(undefined);
    };
    configure();
    const commitKey = this.postCommitStorageKey;
    const readRememberedCommit = () => {
      const value = storage.get(commitKey, StorageScope.PROFILE);
      this.rememberedCommit.set(value === 'none' ? null : value, undefined);
    };
    readRememberedCommit();
    this._register(storage.onDidChangeValue(StorageScope.PROFILE, commitKey, this._store)(readRememberedCommit));
    this._register(configuration.onDidChangeConfiguration(event => {
      if (['git.showActionButton', 'git.enableStatusBarSync', 'git.enableSmartCommit', 'git.suggestSmartCommit', 'git.smartCommitChanges',
        'git.branchProtection', 'git.branchProtectionPrompt', 'git.postCommitCommand', 'git.rememberPostCommitCommand']
        .some(key => event.affectsConfiguration(key))) configure();
    }));
    this._register(inputDiagnostics);
    this._register(inputBoxTextModel);
    this._register(decorate.registerDecorationsProvider({ label: 'Git', onDidChange: this.decorations.event,
      provideDecorations: uri => this.badges.get(uri.toString())?.data }));
  }

  replace(snapshot: WorkspaceGitRepositoryDTO, repositories: readonly WorkspaceGitRepositoryDTO[],
    untracked: 'mixed' | 'separate' | 'hidden', countBadge: 'all' | 'tracked' | 'off'): void {
    const { changes: entries, rebasing = false } = snapshot;
    const byGroup = new Map(this.groups.map(group => [group.kind, group]));
    const decorateFiles = this.configuration.getValue<boolean>('git.decorations.enabled', { resource: this.rootUri }) !== false;
    byGroup.get('staged')!.hideWhenEmpty = !this.configuration.getValue<boolean>('git.alwaysShowStagedChangesResourceGroup',
      { resource: this.rootUri });
    const badges = new Map<string, { uri: URI; data: IDecorationData }>();
    for (const group of this.groups) {
      group.resources = [];
      group.resourceTree.clear();
    }
    for (const entry of entries) {
      const sourceUri = workspaceFileUri(this.owner, entry.path, resourceFileRootUri(this.root)!);
      const file = entry.workspace_path
        ? workspaceFileUri(this.owner, entry.workspace_path, resourceFileRootUri(entry.workspace_path)!) : sourceUri;
      const { marker, label, color } = gitDecoration(entry);
      const covering = entry.workspace_path && gitRepositoryForFile(repositories, entry.workspace_path);
      if (decorateFiles && (!covering || covering === snapshot)) {
        badges.set(file.toString(), { uri: file, data: { letter: marker, color, tooltip: label, bubble: true } });
      }
      const append = (kind: GitGroup) => {
        const group = byGroup.get(kind)!;
        const comparison = kind === 'unstaged' && !entry.unstaged && entry.untracked ? 'untracked' : kind;
        const mergeable = entry.staged === entry.unstaged && (entry.staged === 'U' || entry.staged === 'A');
        const spec: GitComparison = {
          ...this.owner, repositoryId: this.repositoryId, path: entry.path, repositoryRoot: this.root,
          group: comparison, originalRepositoryPath: entry.original_repository_path ?? undefined,
        };
        const change = comparison === 'staged' ? entry.staged : entry.unstaged;
        const workingFile = comparison === 'untracked' || (comparison === 'unstaged' && change !== 'D') ? file : undefined;
        const diff = comparison === 'conflict' ? undefined : gitDiffResources(spec, workingFile);
        const openChange = (preserveFocus: boolean, forceMergeEditor?: boolean) =>
          this.open(spec, `${basename(sourceUri)} · ${group.label}`, preserveFocus,
            comparison === 'conflict' ? sourceUri : workingFile,
            comparison === 'conflict' && (mergeable || forceMergeEditor) ? rebasing : undefined, forceMergeEditor);
        const status = gitResourceStatus(entry, kind === 'staged');
        const icon = decorateFiles ? undefined : gitStatusIcon(status);
        const iconUri = (theme: 'light' | 'dark') => URI.parse(new URL(`/extensions/git/resources/icons/${theme}/${icon}.svg`, location.href).href);
        const resource: WorkspaceGitResource = {
          resourceGroup: group, sourceUri, entry, file, decorations: {
            // 原生列表用 classList.toggle 刷新复用行，省略 faded 会让每次刷新反转透明度。
            tooltip: gitStatusText(status, gitText), strikeThrough: change === 'D', faded: false,
            ...(icon ? { icon: iconUri('light'), iconDark: iconUri('dark') } : {}),
          },
          contextValue: this.linkedWorktree ? 'worktree' : undefined, command: undefined,
          gitComparisonUri: diff?.original,
          gitRenamed: change === 'R',
          multiDiffEditorOriginalUri: change === 'A' || comparison === 'untracked' ? undefined : diff?.original,
          multiDiffEditorModifiedUri: change === 'D' ? undefined : diff?.modified,
          openChange,
          open: async preserveFocus => {
            if (this.configuration.getValue<boolean>('git.openDiffOnClick', { resource: this.rootUri })) {
              await openChange(preserveFocus);
            } else {
              await this.editors.openEditor({ resource: file, options: { preserveFocus } });
            }
          },
        };
        group.resources.push(resource);
        group.resourceTree.add(sourceUri, resource);
      };
      if (entry.conflicted) append('conflict');
      else {
        if (entry.staged) append('staged');
        if (entry.unstaged) append('unstaged');
        if (entry.untracked && untracked !== 'hidden' && !entry.unstaged) append(untracked === 'separate' ? 'untracked' : 'unstaged');
      }
    }
    const changed = new Map([...this.badges, ...badges]);
    this.badges = badges;
    this.count.set(gitCountBadge(countBadge, untracked, byGroup.get('conflict')!.resources,
      byGroup.get('staged')!.resources, byGroup.get('unstaged')!.resources, byGroup.get('untracked')!.resources,
      ({ entry }) => entry.untracked && !entry.unstaged), undefined);
    const artifactsChanged = this.snapshot.get()?.refs_revision !== snapshot.refs_revision;
    this.baselineVersion = nextBaselineVersion++;
    this.snapshot.set(snapshot, undefined);
    if (artifactsChanged) this.artifacts.invalidate();
    this.decorations.fire([...changed.values()].map(item => item.uri));
    this.changes.fire();
  }

  private groupResources(kind: GitGroup): readonly WorkspaceGitResource[] {
    return this.groups.find(group => group.kind === kind)!.resources;
  }

  private get postCommitStorageKey(): string { return 'git.postCommitCommand:' + this.id; }
  get committedRevision(): string | undefined { return this.head.get()?.commit; }
  get referenceSort(): 'alphabetically' | 'committerdate' {
    return this.configuration.getValue('git.branchSortOrder') === 'committerdate' ? 'committerdate' : 'alphabetically';
  }

  rememberPostCommit(command: string | null | undefined): void {
    this.storage.store(this.postCommitStorageKey, command === null ? 'none' : command, StorageScope.PROFILE, StorageTarget.USER);
  }

  postCommitCommand(): string | null | undefined {
    return this.rememberedCommit.get() !== undefined ? this.rememberedCommit.get() : this.postCommitSetting.get();
  }

  async branches(): Promise<WorkspaceGitBranchesDTO> {
    const result = await gateway.request<WorkspaceGitBranchesDTO>(
      `/api/v1/workspace/git/branches?repository_id=${this.repositoryId}`, {}, workspaceRequestKey(this.owner));
    if (result.workspace_id !== this.owner.workspaceId || result.repository_id !== this.repositoryId) {
      throw new Error(t('workbench.git.ownerMismatch'));
    }
    return result;
  }

  async act(action: WorkspaceGitLocalActionRequest): Promise<void> {
    if (action.action === 'checkout' && !action.detached && action.ref?.id.startsWith('refs/heads/')
      && this.configuration.getValue<boolean>('git.pullBeforeCheckout', { resource: this.rootUri })) {
      action = { ...action, pull_before_checkout: true };
    }
    const kind = action.action === 'checkout' || action.action === 'create_branch' ? 'checkout'
      : ['commit', 'merge_continue', 'rebase_continue'].includes(action.action) ? 'commit' : 'other';
    let staged: readonly string[] = [], working: readonly string[] = [];
    if (this.configuration.getValue<boolean>('git.closeDiffOnOperation', { resource: this.rootUri })) {
      const stagedPaths = () => this.groupResources('staged').map(row => row.entry.repository_path);
      switch (action.action) {
        case 'stage': case 'discard':
          working = [...action.repository_paths, ...(action.discard_untracked?.paths ?? [])];
          break;
        case 'unstage':
          staged = action.repository_paths.length ? action.repository_paths : stagedPaths();
          break;
        case 'commit':
          staged = stagedPaths();
          if (action.commit_mode === 'all' || action.commit_mode === 'tracked') {
            working = [...this.groupResources('unstaged'), ...this.groupResources('untracked')]
              .filter(row => action.commit_mode === 'all' || !row.entry.untracked).map(row => row.entry.repository_path);
          }
          break;
      }
    }
    const result = await this.withOperation(() => runLocalGitAction(this.owner, { ...action, repository_id: this.repositoryId }), kind);
    if (result.detail) this.reportError(new Error(result.detail));
    if (staged.length || working.length) await closeGitDiffEditors(this.editors, this, { staged: new Set(staged), working: new Set(working) });
  }

  async withOperation<T>(operation: () => Promise<T>, kind: GitOperation = 'other'): Promise<T> {
    if (this.operation.get()) throw new Error(t('workbench.git.operationInProgress'));
    this.operation.set(kind, undefined);
    try {
      return await (this.configuration.getValue<boolean>('git.showProgress', { resource: this.rootUri })
        ? this.progress.withProgress({ location: VIEW_PANE_ID, delay: 300 }, operation) : operation());
    }
    finally { this.operation.set(undefined, undefined); }
  }

  observeOperation(listener: (operation: GitOperation | undefined) => void): void {
    this._register(autorun(reader => listener(this.operation.read(reader))));
  }

  get hasBlockingOperation(): boolean {
    const kind = this.operation.get();
    return kind === 'checkout' || kind === 'commit' || kind === 'sync';
  }
  baseline(resource: URI, side: 'index' | 'head', forQuickDiff = true): URI | null {
    if (resource.scheme !== 'backyard-file') return null;
    const { path } = workspaceFileSource(resource);
    if (!path.startsWith(this.root + '/') || path.slice(this.root.length + 1).split('/')
      .some(segment => decodeURIComponent(segment).toLowerCase() === '.git')) return null;
    const entry = this.snapshot.get()?.changes.find(change => change.path === path);
    if (forQuickDiff && (entry?.conflicted || entry?.untracked && !entry.staged || side === 'head' && !entry?.staged)) return null;
    const originalRepositoryPath = entry?.staged === 'R' || entry?.staged === 'C' ? entry.original_repository_path ?? undefined : undefined;
    return gitComparisonUri({ ...this.owner, gatewayConnectionId: workspaceFileConnection(this.owner, resource),
      repositoryId: this.repositoryId, repositoryRoot: this.root,
      path, group: 'baseline', originalRepositoryPath, baseline: { version: this.baselineVersion,
        indexOnly: side === 'index' && !entry?.staged } }, side === 'index' ? 'modified' : 'original');
  }

  async getOriginalResource(uri: URI): Promise<URI | null> { return this.baseline(uri, 'index'); }

  addQuickDiffProviders(service: IQuickDiffService, owns: (uri: URI) => boolean): void {
    this._register(service.addQuickDiffProvider({
      id: 'git.quickDiffProvider', kind: 'primary', label: gitText('Git Local Changes (Working Tree)'), rootUri: undefined,
      getOriginalResource: async uri => owns(uri) ? this.getOriginalResource(uri) : null,
    }));
    this._register(service.addQuickDiffProvider({
      id: 'git.secondaryQuickDiffProvider', kind: 'secondary', label: gitText('Git Local Changes (Index)'), rootUri: undefined,
      getOriginalResource: async uri => owns(uri) ? this.baseline(uri, 'head') : null,
    }));
  }
}

class SelectWorkspaceViewItem extends MenuEntryActionViewItem {
  override onClick(event: MouseEvent): Promise<void> {
    if (this.action.enabled) this.focus();
    return super.onClick(event);
  }

  protected override updateLabel(): void {
    super.updateLabel();
    this.label?.setAttribute('aria-haspopup', 'listbox');
    this.label?.setAttribute('aria-expanded', 'false');
  }
}

class SelectWorkspace extends Action2 {
  constructor() {
    super({ id: selectBrowseWorkspace, title: { value: t('workbench.files.selectWorkspace'), original: 'Choose Workspace' },
      icon: Codicon.folderOpened, f1: false,
      menu: { id: MenuId.SCMTitle, group: 'navigation', order: 0, when: ContextKeyExpr.equals('view', VIEW_PANE_ID) },
    });
  }

  run(accessor: ServicesAccessor): Promise<void> {
    const browser = accessor.get(IWorkspaceBrowser);
    const focused = getActiveElement();
    const trigger = isHTMLElement(focused) && focused.matches('button, a, [role="button"]') ? focused : undefined;
    return browser.showWorkspaceMenu(trigger, AnchorAlignment.RIGHT);
  }
}

// 恢复阶段工具栏和命令面板即可选择目标，Git 观察仍在恢复完成后启动。
registerAction2(SelectWorkspace);

class WorkspaceSourceControl extends Disposable {
  static readonly ID = 'backyard.workspaceSourceControl';
  private readonly observation = this._register(new MutableDisposable());
  private readonly repositories = new Map<string, { provider: WorkspaceGitProvider;
    repository: ReturnType<ISCMService['registerSCMProvider']>; snapshot?: WorkspaceGitRepositoryDTO }>();
  // 原生 SCM 注册仓库会同步改变图表可见性；等本轮注册完成后再消费新状态。
  private readonly reconcile = this._register(new RunOnceScheduler(() => this.update(), 0));
  private visible = false;
  private historyVisible = false;
  private repositoriesVisible = false;
  private timelineVisible = false;
  private readonly welcome;
  private readonly repositoryCount;
  private readonly parentCount;
  private readonly unsafeCount;
  private readonly operationInProgress;
  private readonly closedCount;
  private readonly gitState;
  private readonly mergeInProgress;
  private readonly rebaseInProgress;
  private readonly cherryPickInProgress;
  private readonly editorStaged;
  private readonly editorUnstaged;
  private readonly editorConflicted;
  private readonly mergeFiles;
  private readonly parentNotification = this._register(new MutableDisposable());
  private readonly unsafeNotification = this._register(new MutableDisposable());
  private parentPromptKey?: string;
  private unsafePromptKey?: string;
  private error?: string;
  private requestedRepository?: { key: string; id: string };

  constructor(@IWorkspaceBrowser private readonly browser: IWorkspaceBrowser,
    @IStorageService private readonly storage: IStorageService,
    @IViewsService views: IViewsService,
    @ISCMService private readonly scm: ISCMService,
    @ISCMViewService private readonly scmViews: ISCMViewService,
    @IDecorationsService private readonly decorations: IDecorationsService,
    @IModelService private readonly models: IModelService,
    @ILanguageService private readonly languages: ILanguageService,
    @ILanguageFeaturesService private readonly languageFeatures: ILanguageFeaturesService,
    @IMarkerService private readonly markers: IMarkerService,
    @IEditorService private readonly editors: IEditorService,
    @IContextKeyService contexts: IContextKeyService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @INotificationService private readonly notifications: INotificationService,
    @ICommandService private readonly commands: ICommandService,
    @IInstantiationService instantiation: IInstantiationService,
    @IQuickDiffService private readonly quickDiff: IQuickDiffService,
    @IProgressService private readonly progress: IProgressService,
    @IActionViewItemService actionViews: IActionViewItemService,
  ) {
    super();
    this._register(actionViews.register(MenuId.SCMTitle, selectBrowseWorkspace, (action, options, instantiation) =>
      action instanceof MenuItemAction ? instantiation.createInstance(SelectWorkspaceViewItem, action, options) : undefined));
    this.welcome = sourceControlState.bindTo(contexts);
    this.repositoryCount = openRepositoryCount.bindTo(contexts);
    this.parentCount = parentRepositoryCount.bindTo(contexts);
    this.closedCount = closedRepositoryCount.bindTo(contexts);
    this.unsafeCount = unsafeRepositoryCount.bindTo(contexts);
    this.operationInProgress = new RawContextKey<boolean>('operationInProgress', false).bindTo(contexts);
    this.gitState = gitState.bindTo(contexts);
    this.mergeInProgress = gitMergeInProgress.bindTo(contexts);
    this.rebaseInProgress = gitRebaseInProgress.bindTo(contexts);
    this.cherryPickInProgress = gitCherryPickInProgress.bindTo(contexts);
    this.editorStaged = activeResourceStaged.bindTo(contexts);
    this.editorUnstaged = activeResourceUnstaged.bindTo(contexts);
    this.editorConflicted = activeResourceConflicted.bindTo(contexts);
    this.mergeFiles = mergeChanges.bindTo(contexts);
    this._register(editors.onDidActiveEditorChange(() => {
      this.updateEditorActions();
      this.observe(this.visible);
    }));
    this._register(browser.onDidChange(() => this.reconcile.schedule()));
    this._register(instantiation.createInstance(WorkspaceGitTimeline, gitText, WorkspaceGitProvider));
    this._register(instantiation.createInstance(WorkspaceGitBlame, gitText, WorkspaceGitProvider));
    this._register(views.onDidChangeViewVisibility(event => {
      if (event.id === HISTORY_VIEW_PANE_ID) this.historyVisible = event.visible;
      if (event.id === REPOSITORIES_VIEW_PANE_ID) this.repositoriesVisible = event.visible;
      if (event.id === TimelinePaneId) this.timelineVisible = event.visible;
      if ([VIEW_PANE_ID, HISTORY_VIEW_PANE_ID, REPOSITORIES_VIEW_PANE_ID, TimelinePaneId].includes(event.id)) {
        this.observe(views.isViewVisible(VIEW_PANE_ID));
      }
    }));
    this._register(configuration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration('git.enabled') || event.affectsConfiguration('git.blame')
        || event.affectsConfiguration('scm.diffDecorations')) this.observe(this.visible);
      else if (event.affectsConfiguration('git.openRepositoryInParentFolders') || event.affectsConfiguration('git.untrackedChanges')
        || event.affectsConfiguration('git.countBadge') || event.affectsConfiguration('git.showCommitInput')
        || event.affectsConfiguration('git.alwaysShowStagedChangesResourceGroup') || event.affectsConfiguration('git.decorations.enabled')) {
        for (const entry of this.repositories.values()) entry.snapshot = undefined;
        this.reconcile.schedule();
      }
    }));
    this.historyVisible = views.isViewVisible(HISTORY_VIEW_PANE_ID);
    this.repositoriesVisible = views.isViewVisible(REPOSITORIES_VIEW_PANE_ID);
    this.timelineVisible = views.isViewVisible(TimelinePaneId);
    this.observe(views.isViewVisible(VIEW_PANE_ID));
    const requested = new URLSearchParams(location.search).get(gitWindowParameter);
    if (requested) void this.openRequestedRepository(requested, views).catch(error => this.notifications.error(String(error)));
  }

  private async openRequestedRepository(value: string, views: IViewsService): Promise<void> {
    const source = gitWindowTarget(value);
    const key = gatewayWorkspaceKey(source);
    const { gatewayId, workspaces } = await workspaceContext.ensureReady();
    const workspace = workspaces.find(item => gatewayWorkspaceKey(item) === key && (source.gatewayConnectionId || item.status === 'ready'));
    if (!gatewayId || !workspace) throw new Error(t('workbench.git.ownerMismatch'));
    this.browser.select(gatewayId, workspace, source.gatewayConnectionId);
    await views.openView(VIEW_PANE_ID, true);
    await this.browser.openRepository(key, resourceFileRootUri(source.root)!, source.root);
    this.revealRepository(key, source.repositoryId);
  }

  revealRepository(key: string, id: string): void {
    if (this.browser.state.selectedKey !== key) return;
    this.requestedRepository = { key, id };
    this.reconcile.schedule();
  }

  private observe(visible: boolean): void {
    if (this.visible && !visible) this.browser.closeWorkspaceMenu();
    this.visible = visible;
    const resource = this.editors.activeEditor?.resource;
    const editorObservation = resource?.scheme === 'backyard-file' && (
      this.configuration.getValue<string>('scm.diffDecorations', { resource }) !== 'none' ||
      this.configuration.getValue<boolean>('git.blame.editorDecoration.enabled', { resource }) ||
      this.configuration.getValue<boolean>('git.blame.statusBarItem.enabled', { resource }));
    if ((visible || this.historyVisible || this.repositoriesVisible || this.timelineVisible || editorObservation) && this.configuration.getValue<boolean>('git.enabled')) {
      if (!this.observation.value) this.observation.value = this.browser.observe();
    } else this.observation.clear();
    this.reconcile.schedule();
  }

  private update(): void {
    const { selectedKey, target, status, selectionError, gitError, gatewayConnectionId } = this.browser.state;
    const enabled = this.configuration.getValue<boolean>('git.enabled');
    const repositories = enabled && target && selectedKey ? status?.repositories ?? [] : [];
    const parent = status?.parent;
    const closed = selectedKey ? this.browser.closedRepositories(selectedKey) : [];
    this.closedCount.set(enabled ? closed.length : 0);
    const unsafe = enabled ? status?.unsafe_repositories ?? [] : [];
    this.unsafeCount.set(unsafe.length);
    this.updateUnsafePrompt(repositories.length, unsafe.length, repositories.length && unsafe.length && this.visible
      ? JSON.stringify([selectedKey, ...unsafe.map(repo => repo.repository_id)]) : undefined);
    const parentPending = parent && !closed.some(repo => repo.repository_id === parent.repository_id)
      && !repositories.some(repo => repo.repository_id === parent.repository_id);
    const policy = this.configuration.getValue<string>('git.openRepositoryInParentFolders');
    this.parentCount.set(enabled && parentPending && parent.can_open && policy !== 'never' ? 1 : 0);
    this.gitState.set(status ? 'initialized' : 'uninitialized');
    this.mergeInProgress.set(repositories.some(repo => repo.merging));
    this.rebaseInProgress.set(repositories.some(repo => repo.rebasing));
    this.cherryPickInProgress.set(repositories.some(repo => repo.cherry_picking));
    this.updateParentPrompt(enabled && this.visible && policy === 'prompt' && parentPending && parent.can_open && selectedKey
      ? { key: selectedKey, id: parent.repository_id, root: parent.native_root } : undefined);
    const idFor = (repo: WorkspaceGitRepositoryDTO) => JSON.stringify([selectedKey, repo.repository_id]);
    const live = new Set(repositories.map(idFor));
    for (const [id, entry] of this.repositories) {
      if (!live.has(id)) {
        entry.repository.dispose();
        this.repositories.delete(id);
      }
    }
    this.updateOperationContext();
    this.repositoryCount.set(repositories.length);
    if (!repositories.length || !target || !selectedKey) {
      if (status && this.requestedRepository?.key === selectedKey) {
        this.requestedRepository = undefined;
        this.notifications.error(t('workbench.git.ownerMismatch'));
      }
      const error = selectionError ?? gitError;
      this.welcome.set(error ? 'unavailable' : parentPending ? parent.can_open ? 'parent' : 'parent-denied' : status ? 'not-git' : 'loading');
      if (this.visible && error && error !== this.error && error !== t('workbench.files.gitReconnecting')) this.notifications.error(error);
      this.error = this.visible ? error : undefined;
      this.updateEditorActions();
      return;
    }
    this.error = undefined;
    const owner = { ...gatewayWorkspaceOwner(target), gatewayConnectionId };
    for (const snap of repositories) {
      const id = idFor(snap);
      let entry = this.repositories.get(id);
      if (this.visible && snap.watch_state === 'failed' && snap.watch_error !== entry?.provider.realtimeError) {
        this.notifications.error(snap.watch_error || t('workbench.git.realtimeFailed'));
      }
      if (this.visible && entry && snap.watch_state !== entry.provider.realtimeState) {
        if (snap.watch_state === 'ready') this.notifications.info(t('workbench.git.realtimeReadyFor', snap.watch_native_root ?? snap.name));
        if (snap.watch_state === 'disabled') this.notifications.info(t('workbench.git.realtimeDisabledFor', snap.watch_native_root ?? snap.name));
      }
      if (!entry) {
        const rootUri = workspaceFileUri(owner, snap.root_uri, resourceFileRootUri(snap.root_uri)!);
        const model = this.models.createModel('', this.languages.createById('scminput'),
          URI.from({ scheme: Schemas.vscodeSourceControl, path: '/git/' + snap.repository_id }));
        const diagnostics = observeGitInputDiagnostics(model, rootUri, this.configuration, this.markers, this.languageFeatures, gitTranslate);
        const provider = new WorkspaceGitProvider(id, snap.name, rootUri, model, owner, snap.root_uri,
          snap.repository_id, snap.linked_worktree === true, this.decorations, diagnostics, this.configuration, this.storage, this.progress, this.editors,
          error => this.notifications.error(String(error)),
          () => this.browser.refresh(selectedKey, snap.repository_id), async (spec, name, preserveFocus, file, rebasing, forceMergeEditor) => {
            try {
              const documents = getWorkbenchContribution<GitComparisonDocuments>(GitComparisonDocuments.ID);
              if (spec.group === 'conflict' && file) {
                await this.editors.openEditor(rebasing !== undefined && (forceMergeEditor || this.configuration.getValue<boolean>('git.mergeEditor'))
                  ? documents.mergeInput(spec, file, preserveFocus, !!rebasing, { current: gitText('Current'), incoming: gitText('Incoming') })
                  : { resource: file, options: { preserveFocus } });
              } else {
                await this.editors.openEditor(await documents.openInput(spec, name, preserveFocus, file));
              }
            } catch (error) { this.notifications.error(String(error)); }
          });
        const closest = (uri: URI) => gitProviderForUri(uri, [...this.repositories.values()].map(value => value.provider)) === provider;
        provider.addQuickDiffProviders(this.quickDiff, closest);
        const repository = this.scm.registerSCMProvider(provider);
        this.repositories.set(id, entry = { provider, repository });
        provider.observeOperation(kind => {
          repository.input.enabled = kind !== 'commit';
          this.updateOperationContext();
        });
      }
      if (entry.snapshot !== snap) {
        entry.snapshot = snap;
        entry.repository.input.placeholder = snap.branch
          ? gitText('Message ({0} to commit on "{1}")').replace('{1}', snap.branch)
          : gitText('Message ({0} to commit)');
        const overrides = { resource: entry.provider.rootUri };
        entry.repository.input.visible = this.configuration.getValue<boolean>('git.showCommitInput', overrides) !== false;
        entry.provider.replace(snap, repositories, this.configuration.getValue('git.untrackedChanges', overrides),
          this.configuration.getValue('git.countBadge', overrides));
      }
      entry.provider.history.observe(this.historyVisible ? snap.refs_revision : undefined,
        error => this.notifications.error(String(error)));
    }
    this.updateEditorActions();
    const requested = this.requestedRepository;
    if (requested && selectedKey === requested.key && status) {
      this.requestedRepository = undefined;
      const entry = this.repositories.get(JSON.stringify([selectedKey, requested.id]));
      if (entry) {
        this.scmViews.toggleVisibility(entry.repository, true);
        this.scmViews.focus(entry.repository);
      }
      else this.notifications.error(t('workbench.git.ownerMismatch'));
    }
  }

  private updateEditorActions(): void {
    const resource = EditorResourceAccessor.getCanonicalUri(this.editors.activeEditor, { supportSideBySide: SideBySideEditor.PRIMARY });
    const providers = [...this.repositories.values()].map(({ provider }) => provider);
    const matches = gitResourcesForUri(resource, providers);
    this.editorStaged.set(matches.some(entry => entry.resourceGroup.kind === 'staged'));
    this.editorUnstaged.set(matches.some(entry => entry.resourceGroup.kind === 'unstaged'));
    const conflicts = providers.flatMap(provider => provider.groups.find(group => group.kind === 'conflict')!.resources);
    this.mergeFiles.set(conflicts.map(entry => entry.file.toString()));
    const model = resource && this.models.getModel(resource);
    this.editorConflicted.set(!!model && matches.some(entry => entry.resourceGroup.kind === 'conflict') &&
      model.findMatches('^(<{7,}|={7,}|>{7,})', false, true, true, null, false, 1).length > 0);
  }

  private updateOperationContext(): void {
    this.operationInProgress.set([...this.repositories.values()].some(({ provider }) => provider.hasBlockingOperation));
  }

  override dispose(): void {
    for (const { repository } of this.repositories.values()) repository.dispose();
    this.repositories.clear();
    super.dispose();
  }

  private updateParentPrompt(parent: { key: string; id: string; root: string } | undefined): void {
    const promptKey = parent && JSON.stringify([parent.key, parent.id]);
    if (this.parentPromptKey === promptKey) return;
    this.parentPromptKey = promptKey;
    this.parentNotification.clear();
    if (!parent) return;
    void showParentRepositoryNotification({
      parentRepositories: [parent.root],
      openParentRepository: () => this.browser.openParent(parent.key, parent.id),
    }, (message, _options, ...labels) => new Promise(resolve => {
      const handle = this.notifications.prompt(Severity.Info, message,
        labels.map(label => ({ label, run: () => resolve(label) })),
        { onCancel: () => resolve(undefined) });
      this.parentNotification.value = toDisposable(() => { resolve(undefined); handle.close(); });
    }), gitText, () => {
      if (this.parentPromptKey === promptKey) void this.commands.executeCommand(openParentsCommand);
    }, { update: async (setting, value) => {
      if (this.parentPromptKey === promptKey) await this.configuration.updateValue(`git.${setting}`, value, ConfigurationTarget.USER);
    } }).catch(error => this.notifications.error(String(error)));
  }

  private updateUnsafePrompt(repositoryCount: number, unsafeCount: number, key: string | undefined): void {
    if (this.unsafePromptKey === key) return;
    this.unsafePromptKey = key;
    this.unsafeNotification.clear();
    if (!key) return;
    void showUnsafeRepositoryNotification(repositoryCount, unsafeCount, (message, _options, ...labels) => new Promise(resolve => {
      const handle = this.notifications.prompt(Severity.Error, message, labels.map(label => ({ label, run: () => resolve(label) })),
        { onCancel: () => resolve(undefined) });
      this.unsafeNotification.value = toDisposable(() => { resolve(undefined); handle.close(); });
    }), gitText, () => {
      if (this.unsafePromptKey === key) void this.commands.executeCommand('git.manageUnsafeRepositories');
    }, url => { void this.commands.executeCommand('vscode.open', URI.parse(url)); }).catch(error => this.notifications.error(String(error)));
  }
}
registerWorkbenchContribution2(WorkspaceSourceControl.ID, WorkspaceSourceControl, WorkbenchPhase.AfterRestored);

CommandsRegistry.registerCommand(refreshCommand, (accessor, context?: unknown) => {
  const view = accessor.get(ISCMViewService);
  // 标题栏原生 ActionViewItem 可传入 { preserveFocus }，不是仓库对象。
  const provider = context instanceof WorkspaceGitProvider ? context
    : view.focusedRepository?.provider ?? view.visibleRepositories[0]?.provider;
  if (provider instanceof WorkspaceGitProvider) return refresh(provider);
});

function localRepository(context: unknown, scm: ISCMService, view: ISCMViewService) {
  if (context instanceof WorkspaceGitProvider) return scm.getRepository(context.id);
  if (context instanceof GitResourceGroup) return scm.getRepository(context.provider.id);
  const candidate = view.focusedRepository ?? view.visibleRepositories[0];
  return candidate?.provider instanceof WorkspaceGitProvider ? candidate : undefined;
}

const revealRepository = (key: string, id: string) =>
  getWorkbenchContribution<WorkspaceSourceControl>(WorkspaceSourceControl.ID).revealRepository(key, id);
registerLocalGitCommands(WorkspaceGitProvider, GitResourceGroup, localRepository, gitText, revealRepository);
registerNetworkGitCommands(WorkspaceGitProvider, localRepository, gitText);
registerCloneGitCommands(gitText, revealRepository);

const realtimeCommand = 'backyard.git.configureRealtime';
CommandsRegistry.registerCommand(realtimeCommand, async (accessor, context?: unknown) => {
  const repository = localRepository(context, accessor.get(ISCMService), accessor.get(ISCMViewService));
  if (repository?.provider instanceof WorkspaceGitProvider) await configureGitRealtime(accessor, repository.provider);
});
const realtimeMenuItem = {
  command: { id: realtimeCommand, title: t('workbench.git.realtimeSettings') },
  when: ContextKeyExpr.equals('scmProvider', 'git'), group: 'config',
};
MenuRegistry.appendMenuItem(MenuId.SCMSourceControl, realtimeMenuItem);
MenuRegistry.appendMenuItem(MenuId.SCMTitle, realtimeMenuItem);


CommandsRegistry.registerCommand(openParentsCommand, accessor => {
  const browser = accessor.get(IWorkspaceBrowser);
  const quick = accessor.get(IQuickInputService);
  const { selectedKey, status } = browser.state;
  const parent = status?.parent;
  if (!selectedKey || !parent?.can_open || status?.repositories.some(repo => repo.repository_id === parent.repository_id)) return;
  return openRepositoriesInParentFolders({
    parentRepositories: [parent.native_root],
    openParentRepository: () => browser.openParent(selectedKey, parent.repository_id),
  }, async (items, options) => quick.pick(items.map(item => item.kind === -1
    ? { type: 'separator' as const, label: item.label } : item), options),
  gitText);
});
