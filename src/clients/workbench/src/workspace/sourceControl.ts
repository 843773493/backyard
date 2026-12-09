import { t } from '../../../shared/core/i18n/index.js';
import { Disposable, MutableDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Emitter, Event } from '../../upstream/src/vs/base/common/event.js';
import { constObservable, observableValue } from '../../upstream/src/vs/base/common/observable.js';
import { ResourceTree } from '../../upstream/src/vs/base/common/resourceTree.js';
import { basename } from '../../upstream/src/vs/base/common/resources.js';
import type { URI } from '../../upstream/src/vs/base/common/uri.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr, IContextKeyService, RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { ILanguageService } from '../../upstream/src/vs/editor/common/languages/language.js';
import { IModelService } from '../../upstream/src/vs/editor/common/services/model.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { getWorkbenchContribution, registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { Extensions, type IViewsRegistry } from '../../upstream/src/vs/workbench/common/views.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IDecorationsService, type IDecorationData } from '../../upstream/src/vs/workbench/services/decorations/common/decorations.js';
import { ISCMService, VIEW_PANE_ID, type ISCMProvider, type ISCMResource, type ISCMResourceGroup } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { gatewayWorkspaceOwner, type WorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import type { WorkspaceGitChangeDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { GitComparisonDocuments, type GitComparison, type GitGroup } from '../resources/gitComparisonDocuments.js';
import { IWorkspaceBrowser } from './browseWorkspace.js';
import { workspaceFileUri } from './workspaceFiles.js';
import { gitDecoration } from './gitDecorations.js';

const groupLabel = {
  staged: 'workbench.git.staged', unstaged: 'workbench.git.unstaged',
  untracked: 'workbench.git.untracked', conflict: 'workbench.git.conflict',
} as const;
const sourceControlState = new RawContextKey<string>('boxteam.scmState', 'loading');
const viewsRegistry = Registry.as<IViewsRegistry>(Extensions.ViewsRegistry);
for (const [value, key] of [
  ['loading', 'workbench.files.loading'], ['unavailable', 'workbench.git.unavailable'],
  ['not-git', 'workbench.git.noRepository'],
] as const) {
  viewsRegistry.registerViewWelcomeContent(VIEW_PANE_ID, {
    content: `${t(key)}\n[${t('workbench.files.selectWorkspace')}](command:boxteam.workspaceFiles.selectWorkspace)`, when: ContextKeyExpr.and(sourceControlState.isEqualTo(value), ContextKeyExpr.equals('scm.providerCount', 0)),
  });
}

class GitResourceGroup implements ISCMResourceGroup {
  readonly onDidChange = Event.None;
  readonly hideWhenEmpty = true;
  readonly contextValue = undefined;
  readonly multiDiffEditorEnableViewChanges = false;
  readonly resourceTree: ResourceTree<ISCMResource, ISCMResourceGroup>;
  resources: ISCMResource[] = [];

  constructor(readonly id: GitGroup, readonly provider: ISCMProvider) {
    this.resourceTree = new ResourceTree(this, provider.rootUri);
  }
  get label() { return t(groupLabel[this.id]); }
  get onDidChangeResources() { return this.provider.onDidChangeResources; }
}

class WorkspaceGitProvider extends Disposable implements ISCMProvider {
  readonly providerId = 'boxteam.workspaceGit';
  readonly label = 'Git';
  readonly iconPath = Codicon.sourceControl;
  readonly contextValue = constObservable(undefined);
  readonly activeRepositoryName = constObservable(undefined);
  readonly commitTemplate = constObservable('');
  readonly artifactProvider = constObservable(undefined);
  readonly historyProvider = constObservable(undefined);
  readonly actionButton = constObservable(undefined);
  readonly statusBarCommands = constObservable(undefined);
  readonly count = observableValue<number>(this, 0);
  readonly onDidChangeResourceGroups = Event.None;
  private readonly changes = this._register(new Emitter<void>());
  readonly onDidChangeResources = this.changes.event;
  readonly groups: GitResourceGroup[] = (Object.keys(groupLabel) as GitGroup[]).map(kind => new GitResourceGroup(kind, this));
  private readonly decorations = this._register(new Emitter<readonly URI[]>());
  private badges = new Map<string, { uri: URI; data: IDecorationData }>();

  constructor(readonly id: string, readonly name: string, readonly rootUri: URI, readonly inputBoxTextModel: ITextModel,
    private readonly owner: WorkspaceOwner, private readonly root: string, private readonly repositoryId: string,
    decorate: IDecorationsService, private readonly open: (spec: GitComparison, name: string, preserveFocus: boolean) => Promise<void>,
  ) {
    super();
    this._register(inputBoxTextModel);
    this._register(decorate.registerDecorationsProvider({ label: 'Git', onDidChange: this.decorations.event,
      provideDecorations: uri => this.badges.get(uri.toString())?.data }));
  }

  replace(entries: readonly WorkspaceGitChangeDTO[]): void {
    const byGroup = new Map(this.groups.map(group => [group.id, group]));
    const badges = new Map<string, { uri: URI; data: IDecorationData }>();
    for (const group of this.groups) {
      group.resources = [];
      group.resourceTree.clear();
    }
    for (const entry of entries) {
      const sourceUri = workspaceFileUri(this.owner, entry.path, this.root);
      const { marker, label, color } = gitDecoration(entry);
      badges.set(sourceUri.toString(), { uri: sourceUri, data: { letter: marker, color, tooltip: label, bubble: true } });
      const append = (kind: GitGroup) => {
        const group = byGroup.get(kind)!;
        const resource: ISCMResource = {
          resourceGroup: group, sourceUri, decorations: { tooltip: label },
          contextValue: undefined, command: undefined,
          multiDiffEditorOriginalUri: undefined, multiDiffEditorModifiedUri: undefined,
          open: preserveFocus => this.open({ ...this.owner, repositoryId: this.repositoryId, path: entry.path, group: kind },
            `${basename(sourceUri)} · ${group.label}`, preserveFocus),
        };
        group.resources.push(resource);
        group.resourceTree.add(sourceUri, resource);
      };
      if (entry.conflicted) append('conflict');
      else {
        if (entry.staged) append('staged');
        if (entry.unstaged) append('unstaged');
        if (entry.untracked) append('untracked');
      }
    }
    const changed = new Map([...this.badges, ...badges]);
    this.badges = badges;
    this.count.set(entries.length, undefined);
    this.decorations.fire([...changed.values()].map(item => item.uri));
    this.changes.fire();
  }
  async getOriginalResource(): Promise<null> { return null; }
}

class WorkspaceSourceControl extends Disposable {
  static readonly ID = 'boxteam.workspaceSourceControl';
  private readonly observation = this._register(new MutableDisposable());
  private readonly repository = this._register(new MutableDisposable<ReturnType<ISCMService['registerSCMProvider']>>());
  private entries?: readonly WorkspaceGitChangeDTO[];
  private provider?: WorkspaceGitProvider;
  private visible = false;
  private readonly welcome;
  private error?: string;

  constructor(@IWorkspaceBrowser private readonly browser: IWorkspaceBrowser,
    @IViewsService views: IViewsService,
    @ISCMService private readonly scm: ISCMService,
    @IDecorationsService private readonly decorations: IDecorationsService,
    @IModelService private readonly models: IModelService,
    @ILanguageService private readonly languages: ILanguageService,
    @IEditorService private readonly editors: IEditorService,
    @IContextKeyService contexts: IContextKeyService,
    @INotificationService private readonly notifications: INotificationService,
  ) {
    super();
    this.welcome = sourceControlState.bindTo(contexts);
    this._register(browser.onDidChange(() => this.update()));
    this._register(views.onDidChangeViewVisibility(event => { if (event.id === VIEW_PANE_ID) this.observe(event.visible); }));
    this.observe(views.isViewVisible(VIEW_PANE_ID));
  }

  private observe(visible: boolean): void {
    this.visible = visible;
    if (visible && !this.observation.value) this.observation.value = this.browser.observe();
    if (!visible) this.observation.clear();
    this.update();
  }

  private update(): void {
    const { selectedKey, target, status, selectionError, gitError } = this.browser.state;
    const repositoryId = status?.repository_id;
    if (!this.visible || !target || !selectedKey || !repositoryId) {
      this.repository.clear();
      this.provider = undefined;
      this.entries = undefined;
      const error = selectionError ?? gitError;
      this.welcome.set(error ? 'unavailable' : status ? 'not-git' : 'loading');
      if (this.visible && error && error !== this.error && error !== t('workbench.files.gitReconnecting')) this.notifications.error(error);
      this.error = this.visible ? error : undefined;
      return;
    }
    this.error = undefined;
    const owner = gatewayWorkspaceOwner(target);
    const id = JSON.stringify([selectedKey, repositoryId]);
    if (this.provider?.id !== id || this.provider.name !== target.name) {
      this.repository.clear();
      const rootUri = workspaceFileUri(owner, status.root_uri, status.root_uri);
      const model = this.models.createModel('', this.languages.createById('scminput'));
      this.provider = new WorkspaceGitProvider(id, target.name, rootUri, model, owner, status.root_uri,
        repositoryId, this.decorations, async (spec, name, preserveFocus) => {
          try {
            const documents = getWorkbenchContribution<GitComparisonDocuments>(GitComparisonDocuments.ID);
            await this.editors.openEditor(await documents.openInput(spec, name, preserveFocus));
          } catch (error) { this.notifications.error(String(error)); }
        });
      this.repository.value = this.scm.registerSCMProvider(this.provider);
      this.repository.value.input.visible = false; // 只读 SCM 不显示提交输入。
      this.entries = undefined;
    }
    if (this.entries !== status.changes) {
      this.entries = status.changes;
      this.provider.replace(status.changes);
    }
  }
}
registerWorkbenchContribution2(WorkspaceSourceControl.ID, WorkspaceSourceControl, WorkbenchPhase.AfterRestored);

registerAction2(class RefreshWorkspaceGit extends Action2 {
  constructor() {
    super({ id: 'boxteam.workspaceGit.refresh', title: { value: t('workbench.git.refresh'), original: 'Refresh Git Status' },
      icon: Codicon.refresh, f1: false, menu: { id: MenuId.SCMTitle, group: 'navigation', order: 1,
        when: ContextKeyExpr.equals('view', VIEW_PANE_ID) } });
  }
  run(accessor: ServicesAccessor): void { accessor.get(IWorkspaceBrowser).refresh(); }
});
