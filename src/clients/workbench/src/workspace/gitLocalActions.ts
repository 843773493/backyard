import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { basename } from '../../upstream/src/vs/base/common/resources.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ConfigurationTarget, IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IDialogService, IFileDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { getWorkbenchContribution } from '../../upstream/src/vs/workbench/common/contributions.js';
import { INotificationService, Severity } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IMarkerService, MarkerSeverity } from '../../upstream/src/vs/platform/markers/common/markers.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService, QuickInputButtonLocation } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { getCodeEditor, isDiffEditor } from '../../upstream/src/vs/editor/browser/editorBrowser.js';
import { Range } from '../../upstream/src/vs/editor/common/core/range.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { fromNow } from '../../upstream/src/vs/base/common/date.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { EditorResourceAccessor, EditorsOrder, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import type { ISCMHistoryItem } from '../../upstream/src/vs/workbench/contrib/scm/common/history.js';
import { ISCMService, ISCMViewService, type ISCMRepository } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { OpenScmGroupAction } from '../../upstream/src/vs/workbench/contrib/multiDiffEditor/browser/scmMultiDiffSourceResolver.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { IHostService } from '../../upstream/src/vs/workbench/services/host/browser/host.js';
import { FileOperationError, FileOperationResult, IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { ITextFileService } from '../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { IWorkingCopyService } from '../../upstream/src/vs/workbench/services/workingCopy/common/workingCopyService.js';
import { chooseConflictDeletion, chooseProtectedCommitBranch, commitVariants, confirmCommitDiagnostics, confirmDiscard, confirmEmptyCommit, confirmNoVerifyCommit, confirmUndoCommit, confirmUnresolvedStage, gitCheckoutActions, gitCheckoutTypes, gitRefPicks, gitWorktreePick, gitWorktreeName, manageUnsafeRepositories, openAllGitChanges, reopenClosedRepositories, sanitizeBranchName, sanitizeTagName, smartCommitMode, stageAll, stageAllTracked, stageAllUntracked, unstageAll, viewGitGroupChanges } from '../../upstream/extensions/git/src/commands.js';
import { appendGitIgnore, generateRandomBranchName } from '../../upstream/extensions/git/src/repository.js';
import picomatch from 'picomatch/posix';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { getWorkspaceFileRoots } from '../../../web/src/api/workspaceFilesystem.js';
import type { WorkspaceGitHeadDTO, WorkspaceGitHistoryRef, WorkspaceGitHistoryRefsDTO, WorkspaceGitLocalActionDTO, WorkspaceGitLocalActionRequest, WorkspaceGitNetworkOptionsDTO, WorkspaceGitWorktree, WorkspaceGitWorktreesDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { gitComparisonScheme, gitComparisonSource, gitRepositoryPath } from '../resources/gitComparisonDocuments.js';
import { gateway } from './agentApi.js';
import { IWorkspaceBrowser } from './browseWorkspace.js';
import { filesViewId, type WorkspaceFilesView } from './filesView.js';
import type { WorkspaceGitHistoryItemRef } from './gitHistory.js';
import type { GitArtifact } from './gitArtifacts.js';
import { workspaceFileSource, workspaceFileUri } from './workspaceFiles.js';
import { registerGitStashCommands } from './gitStashActions.js';
import { observeGitOperation } from './gitOutput.js';
import { GitCommitEditor } from './gitCommitEditor.js';
import { closeGitDiffEditors } from './gitDiffActions.js';
import type { GitResourceGroup, WorkspaceGitProvider, WorkspaceGitResource } from './sourceControl.js';
import { openGitWindow } from './gitWindow.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';

export const gitConfiguration = (configuration: IConfigurationService, resource?: URI) => ({
  get: <T>(name: string) => configuration.getValue<T>('git.' + name, { resource }),
  update: (name: string, value: boolean) => configuration.updateValue('git.' + name, value, ConfigurationTarget.USER),
});

// 固定上游用 picomatch 解释用户设置。Git 引用名统一使用斜杠，匹配不依赖入口 OS。
export function gitProtectedBranch(value: unknown, branch: string | undefined): boolean {
  const patterns = (Array.isArray(value) ? value : [value])
    .map(pattern => typeof pattern === 'string' ? pattern.trim() : '').filter(Boolean);
  return !!branch && patterns.length > 0 && picomatch(patterns)(branch);
}

export async function runLocalGitAction(owner: WorkspaceRouteOwner, request: WorkspaceGitLocalActionRequest): Promise<WorkspaceGitLocalActionDTO> {
  return observeGitOperation(owner, request.repository_id ?? undefined, request.action, async () => {
    const result = await gateway.request<WorkspaceGitLocalActionDTO>('/api/v1/workspace/git/local-action',
      { method: 'POST', body: JSON.stringify(request) }, workspaceRequestKey(owner));
    if (result.workspace_id !== owner.workspaceId || result.action !== request.action
      || (request.repository_id && result.repository_id !== request.repository_id)) throw new Error(t('workbench.git.ownerMismatch'));
    if (result.outcome !== 'succeeded' &&
      !(['delete_branch', 'delete_worktree', 'inspect_worktree_migration'].includes(request.action) && result.outcome === 'confirmation_required') &&
      !(request.action === 'migrate_worktree' && result.outcome === 'conflicts')) {
      throw new Error(result.detail ?? t('workbench.git.outcomeUnknown'));
    }
    return result;
  });
}

async function readHead(provider: WorkspaceGitProvider, includeTemplate = false, signal?: AbortSignal): Promise<WorkspaceGitHeadDTO> {
  const head = await gateway.request<WorkspaceGitHeadDTO>(
    `/api/v1/workspace/git/head?repository_id=${provider.repositoryId}${includeTemplate ? '&include_template=true' : ''}`,
    { signal }, workspaceRequestKey(provider.owner));
  if (head.workspace_id !== provider.owner.workspaceId || head.repository_id !== provider.repositoryId) {
    throw new Error(t('workbench.git.ownerMismatch'));
  }
  return head;
}

export async function readCommitTemplate(provider: WorkspaceGitProvider, signal?: AbortSignal): Promise<string> {
  const { commit_template } = await readHead(provider, true, signal);
  return (commit_template ?? '').replace(/^\s*#.*$\n?/gm, '').trim();
}

export async function readWorktrees(provider: WorkspaceGitProvider): Promise<WorkspaceGitWorktree[]> {
  const owner = provider.owner;
  const listing = await gateway.request<WorkspaceGitWorktreesDTO>(
    '/api/v1/workspace/git/worktrees?repository_id=' + provider.repositoryId, {}, workspaceRequestKey(owner));
  if (listing.workspace_id !== owner.workspaceId || listing.repository_id !== provider.repositoryId) {
    throw new Error(t('workbench.git.ownerMismatch'));
  }
  return listing.worktrees;
}

export async function readRefs(provider: WorkspaceGitProvider, details: boolean,
  sort: typeof provider.referenceSort | 'creatordate' = provider.referenceSort): Promise<WorkspaceGitHistoryRefsDTO> {
  const result = await gateway.request<WorkspaceGitHistoryRefsDTO>(
    `/api/v1/workspace/git/history/refs?repository_id=${provider.repositoryId}&details=${details}&sort=${sort}`,
    {}, workspaceRequestKey(provider.owner));
  if (result.workspace_id !== provider.owner.workspaceId || result.repository_id !== provider.repositoryId) {
    throw new Error(t('workbench.git.ownerMismatch'));
  }
  return result;
}

export async function readNetworkOptions(provider: WorkspaceGitProvider): Promise<WorkspaceGitNetworkOptionsDTO> {
  const result = await gateway.request<WorkspaceGitNetworkOptionsDTO>(
    `/api/v1/workspace/git/network-options?repository_id=${provider.repositoryId}`, {}, workspaceRequestKey(provider.owner));
  if (result.workspace_id !== provider.owner.workspaceId || result.repository_id !== provider.repositoryId) {
    throw new Error(t('workbench.git.ownerMismatch'));
  }
  return result;
}

const currentBranch = (state: WorkspaceGitHistoryRefsDTO) => state.head?.id.startsWith('refs/heads/')
  ? state.head.id.slice('refs/heads/'.length) : undefined;
const refTarget = (ref: WorkspaceGitHistoryRef | undefined) => ref?.revision ? { id: ref.id, revision: ref.revision } : undefined;

function paths(resource: WorkspaceGitResource, staged: boolean): string[] {
  const { entry } = resource;
  return [entry.repository_path, ...(entry.original_repository_path && (staged ? entry.staged : entry.unstaged) === 'R'
    ? [entry.original_repository_path] : [])];
}

export function gitProviderForUri(resource: URI | undefined, providers: readonly WorkspaceGitProvider[]): WorkspaceGitProvider | undefined {
  if (resource?.scheme === gitComparisonScheme) {
    const source = gitComparisonSource(resource);
    return providers.find(provider => source.repositoryId === provider.repositoryId
      && gatewayWorkspaceKey(source) === gatewayWorkspaceKey(provider.owner));
  }
  if (resource?.scheme !== 'boxteam-file') return;
  const source = workspaceFileSource(resource);
  const key = gatewayWorkspaceKey(source);
  return providers.filter(provider => gatewayWorkspaceKey(provider.owner) === key)
    .map(provider => ({ provider, root: workspaceFileSource(provider.rootUri).path }))
    .filter(({ root }) => source.path === root || source.path.startsWith(root + '/'))
    .sort((left, right) => right.root.length - left.root.length)[0]?.provider;
}

export function gitResourcesForUri(resource: URI | undefined, providers: readonly WorkspaceGitProvider[]): WorkspaceGitResource[] {
  const provider = gitProviderForUri(resource, providers);
  if (!provider || !resource) return [];
  const source = resource.scheme === gitComparisonScheme ? gitComparisonSource(resource) : undefined;
  const path = source?.path ?? workspaceFileSource(resource).path;
  return provider.groups.flatMap(group => group.resources.filter(entry => entry.entry.path === path && (!source
    || source.group === group.kind || (source.group === 'untracked' && group.kind === 'unstaged' && entry.entry.untracked))));
}

export function registerLocalGitCommands(
  Provider: typeof WorkspaceGitProvider, Group: typeof GitResourceGroup,
  resolve: (context: unknown, scm: ISCMService, view: ISCMViewService) => ISCMRepository | undefined,
  gitText: (message: string) => string,
  revealRepository: (key: string, id: string) => void,
): void {
  const translate = (message: string, ...args: (string | number)[]) =>
    gitText(message).replace(/\{(\d+)\}/g, (fragment, index) => String(args[Number(index)] ?? fragment));
  const refPicks = (refs: WorkspaceGitHistoryRef[], options: Parameters<typeof gitRefPicks<WorkspaceGitHistoryRef>>[1],
    config: ReturnType<typeof gitConfiguration>) =>
    gitRefPicks<WorkspaceGitHistoryRef>(refs, options, config.get<number>('commitShortHashLength') ?? 7, translate, fromNow);
  CommandsRegistry.registerCommand('git.init', async (accessor, skipFolderPrompt?: boolean) => {
    const browser = accessor.get(IWorkspaceBrowser);
    const quick = accessor.get(IQuickInputService);
    const config = gitConfiguration(accessor.get(IConfigurationService));
    const { target, status, gatewayConnectionId, requestKey } = browser.state;
    if (!target || !status || status.repositories.some(repo => repo.root_uri.endsWith('/resources/files/root')) || status.parent
      || status.unsafe_repositories.some(repo => repo.root_uri === resourceFileRootUri(repo.root_uri))) return;
    if (skipFolderPrompt !== true && !await quick.pick([{ label: target.name }], {
      placeHolder: gitText('Pick workspace folder to initialize git repo in'), ignoreFocusLost: true,
    })) return;
    if (browser.state.requestKey === requestKey) {
      await runLocalGitAction({ ...gatewayWorkspaceOwner(target), gatewayConnectionId }, { action: 'initialize', repository_paths: [],
        branch: sanitizeBranchName(config.get('defaultBranchName'), config.get('branchWhitespaceChar')) });
    }
  });
  CommandsRegistry.registerCommand('git.manageUnsafeRepositories', async accessor => {
    const browser = accessor.get(IWorkspaceBrowser);
    const quick = accessor.get(IQuickInputService);
    const { selectedKey, status } = browser.state;
    if (!selectedKey || !status?.unsafe_repositories.length) return;
    const candidates = new Map(status.unsafe_repositories.map(candidate => [candidate.native_root, candidate]));
    await manageUnsafeRepositories([...candidates.keys()], root => browser.trustRepository(selectedKey, candidates.get(root)!),
      (items, options) => quick.pick<{ label: string; description?: string; item: typeof items[number] }>(
        items.map(item => item.kind === -1 ? { type: 'separator' as const }
          : { label: item.label, description: item.description, item }), { ...options, sortByLabel: false }).then(pick => pick?.item),
      gitText);
  });

  const withRepository = (accessor: ServicesAccessor, context: unknown) => {
    const repository = resolve(context, accessor.get(ISCMService), accessor.get(ISCMViewService));
    return repository?.provider instanceof Provider ? { provider: repository.provider, input: repository.input } : undefined;
  };
  const pickRepository = async (accessor: ServicesAccessor, context: unknown, linked?: boolean) => {
    const scm = accessor.get(ISCMService), view = accessor.get(ISCMViewService), quick = accessor.get(IQuickInputService);
    const matches = (repository: ISCMRepository): repository is ISCMRepository & { provider: WorkspaceGitProvider } =>
      repository.provider instanceof Provider && (linked === undefined || repository.provider.linkedWorktree === linked);
    if (context instanceof Provider || context instanceof Group) {
      const repository = resolve(context, scm, view);
      return repository && matches(repository) ? repository : undefined;
    }
    const repositories = [...scm.repositories].filter(matches);
    if (repositories.length <= 1) return repositories[0];
    const active = view.activeRepository.get()?.repository;
    const picks = repositories.map(repository => ({
      label: repository.provider.name,
      description: repository.provider.statusBarCommands.get()?.[0]?.title,
      iconClass: ThemeIcon.asClassName(repository.provider.linkedWorktree ? Codicon.listTree : Codicon.repo),
      repository,
    }));
    const index = picks.findIndex(pick => pick.repository === active);
    if (index > 0) picks.unshift(...picks.splice(index, 1));
    const selected = (await quick.pick(picks, { placeHolder: gitText('Choose a repository'), sortByLabel: false }))?.repository;
    if (selected && scm.getRepository(selected.provider.id) === selected) return selected;
    return undefined;
  };
  registerGitStashCommands(withRepository, gitText, runLocalGitAction);
  CommandsRegistry.registerCommand('git.closeAllDiffEditors', (accessor, context: unknown) => {
    const selection = withRepository(accessor, context);
    if (selection) return closeGitDiffEditors(accessor.get(IEditorService), selection.provider);
  });
  CommandsRegistry.registerCommand('git.closeAllUnmodifiedEditors', accessor => {
    const editors = accessor.get(IEditorService);
    const providers = [...accessor.get(ISCMService).repositories].map(item => item.provider)
      .filter((provider): provider is WorkspaceGitProvider => provider instanceof Provider);
    return editors.closeEditors(editors.getEditors(EditorsOrder.SEQUENTIAL).filter(({ editor }) => {
      const resource = EditorResourceAccessor.getCanonicalUri(editor, { filterByScheme: 'boxteam-file' });
      return !editor.isDirty() && !!gitProviderForUri(resource, providers) && !gitResourcesForUri(resource, providers).length;
    }), { preserveFocus: true });
  });
  for (const command of ['createBranch', 'createTag', 'createWorktree'] as const) {
    const target = command === 'createBranch' ? 'branch' : command;
    CommandsRegistry.registerCommand('git.repositories.' + command, (accessor, context: unknown) =>
      accessor.get(ICommandService).executeCommand('git.' + target, context));
  }
  for (const [id, value] of Object.entries({
    copyCommitHash: (artifact: GitArtifact) => artifact.ref?.revision,
    copyBranchName: (artifact: GitArtifact) => artifact.name,
    copyTagName: (artifact: GitArtifact) => artifact.name,
    copyStashName: (artifact: GitArtifact) => artifact.name,
    stashCopyBranchName: (artifact: GitArtifact) => artifact.stash?.branch,
    worktreeCopyBranchName: (artifact: GitArtifact) => artifact.worktree?.branch,
    worktreeCopyCommitHash: (artifact: GitArtifact) => artifact.worktree?.commit,
    worktreeCopyPath: (artifact: GitArtifact) => artifact.worktree?.native_root,
  })) {
    CommandsRegistry.registerCommand('git.repositories.' + id, async (accessor, _context: unknown, artifact?: GitArtifact) => {
      const text = artifact && value(artifact);
      if (text) await accessor.get(IClipboardService).writeText(text);
    });
  }
  CommandsRegistry.registerCommand('git.openAllChanges', async (accessor, context?: unknown) => {
    const provider = withRepository(accessor, context)?.provider;
    if (!provider) return;
    const editors = accessor.get(IEditorService);
    const group = (kind: 'unstaged' | 'untracked') => ({
      resourceStates: provider.groups.find(entry => entry.kind === kind)!.resources.map(resource => ({
        resourceUri: resource.file, type: resource.entry.unstaged ?? '',
      })),
    });
    await openAllGitChanges({ workingTreeGroup: group('unstaged'), untrackedGroup: group('untracked') },
      resource => editors.openEditor({ resource, options: { preserveFocus: true, inactive: true, pinned: true } }));
  });
  for (const [id, kind] of [['git.viewChanges', 'unstaged'], ['git.viewStagedChanges', 'staged'],
    ['git.viewUntrackedChanges', 'untracked']] as const) {
    CommandsRegistry.registerCommand(id, async (accessor, context?: unknown) => {
      const provider = withRepository(accessor, context)?.provider;
      if (!provider) return;
      const editors = accessor.get(IEditorService), notifications = accessor.get(INotificationService);
      const group = provider.groups.find(entry => entry.kind === kind)!;
      await viewGitGroupChanges({ root: provider.rootUri, sourceControl: provider },
        { id: group.id, label: group.label, resourceStates: group.resources },
        (title, root, groupId) => OpenScmGroupAction.openMultiFileDiffEditor(editors, title, root, groupId),
        message => notifications.info(message), translate);
    });
  }
  CommandsRegistry.registerCommand('git.openRepository', async accessor => {
    const browser = accessor.get(IWorkspaceBrowser), files = accessor.get(IFileDialogService);
    const { target, selectedKey, requestKey, gatewayConnectionId } = browser.state;
    if (!target || !selectedKey || !requestKey || !gatewayConnectionId && target.status !== 'ready') throw new Error(t('workbench.files.workspaceMissing'));
    const owner = { ...gatewayWorkspaceOwner(target), gatewayConnectionId };
    const { workspace_uri: root } = await getWorkspaceFileRoots(0, requestKey);
    const rootUri = workspaceFileUri(owner, root, root);
    const picked = (await files.showOpenDialog({ defaultUri: rootUri, availableFileSystems: [rootUri.scheme],
      canSelectFiles: false, canSelectFolders: true, canSelectMany: false, openLabel: gitText('Open Repository'),
    }))?.[0];
    if (!picked) return;
    const destination = workspaceFileSource(picked);
    if (destination.root !== root || gatewayWorkspaceKey(destination) !== selectedKey) throw new Error(t('workbench.git.ownerMismatch'));
    await browser.openRepository(selectedKey, root, destination.path);
  });

  CommandsRegistry.registerCommand('git.reopenClosedRepositories', async accessor => {
    const browser = accessor.get(IWorkspaceBrowser), quick = accessor.get(IQuickInputService);
    const { selectedKey } = browser.state;
    if (!selectedKey) return;
    await reopenClosedRepositories(browser.closedRepositories(selectedKey).map(repo => repo.root_uri),
      roots => browser.reopenRepositories(selectedKey, roots),
      (items, options) => quick.pick<{ item: typeof items[number]; label: string; description?: string }>(items.map(item =>
        item.kind === -1 ? { type: 'separator' as const }
        : { item, label: item.label, description: item.description }),
        { title: options.title, placeHolder: options.placeHolder }).then(pick => pick?.item),
      gitText);
  });

  for (const id of ['git.close', 'git.closeOtherRepositories']) {
    CommandsRegistry.registerCommand(id, async (accessor, context?: unknown, ...others: unknown[]) => {
      const browser = accessor.get(IWorkspaceBrowser);
      const provider = (await pickRepository(accessor, context))?.provider;
      if (!provider) return;
      const selectedKey = gatewayWorkspaceKey(provider.owner);
      const selected = new Set([provider, ...others.filter((entry): entry is WorkspaceGitProvider => entry instanceof Provider)]
        .filter(entry => gatewayWorkspaceKey(entry.owner) === selectedKey).map(entry => entry.repositoryId));
      const closing = (browser.state.status?.repositories ?? []).filter(repo =>
        selected.has(repo.repository_id) === (id === 'git.close'));
      if (closing.length) await browser.closeRepositories(selectedKey, closing);
    });
  }
  const promptBranch = async (
    quick: IQuickInputService, config: ReturnType<typeof gitConfiguration>, names: readonly string[],
    initialName?: string,
  ) => {
    const prefix = config.get<string>('branchPrefix') ?? '';
    const separator = config.get<string>('branchWhitespaceChar') ?? '-';
    const regex = new RegExp(config.get<string>('branchValidationRegex') ?? '');
    const random = config.get<boolean>('branchRandomName.enable');
    const dictionaries = config.get<string[]>('branchRandomName.dictionary') ?? [];
    const input = quick.createInputBox();
    input.placeholder = gitText('Branch name');
    input.prompt = gitText('Please provide a new branch name');
    input.ignoreFocusOut = true;
    const regenerate = { iconClass: ThemeIcon.asClassName(Codicon.refresh),
      tooltip: gitText('Regenerate Branch Name'), location: QuickInputButtonLocation.Inline };
    if (random) input.buttons = [regenerate];
    const validate = (value: string) => {
      const branch = sanitizeBranchName(value, separator);
      const error = names.includes(branch) ? translate('Branch "{0}" already exists', branch)
        : !regex.test(branch) ? translate('Branch name needs to match regex: {0}', regex.source) : undefined;
      input.validationMessage = error ?? (value !== branch ? translate('The new branch will be "{0}"', branch) : undefined);
      input.severity = error ? Severity.Error : value !== branch ? Severity.Info : Severity.Ignore;
      return error ? undefined : branch;
    };
    const setValue = (value: string) => {
      input.value = value;
      input.valueSelection = value.startsWith(prefix) ? [prefix.length, value.length] : undefined;
      validate(value);
    };
    const generated = () => (random ? generateRandomBranchName(prefix, separator, dictionaries, names) : undefined) ?? prefix;
    setValue(initialName ?? generated());
    return new Promise<string | undefined>(resolve => {
      input.onDidHide(() => resolve(undefined));
      input.onDidChangeValue(validate);
      input.onDidTriggerButton(() => setValue(generated()));
      input.onDidAccept(() => {
        const branch = validate(input.value);
        if (branch) resolve(branch);
      });
      input.show();
    }).finally(() => input.dispose());
  };

  CommandsRegistry.registerCommand('git.createWorktree', async (accessor, context: unknown) => {
    const quick = accessor.get(IQuickInputService), dialogs = accessor.get(IDialogService);
    const notifications = accessor.get(INotificationService);
    const files = accessor.get(IFileDialogService), browser = accessor.get(IWorkspaceBrowser);
    const configuration = accessor.get(IConfigurationService);
    const provider = (await pickRepository(accessor, context, false))?.provider;
    if (!provider) return;
    const config = gitConfiguration(configuration, provider.rootUri);
    const key = gatewayWorkspaceKey(provider.owner), repository_id = provider.repositoryId;
    const state = await readRefs(provider, false);
    if (!state.head) throw new Error(t('workbench.git.ownerMismatch'));
    const create = { label: '$(plus) ' + gitText('Create new branch...'), ref: 'HEAD', revision: state.head.revision };
    const choice = await quick.pick<typeof create>([create, { type: 'separator' }, ...state.refs.map(ref => ({
      label: ref.name, ref: ref.id, revision: ref.revision,
    }))], { placeHolder: gitText('Select a branch or tag to create the new worktree from'), ignoreFocusLost: true });
    if (!choice?.revision) return;
    const expected_commit = choice.revision;
    let branch: string | undefined;
    if (choice === create || choice.ref === state.head.id) {
      if (choice !== create && !(await dialogs.confirm({ type: 'warning',
        message: gitText('Branch "{0}" is already checked out in the current repository.').replace('{0}', choice.label),
        primaryButton: gitText('Create New Branch'),
      })).confirmed) return;
      branch = await promptBranch(quick, config, state.refs.filter(ref => ref.id.startsWith('refs/heads/')).map(ref => ref.name));
      if (!branch) return;
    }
    const name = gitWorktreeName(branch, choice.label, config.get('branchPrefix'));
    const root = (await getWorkspaceFileRoots(0, workspaceRequestKey(provider.owner))).workspace_uri;
    const rootUri = workspaceFileUri(provider.owner, root, root);
    const source = workspaceFileSource(provider.rootUri).path;
    const parent = source.startsWith(root + '/') ? source.slice(root.length + 1).split('/').slice(0, -1).map(decodeURIComponent) : [];
    const pathInput = quick.createInputBox();
    pathInput.placeholder = gitText('Worktree path');
    pathInput.prompt = gitText('Please provide a worktree path');
    pathInput.value = [...parent, provider.name + '.worktrees', name].join('/');
    pathInput.valueSelection = [pathInput.value.length - name.length, pathInput.value.length];
    pathInput.ignoreFocusOut = true;
    const folderButton = { iconClass: ThemeIcon.asClassName(Codicon.folder), tooltip: gitText('Select Worktree Destination') };
    pathInput.buttons = [folderButton];
    const path = await new Promise<string | undefined>((resolve, reject) => {
      let choosingFolder = false;
      pathInput.onDidAccept(() => {
        const parts = pathInput.value.trim().split(/[\\/]/);
        if (parts.some(part => !part || part === '.' || part === '..' || part.includes(':'))) {
          pathInput.validationMessage = t('workbench.git.worktreeRelativePath');
          return;
        }
        resolve(parts.map(encodeURIComponent).join('/'));
      });
      pathInput.onDidHide(() => { if (!choosingFolder) resolve(undefined); });
      pathInput.onDidTriggerButton(async button => {
        if (button !== folderButton) return;
        choosingFolder = true;
        try {
          const picked = (await files.showOpenDialog({ defaultUri: rootUri, availableFileSystems: [rootUri.scheme],
            canSelectFiles: false, canSelectFolders: true, canSelectMany: false,
            openLabel: gitText('Select as Worktree Destination') }))?.[0];
          if (picked) {
            const destination = workspaceFileSource(picked);
            if (destination.root !== root || gatewayWorkspaceKey(destination) !== key) throw new Error(t('workbench.git.ownerMismatch'));
            pathInput.value = [...destination.path.slice(root.length).split('/').filter(Boolean).map(decodeURIComponent), name].join('/');
          }
          pathInput.show();
        } catch (error) { reject(error); }
        finally { choosingFolder = false; }
      });
      pathInput.show();
    }).finally(() => pathInput.dispose());
    if (!path) return;
    const result = await provider.withOperation(() => runLocalGitAction(provider.owner, { action: 'create_worktree',
      repository_id, repository_paths: [], worktree: { destination: root + '/' + path,
        reference: choice.ref, expected_commit, new_branch: branch,
        include_files: config.get<string[]>('worktreeIncludeFiles') ?? [],
        symlink_folders: config.get<string[]>('worktreeSymlinkFolders') ?? [] } }));
    if (result.detail) notifications.warn(result.detail);
    if (!result.created_root_uri?.startsWith(root + '/')) throw new Error(t('workbench.git.ownerMismatch'));
    if (browser.state.selectedKey === key) await browser.openRepository(key, root, result.created_root_uri);
  });

  for (const command of ['git.openWorktree', 'git.openWorktreeInNewWindow']) {
    CommandsRegistry.registerCommand(command, async (accessor, context: unknown) => {
      const view = accessor.get(ISCMViewService), host = accessor.get(IHostService);
      const repository = await pickRepository(accessor, context, true);
      if (!repository) return;
      const { provider } = repository;
      if (command === 'git.openWorktree') view.focus(repository);
      else return openGitWindow(host, { ...provider.owner, repositoryId: provider.repositoryId,
        root: workspaceFileSource(provider.rootUri).path }, provider.name);
    });
  }
  for (const command of ['git.repositories.openWorktree', 'git.repositories.openWorktreeInNewWindow']) {
    CommandsRegistry.registerCommand(command, async (accessor, context: unknown, artifact?: GitArtifact) => {
      const provider = withRepository(accessor, context)?.provider;
      const item = artifact?.worktree;
      if (!provider || !item) return;
      const host = accessor.get(IHostService), browser = accessor.get(IWorkspaceBrowser);
      const owner = gatewayWorkspaceKey(provider.owner);
      // 目录 URI 由目标提供。打开前仍以目标的当前工作树清单校验身份。
      const current = (await readWorktrees(provider)).find(tree => tree.repository_id === item.repository_id);
      if (!current) throw new Error(t('workbench.git.ownerMismatch'));
      if (command.endsWith('InNewWindow')) {
        return openGitWindow(host, { ...provider.owner, repositoryId: current.repository_id, root: current.root_uri }, current.name);
      }
      await browser.openRepository(owner, resourceFileRootUri(current.root_uri)!, current.root_uri);
      revealRepository(owner, current.repository_id);
    });
  }
  for (const id of ['git.deleteWorktree', 'git.deleteWorktree2', 'git.repositories.deleteWorktree']) {
    CommandsRegistry.registerCommand(id, async (accessor, context: unknown, artifact?: GitArtifact) => {
      const quick = accessor.get(IQuickInputService), dialogs = accessor.get(IDialogService);
      const configuration = accessor.get(IConfigurationService), scm = accessor.get(ISCMService);
      const fromLinked = id === 'git.deleteWorktree2';
      const selected = (await pickRepository(accessor, context, fromLinked))?.provider;
      if (!selected) return;
      const owner = selected.owner, key = gatewayWorkspaceKey(owner);
      const listing = await readWorktrees(selected);
      let provider = selected;
      let item: WorkspaceGitWorktree | undefined;
      if (fromLinked) {
        item = listing.find(worktree => worktree.repository_id === selected.repositoryId);
        const main = listing.find(worktree => worktree.main);
        const openMain = [...scm.repositories].map(repository => repository.provider).find(candidate =>
          candidate instanceof Provider && gatewayWorkspaceKey(candidate.owner) === key && candidate.repositoryId === main?.repository_id);
        if (!(openMain instanceof Provider)) {
          await dialogs.error(gitText('You cannot delete the worktree you are currently in. Please switch to the main repository first.'));
          return;
        }
        provider = openMain;
      } else if (id === 'git.repositories.deleteWorktree') {
        item = listing.find(worktree => worktree.repository_id === artifact?.worktree?.repository_id);
        if (!item) throw new Error(t('workbench.git.ownerMismatch'));
      } else {
        const worktrees = listing.filter(worktree => !worktree.main);
        const shortHash = gitConfiguration(configuration, provider.rootUri).get<number>('commitShortHashLength') ?? 7;
        const picks = worktrees.map(worktree => gitWorktreePick(worktree, shortHash, translate, true));
        item = (await quick.pick<{ label: string; item?: WorkspaceGitWorktree }>(
          picks.length ? picks : [{ label: gitText('$(info) This repository has no worktrees.') }],
          { placeHolder: gitText('Select a worktree to delete'), sortByLabel: false }))?.item;
      }
      if (!item) return;
      const request = { repository_id: provider.repositoryId, repository_paths: [], worktree_repository_id: item.repository_id };
      const result = await provider.withOperation(() => runLocalGitAction(owner, { ...request, action: 'delete_worktree' }));
      if (result.outcome !== 'confirmation_required') return;
      const { confirmed } = await dialogs.confirm({ type: 'warning',
        message: gitText('The worktree contains modified or untracked files. Do you want to force delete?'),
        detail: translate('Worktree: {0}', item.native_root), primaryButton: gitText('Force Delete') });
      if (confirmed) await provider.act({ ...request, action: 'force_delete_worktree' });
    });
  }
  CommandsRegistry.registerCommand('git.migrateWorktreeChanges', async (accessor, context: unknown) => {
    const quick = accessor.get(IQuickInputService), dialogs = accessor.get(IDialogService);
    const notifications = accessor.get(INotificationService), commands = accessor.get(ICommandService);
    const provider = (await pickRepository(accessor, context, false))?.provider;
    if (!provider) return;
    const [{ branch }, listing] = await Promise.all([readHead(provider), readWorktrees(provider)]);
    const worktrees = listing.filter(worktree => !worktree.main);
    const item = worktrees.length === 1 ? worktrees[0] :
      (await quick.pick<{ label: string; item?: WorkspaceGitWorktree }>(
        worktrees.length ? worktrees.map(worktree => gitWorktreePick(worktree, 7, translate, false))
          : [{ label: gitText('$(info) This repository has no worktrees.') }],
        { placeHolder: gitText('Select a worktree to migrate changes from'), sortByLabel: false }))?.item;
    if (!item) return;
    const plan = { repository_id: provider.repositoryId, expected_branch: branch ?? '',
      repository_paths: [], worktree_repository_id: item.repository_id };
    const receipt = await runLocalGitAction(provider.owner, { ...plan, action: 'inspect_worktree_migration' });
    if (receipt.outcome === 'succeeded') {
      notifications.info(gitText('There are no changes in the selected worktree to migrate.'));
      return;
    }
    const { confirmed } = await dialogs.confirm({ type: 'warning',
      message: gitText('Proceed with migrating changes to the current repository?'),
      detail: gitText("This will apply the worktree's changes to this repository and discard changes in the worktree.\nThis is IRREVERSIBLE!"),
      primaryButton: gitText('Proceed') });
    if (!confirmed) return;
    const result = await provider.withOperation(() => runLocalGitAction(provider.owner, { ...plan, action: 'migrate_worktree' }));
    if (result.outcome === 'conflicts') {
      notifications.prompt(Severity.Warning,
        gitText('There are merge conflicts from migrating changes. Please resolve them before committing.'),
        [{ label: gitText('Show Changes'), run: () => commands.executeCommand('workbench.view.scm') }]);
    }
  });
  for (const [id, operation] of Object.entries({ stageAll, stageAllTracked, stageAllUntracked, unstageAll })) {
    CommandsRegistry.registerCommand('git.' + id, async (accessor, context: unknown) => {
      const selected = withRepository(accessor, context);
      if (!selected) return;
      const { provider } = selected;
      const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
      const entries = (group: 'unstaged' | 'untracked') => provider.groups.find(item => item.kind === group)!.resources
        .flatMap(resource => paths(resource, false).map(resourceUri => ({ resourceUri, type: resource.entry.untracked ? 'untracked' : 'tracked' })));
      await operation({
        workingTreeGroup: { resourceStates: entries('unstaged') },
        untrackedGroup: { resourceStates: entries('untracked') },
        add: async (repository_paths, options) => {
          if (repository_paths.length) await provider.act({ action: 'stage', repository_paths: [...new Set(repository_paths)], update: options?.update });
        },
        revert: repository_paths => provider.act({ action: 'unstage', repository_paths }),
      }, config);
    });
  }

  function selectedResources(accessor: ServicesAccessor, args: unknown[], candidates: (kind: GitResourceGroup['kind']) => boolean,
    useComparison = false) {
    const explicit = args.filter((candidate): candidate is WorkspaceGitResource => typeof candidate === 'object'
      && candidate !== null && 'resourceGroup' in candidate && candidate.resourceGroup instanceof Group && 'entry' in candidate);
    if (explicit.length) return explicit.filter(entry => candidates(entry.resourceGroup.kind));
    const editors = accessor.get(IEditorService);
    const active = editors.activeEditor;
    const primary = EditorResourceAccessor.getCanonicalUri(active, { supportSideBySide: SideBySideEditor.PRIMARY });
    let resource = args.find(URI.isUri) ?? primary;
    if (useComparison && isDiffEditor(editors.activeTextEditorControl) && resource && resource.toString() === primary?.toString()) {
      const original = EditorResourceAccessor.getCanonicalUri(active, { supportSideBySide: SideBySideEditor.SECONDARY });
      if (original?.scheme === gitComparisonScheme) resource = original;
    }
    const providers = [...accessor.get(ISCMService).repositories].map(({ provider }) => provider)
      .filter((provider): provider is WorkspaceGitProvider => provider instanceof Provider);
    const matched = gitResourcesForUri(resource, providers).find(entry => candidates(entry.resourceGroup.kind));
    return matched ? [matched] : [];
  }

  CommandsRegistry.registerCommand('git.revealInExplorer', async (accessor, ...args: unknown[]) => {
    const [resource] = selectedResources(accessor, args, () => true);
    if (!resource) return;
    const path = resource.entry.workspace_path;
    if (!path) throw new Error(t('workbench.files.revealMissing', resource.entry.path));
    const files = await accessor.get(IViewsService).openView<WorkspaceFilesView>(filesViewId, true);
    files?.revealFile(gatewayWorkspaceKey(resource.resourceGroup.provider.owner), path);
  });

  CommandsRegistry.registerCommand('git.ignore', async (accessor, ...args: unknown[]) => {
    const editors = accessor.get(IEditorService), textFiles = accessor.get(ITextFileService);
    const resources = selectedResources(accessor, args, kind => kind === 'unstaged' || kind === 'untracked');
    const repositories = new Map<WorkspaceGitProvider, Set<string>>();
    for (const { resourceGroup: { provider }, entry: { repository_path } } of resources) {
      const ignored = repositories.get(provider) ?? new Set<string>();
      ignored.add(repository_path);
      repositories.set(provider, ignored);
    }
    for (const [provider, ignored] of repositories) {
      const resource = URI.joinPath(provider.rootUri, '.gitignore');
      const paths = [...ignored];
      let text: ITextModel | undefined;
      try {
        text = (await textFiles.files.resolve(resource)).textEditorModel ?? undefined;
      } catch (error) {
        if (!(error instanceof FileOperationError) || error.fileOperationResult !== FileOperationResult.FILE_NOT_FOUND) throw error;
        await textFiles.create([{ resource, value: appendGitIgnore(paths, '') }]);
        await editors.openEditor({ resource });
        continue;
      }
      if (!text) throw new Error(t('workbench.git.selectionChanged'));
      await editors.openEditor({ resource });
      const line = text.getLineCount(), end = text.getLineMaxColumn(line);
      text.pushEditOperations(null, [{ range: new Range(line, end, line, end), text: appendGitIgnore(paths, text.getLineContent(line)) }],
        () => null);
      if (!await textFiles.save(resource)) throw new Error(t('workbench.git.selectionChanged'));
    }
  });

  for (const id of ['git.openFile', 'git.openFile2', 'git.openChange']) {
    CommandsRegistry.registerCommand(id, async (accessor, ...args: unknown[]) => {
      const editors = accessor.get(IEditorService);
      const resources = selectedResources(accessor, args, () => true);
      if (id === 'git.openChange') {
        for (const resource of resources) await resource.openChange(false);
        return;
      }
      const active = args.find(URI.isUri) ?? EditorResourceAccessor.getCanonicalUri(editors.activeEditor,
        { supportSideBySide: SideBySideEditor.PRIMARY });
      const fileUri = (uri: URI | undefined) => {
        if (uri?.scheme === 'boxteam-file') return uri;
        if (uri?.scheme === gitComparisonScheme) {
          const source = gitComparisonSource(uri);
          return workspaceFileUri(source, source.path, source.repositoryRoot);
        }
        return undefined;
      };
      const files = resources.length ? resources.filter(({ entry, resourceGroup }) =>
        (resourceGroup.kind === 'staged' ? entry.staged : entry.unstaged) !== 'D').map(resource => resource.file)
        : [fileUri(active)].flatMap(uri => uri ? [uri] : []);
      const previous = getCodeEditor(editors.activeTextEditorControl);
      const selection = previous?.getSelection() ?? undefined;
      const previousUri = fileUri(previous?.getModel()?.uri);
      const preserveFocus = resources.some(resource => args.includes(resource));
      for (const file of new Map(files.map(uri => [uri.toString(), uri])).values()) {
        await editors.openEditor({ resource: file, options: { pinned: true, preserveFocus,
          selection: file.toString() === previousUri?.toString() ? selection : undefined } });
      }
    });
  }

  function selectedFile(accessor: ServicesAccessor, args: unknown[]) {
    const editors = accessor.get(IEditorService);
    const [change] = selectedResources(accessor, args, () => true);
    const file = change?.file ?? args.find(URI.isUri) ?? EditorResourceAccessor.getCanonicalUri(editors.activeEditor);
    if (file?.scheme !== 'boxteam-file') return;
    const providers = [...accessor.get(ISCMService).repositories].map(({ provider }) => provider)
      .filter((provider): provider is WorkspaceGitProvider => provider instanceof Provider);
    const provider = change?.resourceGroup.provider ?? gitProviderForUri(file, providers);
    if (provider) return { provider, file, change };
  }

  CommandsRegistry.registerCommand('git.openHEADFile', async (accessor, ...args: unknown[]) => {
    const selected = selectedFile(accessor, args);
    if (!selected) return;
    const { provider, file, change } = selected;
    const editors = accessor.get(IEditorService);
    const notifications = accessor.get(INotificationService);
    const name = file.path.split('/').at(-1)!;
    const original = provider.baseline(file, 'head', false);
    if (!original || change?.entry.staged === 'A' || change?.entry.untracked) {
      notifications.warn(translate('HEAD version of "{0}" is not available.', name));
      return;
    }
    await editors.openEditor({ resource: original, label: `${name} (HEAD)`,
      options: { pinned: args.includes(change) } });
  });
  CommandsRegistry.registerCommand('git.openMergeEditor', async (accessor, resource?: URI) => {
    const [conflict] = selectedResources(accessor, [resource], kind => kind === 'conflict');
    if (conflict) await conflict.openChange(false, true);
  });
  CommandsRegistry.registerCommand('git.compareWithWorkspace', async (accessor, context: unknown) => {
    const [resource] = selectedResources(accessor, [context], kind => kind === 'staged' || kind === 'unstaged');
    if (!resource?.gitComparisonUri) return;
    const { provider, kind } = resource.resourceGroup;
    if (!provider.linkedWorktree) return resource.openChange(false);
    const editors = accessor.get(IEditorService), files = accessor.get(IFileService);
    const main = (await readWorktrees(provider)).find(item => item.main);
    if (!main) throw new Error(t('workbench.git.ownerMismatch'));
    const mainRoot = workspaceFileUri(provider.owner, main.root_uri, resourceFileRootUri(main.root_uri)!);
    const path = gitRepositoryPath(gitComparisonSource(resource.gitComparisonUri));
    const original = URI.joinPath(mainRoot, ...path.split('/'));
    const modified = kind === 'staged' ? resource.multiDiffEditorModifiedUri : resource.file;
    if (!modified || !await files.exists(original)) return resource.openChange(false);
    await editors.openEditor({ original: { resource: original }, modified: { resource: modified },
      label: `${path.split('/').at(-1)} (${provider.name} ↔ ${main.name})`, options: { pinned: true } });
  });
  for (const action of ['rename', 'delete'] as const) {
    CommandsRegistry.registerCommand('git.' + action, async (accessor, ...args: unknown[]) => {
      const selected = selectedFile(accessor, args);
      if (!selected) return;
      const { provider, file, change } = selected;
      const commands = accessor.get(ICommandService), editors = accessor.get(IEditorService);
      const quick = accessor.get(IQuickInputService), notifications = accessor.get(INotificationService);
      const root = workspaceFileSource(provider.rootUri).path;
      const { path } = workspaceFileSource(file);
      const from = path.slice(root.length + 1).split('/').map(decodeURIComponent).join('/');
      if (!from || !path.startsWith(root + '/')) return;
      if (action === 'delete') {
        if (change) {
          notifications.info(gitText('Git: Delete can only be performed on committed files without uncommitted changes.'));
          return;
        }
        await provider.act({ action: 'remove_file', repository_paths: [from] });
        if (editors.activeEditor?.resource?.toString() === file.toString() && !editors.activeEditor.isDirty()) {
          await commands.executeCommand('workbench.action.closeActiveEditor');
        }
      } else {
        const to = (await quick.input({ value: from, valueSelection: [from.lastIndexOf('/') + 1, from.length] }))?.trim();
        if (!to || to === from) return;
        await provider.act({ action: 'move_file', repository_paths: [from, to] });
        if (editors.activeEditor?.resource?.toString() === file.toString()) await commands.executeCommand('workbench.action.closeActiveEditor');
        await editors.openEditor({ resource: URI.joinPath(provider.rootUri, to), options: { pinned: true } });
      }
    });
  }

  async function stageConflicts(resources: readonly WorkspaceGitResource[], dialogs: IDialogService, wholeGroup: boolean): Promise<boolean> {
    const byProvider = new Map<WorkspaceGitProvider, Set<string>>();
    for (const { resourceGroup: { provider }, entry } of resources) {
      const paths = byProvider.get(provider) ?? new Set<string>();
      paths.add(entry.repository_path);
      byProvider.set(provider, paths);
    }
    const selected = await Promise.all([...byProvider].map(async ([provider, paths]) => {
      const reply = await runLocalGitAction(provider.owner, { action: 'inspect_conflicts', repository_id: provider.repositoryId,
        repository_paths: [...paths] });
      if (!reply.conflict_options) throw new Error(t('workbench.git.selectionChanged'));
      return { provider, entries: reply.conflict_options.entries };
    }));
    const name = (path: string) => path.split('/').at(-1)!;
    const unresolved = selected.flatMap(({ entries }) =>
      entries.filter(entry => entry.needs_confirmation).map(entry => name(entry.path)));
    const prompt = (type: 'warning' | 'info') => async (message: string, _options: { modal: boolean }, ...labels: string[]) =>
      (await dialogs.prompt({ type, message, cancelButton: true, buttons: labels.map(label => ({ label, run: () => label })) })).result;
    const confirm = () => confirmUnresolvedStage(unresolved, prompt('warning'), translate);
    if (!wholeGroup && !await confirm()) return false;
    for (const { provider, entries } of selected) {
      for (const { path, revision, status } of entries.filter(({ status }) => status === 'UD' || status === 'DU')) {
        const choice = await chooseConflictDeletion(status, name(path), prompt('info'), translate);
        if (!choice) return false;
        await provider.act({ action: 'resolve_conflicts', repository_paths: [],
          conflict_resolution: { choices: [{ path, revision, delete: choice === 'delete' }] } });
      }
    }
    if (wholeGroup && !await confirm()) return false;
    for (const { provider, entries } of selected) {
      const choices = entries.filter(({ status }) => status !== 'UD' && status !== 'DU')
        .map(({ path, revision, needs_confirmation }) => ({ path, revision, confirm_unresolved: needs_confirmation }));
      if (choices.length) await provider.act({ action: 'resolve_conflicts', repository_paths: [], conflict_resolution: { choices } });
    }
    return true;
  }

  CommandsRegistry.registerCommand('git.stageAllMerge', async (accessor, context: unknown) => {
    const selected = withRepository(accessor, context);
    const resources = selected?.provider.groups.find(item => item.kind === 'conflict')?.resources;
    if (resources?.length) await stageConflicts(resources, accessor.get(IDialogService), true);
  });

  for (const [command, action] of [['stage', 'stage'], ['unstage', 'unstage'], ['stageFile', 'stage'], ['unstageFile', 'unstage']] as const) {
    CommandsRegistry.registerCommand('git.' + command, async (accessor, ...args: unknown[]) => {
      const dialogs = accessor.get(IDialogService);
      const staged = action === 'unstage';
      const candidates = (kind: GitResourceGroup['kind']) => staged ? kind === 'staged' : kind !== 'staged';
      const resources = selectedResources(accessor, args, candidates, true);
      const byProvider = new Map<WorkspaceGitProvider, Set<string>>();
      const conflicts = resources.filter(resource => resource.resourceGroup.kind === 'conflict');
      if (conflicts.length && !await stageConflicts(conflicts, dialogs, false)) return;
      for (const resource of resources) {
        const { kind, provider } = resource.resourceGroup;
        if (kind === 'conflict') continue;
        const selected = byProvider.get(provider) ?? new Set<string>();
        byProvider.set(provider, selected);
        for (const path of paths(resource, staged)) selected.add(path);
      }
      await Promise.all([...byProvider].map(([provider, repository_paths]) => provider.act({ action, repository_paths: [...repository_paths] })));
    });
  }

  for (const mode of ['clean', 'cleanAll', 'cleanAllTracked', 'cleanAllUntracked'] as const) {
    CommandsRegistry.registerCommand('git.' + mode, async (accessor, ...args: unknown[]) => {
      const dialog = accessor.get(IDialogService);
      const working = (kind: GitResourceGroup['kind']) => kind === 'unstaged' || kind === 'untracked';
      const resources = mode === 'clean' ? selectedResources(accessor, args, working)
        : withRepository(accessor, args[0])?.provider.groups
          .filter(group => group.kind === 'unstaged' || (mode === 'cleanAllUntracked' && group.kind === 'untracked'))
          .flatMap(group => group.resources).filter(resource =>
            mode === 'cleanAllUntracked' ? resource.entry.untracked : mode !== 'cleanAllTracked' || !resource.entry.untracked) ?? [];
      const unique = [...new Map(resources.map(resource => [
        JSON.stringify([resource.resourceGroup.provider.id, resource.entry.path]), resource,
      ])).values()];
      const selected = await confirmDiscard(unique.map(resource => ({ resource, resourceUri: resource.sourceUri.path,
        type: resource.entry.untracked ? 'untracked' : resource.entry.unstaged === 'D' ? 'deleted' : 'tracked',
      })), async (message, options, ...choices) => (await dialog.prompt({ type: 'warning', message, detail: options.detail,
        cancelButton: true, buttons: choices.map(label => ({ label, run: () => label })) })).result,
      (message, ...values) => gitText(message).replace(/\{(\d+)\}/g, (fragment, index) => String(values[Number(index)] ?? fragment)));
      const byRepository = new Map<WorkspaceGitProvider, { tracked: string[]; untracked: string[] }>();
      for (const { resource, type } of selected ?? []) {
        const provider = resource.resourceGroup.provider;
        const files = byRepository.get(provider) ?? { tracked: [], untracked: [] };
        files[type === 'untracked' ? 'untracked' : 'tracked'].push(resource.entry.repository_path);
        byRepository.set(provider, files);
      }
      for (const [provider, { tracked, untracked }] of byRepository) {
        await provider.act({ action: 'discard', repository_paths: tracked,
          discard_untracked: untracked.length ? { paths: untracked } : undefined });
      }
    });
  }

  const variants: typeof commitVariants = { 'git.commit': {}, ...commitVariants };
  CommandsRegistry.registerCommand('git.restoreCommitTemplate', async (accessor, context: unknown) => {
    const selected = withRepository(accessor, context);
    if (!selected) return;
    const draft = selected.input.value;
    const template = await readCommitTemplate(selected.provider);
    if (selected.input.value === draft) selected.input.setValue(template, false);
  });
  for (const [id, variant] of Object.entries(variants)) {
    CommandsRegistry.registerCommand(id, async (accessor, context: unknown, postCommitChoice?: string | null) => {
      const selected = withRepository(accessor, context);
      if (!selected) return;
      const { provider, input } = selected;
      const quick = accessor.get(IQuickInputService), dialogs = accessor.get(IDialogService);
      const notifications = accessor.get(INotificationService);
      const commands = accessor.get(ICommandService);
      const copies = accessor.get(IWorkingCopyService);
      const markers = accessor.get(IMarkerService);
      const providers = [...accessor.get(ISCMService).repositories].map(item => item.provider)
        .filter((candidate): candidate is WorkspaceGitProvider => candidate instanceof Provider);
      const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
      const draft = input.value;
      const editorMessage = !draft.trim() && config.get<boolean>('useEditorAsCommitInput');
      const head = await readHead(provider, editorMessage && !variant.amend);
      const originalBranch = head.branch ?? '';
      const integration = provider.integration.get();
      const postCommit = integration || !head.branch ? undefined
        : postCommitChoice === undefined ? provider.postCommitCommand() : postCommitChoice;
      const followUp = postCommit === 'git.push' || postCommit === 'git.sync'
        ? { id: postCommit, options: await readNetworkOptions(provider) } : undefined;
      if (followUp && followUp.options.branch !== head.branch) {
        throw new Error(t('workbench.git.selectionChanged'));
      }
      if (id === 'git.commit' && integration && (integration === 'rebase' || !draft.trim())) {
        await provider.act({ action: integration === 'merge' ? 'merge_continue' : 'rebase_continue',
          repository_paths: [], expected_branch: originalBranch });
        if (input.value === draft) input.setValue('', false);
        return;
      }
      const prompt = async (message: string, _options: { modal: boolean }, ...choices: string[]) =>
        (await dialogs.prompt({ type: 'warning', message, cancelButton: true,
          buttons: choices.map(label => ({ label, run: () => label })) })).result;
      if (variant.empty && !await confirmEmptyCommit(config, prompt, gitText)) return;
      if (variant.amend && !head.commit) throw new Error(t('workbench.git.amendMissingHead'));
      const savePolicy = config.get<'always' | 'staged' | 'never'>('promptToSaveFilesBeforeCommit');
      if (!variant.empty && savePolicy !== 'never') {
        const stagedPaths = new Map(provider.groups.find(group => group.kind === 'staged')?.resources
          .map(row => [row.sourceUri.toString(), row.entry.repository_path]));
        const pending = copies.dirtyWorkingCopies.filter(copy => {
          if (copy.resource.scheme !== provider.rootUri.scheme) return false;
          if (savePolicy === 'staged' || stagedPaths.size) return stagedPaths.has(copy.resource.toString());
          return gitProviderForUri(copy.resource, providers) === provider;
        });
        if (pending.length) {
          const confirm = gitText(pending.length === 1
            ? 'The following file has unsaved changes which won\'t be included in the commit if you proceed: {0}.\n\nWould you like to save it before committing?'
            : 'There are {0} unsaved files.\n\nWould you like to save them before committing?')
            .replace('{0}', pending.length === 1 ? basename(pending[0].resource) : String(pending.length));
          const save = gitText('Save All & Commit Changes'), commit = gitText('Commit Changes');
          const choice = await prompt(confirm, { modal: true }, save, commit);
          if (choice !== save && choice !== commit) return;
          if (choice === save) {
            if (!(await Promise.all(pending.map(copy => copy.save()))).every(Boolean)) return;
            const paths = pending.flatMap(copy => stagedPaths.get(copy.resource.toString()) ?? []);
            if (paths.length) await provider.act({ action: 'stage', repository_paths: paths, expected_branch: originalBranch });
            await provider.refresh();
          }
        }
      }
      const stagedRows = provider.groups.find(group => group.kind === 'staged')?.resources ?? [];
      const staged = stagedRows.length;
      const working = provider.groups.filter(group => group.kind === 'unstaged' || group.kind === 'untracked')
        .flatMap(group => group.resources);
      let mode: WorkspaceGitLocalActionRequest['commit_mode'] = 'index';
      if (variant.all === true) {
        mode = config.get('smartCommitChanges') === 'tracked' || config.get('untrackedChanges') !== 'mixed' ? 'tracked' : 'all';
      } else if (variant.all === undefined && !variant.amend && !variant.empty && !staged && working.length) {
        mode = await smartCommitMode(config, !staged, !working.length, prompt, gitText);
        if (!mode) return;
      }
      let allowEmpty = variant.empty === true;
      if (!allowEmpty && !variant.amend && !integration && !staged && !working.some(row =>
        mode === 'all' || (mode === 'tracked' && !row.entry.untracked))) {
        allowEmpty = await new Promise<boolean>(resolve => notifications.prompt(Severity.Info, gitText('There are no changes to commit.'),
          [{ label: gitText('Create Empty Commit'), run: () => resolve(true) }], { onCancel: () => resolve(false) }));
        if (!allowEmpty) return;
      }
      if (variant.noVerify && !await confirmNoVerifyCommit(config, prompt, message => notifications.error(message), gitText)) return;
      if (config.get<boolean>('diagnosticsCommitHook.enabled')) {
        const rows = staged ? stagedRows : working.filter(row => mode !== 'tracked' || !row.entry.untracked);
        const levels = config.get<Record<string, string>>('diagnosticsCommitHook.sources');
        const severity = { [MarkerSeverity.Error]: 0, [MarkerSeverity.Warning]: 1, [MarkerSeverity.Info]: 2, [MarkerSeverity.Hint]: 3 };
        if (!await confirmCommitDiagnostics(rows.map(row => row.file), levels,
          resource => markers.read({ resource }).map(marker => ({ source: marker.source, severity: severity[marker.severity] })),
          basename, prompt, () => { void commands.executeCommand('workbench.panel.markers.view.focus'); }, translate)) return;
      }
      const newBranch = await chooseProtectedCommitBranch(config, gitProtectedBranch(config.get('branchProtection'), head.branch ?? undefined),
        prompt, async () => promptBranch(quick, config, (await provider.branches()).names), translate);
      if (newBranch === undefined) return;
      let patch = '';
      if (editorMessage && config.get<boolean>('verboseCommit')) {
        const query = new URLSearchParams({ repository_id: provider.repositoryId, mode, expected_head: head.commit ?? '',
          amend: String(variant.amend === true) });
        patch = await gateway.request<string>('/api/v1/workspace/git/commit-patch?' + query, {}, workspaceRequestKey(provider.owner));
      }
      const message = draft.trim() ? draft : editorMessage
        ? await getWorkbenchContribution<GitCommitEditor>(GitCommitEditor.ID).readMessage(provider.id,
          (variant.amend ? head.message : head.commit_template) ?? '', variant.amend === true, patch)
        : variant.amend ? undefined : await quick.input({
          placeHolder: head.branch ? gitText('Message (commit on "{0}")').replace('{0}', head.branch) : gitText('Commit message'),
          prompt: gitText('Please provide a commit message'), ignoreFocusLost: true,
        });
      if ((editorMessage || !variant.amend) && !message?.trim()) return;
      let expected_branch = originalBranch;
      let networkOptions = followUp?.options;
      if (newBranch) {
        await provider.act({ action: 'create_branch', repository_paths: [], branch: newBranch, expected_branch: originalBranch,
          ref: head.commit ? { id: 'HEAD', revision: head.commit } : undefined });
        expected_branch = newBranch;
        if (followUp) {
          networkOptions = await readNetworkOptions(provider);
          if (networkOptions.branch !== newBranch) throw new Error(t('workbench.git.selectionChanged'));
        }
      }
      const options = { amend: variant.amend, allow_empty: allowEmpty, no_verify: variant.noVerify, editor_message: editorMessage,
        signoff: variant.signoff || config.get<boolean>('alwaysSignOff'), sign: config.get<boolean>('enableCommitSigning'),
        require_user_config: config.get<boolean>('requireGitUserConfig') !== false };
      if (postCommitChoice !== undefined && (postCommitChoice === null || followUp) && config.get<boolean>('rememberPostCommitCommand')) {
        provider.rememberPostCommit(postCommitChoice);
      }
      try {
        await provider.act({ action: 'commit', message, repository_paths: [], commit_mode: mode, expected_branch,
          expected_head: editorMessage ? head.commit ?? '' : variant.amend ? head.commit ?? undefined : undefined,
          commit_options: options });
      } catch (error) {
        if (editorMessage && message && input.value === draft) input.setValue(message, false);
        throw error;
      }
      if (input.value === draft) input.setValue(provider.commitTemplate.get(), false);
      if (followUp && networkOptions) {
        await commands.executeCommand(followUp.id, provider, networkOptions);
      }
    });
  }

  for (const action of ['merge', 'rebase'] as const) {
    const integrate = async (accessor: ServicesAccessor, context: unknown, artifact?: GitArtifact) => {
      const provider = withRepository(accessor, context)?.provider;
      if (!provider) return;
      if (artifact) {
        const ref = refTarget(artifact.ref);
        if (!ref) return;
        const { branch } = await readHead(provider);
        await provider.act({ action, repository_paths: [], expected_branch: branch ?? '', ref });
        return;
      }
      const quick = accessor.get(IQuickInputService);
      const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
      const merge = action === 'merge';
      const state = readRefs(provider, config.get<boolean>('showReferenceDetails') === true);
      const items = state.then(value => refPicks(value.refs.filter(ref => ref.revision), {
        kinds: merge ? ['local', 'remote', 'tags'] : ['local', 'remote'],
        omitCurrent: currentBranch(value), omitUpstream: value.upstream,
        rebaseUpstream: merge ? undefined : value.upstream, branchRows: true,
      }, config));
      const picked = await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef }>(items, { sortByLabel: false,
        placeHolder: gitText(merge ? 'Select a branch or tag to merge from' : 'Select a branch to rebase onto') });
      if (picked?.ref?.revision) await provider.act({ action, repository_paths: [], expected_branch: currentBranch(await state) ?? '',
        ref: { id: picked.ref.id, revision: picked.ref.revision } });
    };
    CommandsRegistry.registerCommand('git.' + action, integrate);
    CommandsRegistry.registerCommand('git.repositories.' + action, integrate);
    CommandsRegistry.registerCommand('git.' + action + 'Abort', async (accessor, context: unknown) => {
      const provider = withRepository(accessor, context)?.provider;
      if (!provider) return;
      const notifications = accessor.get(INotificationService);
      if (action === 'rebase' && provider.integration.get() !== action) {
        notifications.info(gitText('No rebase in progress.'));
        return;
      }
      const { current } = await provider.branches();
      await provider.act({ action: action === 'merge' ? 'merge_abort' : 'rebase_abort',
        expected_branch: current ?? '', repository_paths: [] });
    });
  }

  for (const id of ['git.cherryPick', 'git.graph.cherryPick'] as const) {
    CommandsRegistry.registerCommand(id, async (accessor, context: unknown, item?: ISCMHistoryItem) => {
      const provider = withRepository(accessor, context)?.provider;
      if (!provider) return;
      const quick = accessor.get(IQuickInputService);
      const { current } = await provider.branches();
      const commit = id === 'git.graph.cherryPick' ? item?.id : await quick.input({
        placeHolder: gitText('Commit Hash'), prompt: gitText('Please provide the commit hash'), ignoreFocusLost: true,
      });
      if (commit?.trim()) await provider.act({ action: 'cherry_pick', commit_id: commit.trim(),
        expected_branch: current ?? '', repository_paths: [] });
    });
  }
  CommandsRegistry.registerCommand('git.cherryPickAbort', async (accessor, context: unknown) => {
    const provider = withRepository(accessor, context)?.provider;
    if (!provider) return;
    const { current } = await provider.branches();
    await provider.act({ action: 'cherry_pick_abort', expected_branch: current ?? '', repository_paths: [] });
  });
  for (const [id, field] of [['git.copyCommitId', 'id'], ['git.copyCommitMessage', 'message']] as const) {
    CommandsRegistry.registerCommand(id, (accessor, context: unknown, item?: ISCMHistoryItem) => {
      if (item && withRepository(accessor, context)) return accessor.get(IClipboardService).writeText(item[field]);
    });
  }

  for (const id of ['git.graph.checkout', 'git.graph.checkoutDetached'] as const) {
    CommandsRegistry.registerCommand(id, async (accessor, context: unknown, item?: ISCMHistoryItem, refId?: string) => {
      const provider = withRepository(accessor, context)?.provider;
      if (!provider || !item) return;
      const detached = id === 'git.graph.checkoutDetached';
      const reference = item.references?.find(ref => ref.id === refId);
      const target = detached ? { commit_id: item.id, detached } : reference?.revision
        ? { ref: { id: reference.id, revision: reference.revision } } : undefined;
      if (!target) return;
      const { branch } = await readHead(provider);
      await provider.act({ action: 'checkout', expected_branch: branch ?? '', repository_paths: [], ...target });
    });
  }

  for (const id of ['git.graph.compareRef', 'git.graph.compareWithRemote', 'git.graph.compareWithMergeBase',
    'git.repositories.compareRef'] as const) {
    CommandsRegistry.registerCommand(id, async (accessor, context: unknown, item?: ISCMHistoryItem | GitArtifact) => {
      const provider = withRepository(accessor, context)?.provider;
      if (!provider || !item) return;
      const revision = 'parentIds' in item ? item.id : item.ref?.revision;
      const target = 'parentIds' in item ? item.displayId ?? item.id : item.name;
      if (!revision) return;
      const quick = accessor.get(IQuickInputService);
      const notifications = accessor.get(INotificationService);
      const commands = accessor.get(ICommandService);
      let base: { name: string; revision?: string } | undefined;
      if (id === 'git.graph.compareWithRemote') {
        base = provider.history.historyItemRemoteRef.get();
      } else if (id === 'git.graph.compareWithMergeBase') {
        base = provider.history.historyItemBaseRef.get();
      } else {
        const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
        const picks = readRefs(provider, config.get<boolean>('showReferenceDetails') === true).then(({ refs }) =>
          refPicks(refs.filter(ref => ref.revision), { kinds: ['local', 'remote', 'tags'] }, config));
        const selected = await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef }>(picks,
          { sortByLabel: false, placeHolder: gitText('Select a reference to compare with') });
        base = selected?.ref ? { name: selected.ref.name, revision: selected.ref.revision ?? undefined } : undefined;
      }
      if (!base?.revision) return;
      try {
        const resources = await provider.history.provideHistoryItemChanges(revision, base.revision);
        if (!resources.length) {
          notifications.info(translate('There are no changes between "{0}" and "{1}".', base.name, target));
          return;
        }
        const multiDiffSourceUri = URI.from({ scheme: 'git-ref-compare', authority: provider.owner.gatewayId,
          path: `/${provider.owner.workspaceId}/${provider.repositoryId}/${base.revision}..${revision}` });
        await commands.executeCommand('_workbench.openMultiDiffEditor', {
          multiDiffSourceUri, title: `${base.name} ↔ ${target}`, resources,
        });
      } catch (error) {
        notifications.error(translate('Failed to open changes between "{0}" and "{1}": {2}', base.name, target, String(error)));
      }
    });
  }

  CommandsRegistry.registerCommand('git.undoCommit', async (accessor, context: unknown) => {
    const selected = withRepository(accessor, context);
    if (!selected) return;
    const { provider, input } = selected;
    const dialogs = accessor.get(IDialogService);
    const notifications = accessor.get(INotificationService);
    const draft = input.value;
    const head = await readHead(provider);
    if (!head.commit) {
      notifications.warn(gitText("Can't undo because HEAD doesn't point to any commit."));
      return;
    }
    if (!await confirmUndoCommit(head, async (message, _options, ...choices) => (await dialogs.prompt({
      type: 'warning', message, cancelButton: true, buttons: choices.map(label => ({ label, run: () => label })),
    })).result, gitText)) return;
    await provider.act({ action: 'undo_commit', repository_paths: [], expected_head: head.commit, expected_branch: head.branch ?? '' });
    if (input.value === draft) input.setValue(head.message ?? '', false);
  });

  for (const id of ['git.branch', 'git.branchFrom', 'git.checkout', 'git.checkoutDetached'] as const) {
    CommandsRegistry.registerCommand(id, async (accessor, context: unknown, item?: ISCMHistoryItem) => {
      const selected = withRepository(accessor, context);
      if (!selected) return;
      const quick = accessor.get(IQuickInputService), commands = accessor.get(ICommandService);
      const { provider } = selected;
      const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
      if (id === 'git.branch') {
        const { names, current } = await provider.branches();
        const branch = await promptBranch(quick, config, names);
        if (branch) await provider.act({ action: 'create_branch', branch, expected_branch: current ?? '', repository_paths: [],
          commit_id: item?.id });
        return;
      }
      const from = id === 'git.branchFrom', detached = id === 'git.checkoutDetached';
      const kinds = from ? ['local', 'remote', 'tags'] : gitCheckoutTypes(config.get('checkoutType'), detached);
      const state = readRefs(provider, config.get<boolean>('showReferenceDetails') === true);
      const picked = await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef; action?: string }>(state.then(value => {
        const refs = refPicks(value.refs.filter(ref => ref.revision), { kinds, branchRows: !from }, config);
        if (from && value.head?.revision) refs.unshift({ label: 'HEAD',
          description: value.head.revision.slice(0, config.get<number>('commitShortHashLength') ?? 7),
          detail: undefined, ref: { ...value.head, id: 'HEAD' } });
        return id === 'git.checkout' ? [...gitCheckoutActions(translate), ...refs] : refs;
      }), { sortByLabel: false, placeHolder: gitText(from ? 'Select a ref to create the branch from'
        : detached ? 'Select a branch to checkout in detached mode' : 'Select a branch or tag to checkout') });
      if (picked?.action) return commands.executeCommand('git.' + picked.action, provider);
      const ref = refTarget(picked?.ref);
      if (!ref) return;
      const value = await state;
      const expected_branch = currentBranch(value) ?? '';
      if (from) {
        const branch = await promptBranch(quick, config, value.refs.filter(r => r.id.startsWith('refs/heads/')).map(r => r.name));
        if (branch) await provider.act({ action: 'create_branch', branch, ref, expected_branch, repository_paths: [] });
      } else if (detached || ref.id !== value.head?.id) {
        await provider.act({ action: 'checkout', ref, detached, expected_branch, repository_paths: [] });
      }
    });
  }
  for (const command of ['checkout', 'checkoutDetached', 'createFrom'] as const) {
    CommandsRegistry.registerCommand('git.repositories.' + command, async (accessor, context: unknown, artifact?: GitArtifact) => {
      const provider = withRepository(accessor, context)?.provider;
      const ref = refTarget(artifact?.ref);
      if (!provider || !ref) return;
      const quick = accessor.get(IQuickInputService);
      const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
      if (command === 'createFrom') {
        const { names, current } = await provider.branches();
        const branch = await promptBranch(quick, config, names);
        if (branch) await provider.act({ action: 'create_branch', branch, ref, expected_branch: current ?? '', repository_paths: [] });
        return;
      }
      const { branch } = await readHead(provider);
      const detached = command === 'checkoutDetached';
      if (!detached && ref.id === 'refs/heads/' + branch) return;
      await provider.act({ action: 'checkout', ref, detached, expected_branch: branch ?? '', repository_paths: [] });
    });
  }

  CommandsRegistry.registerCommand('git.renameBranch', async (accessor, context: unknown) => {
    const provider = withRepository(accessor, context)?.provider;
    if (!provider) return;
    const quick = accessor.get(IQuickInputService);
    const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
    const { names, current } = await provider.branches();
    const branch = await promptBranch(quick, config, names.filter(name => name !== current), current ?? undefined);
    if (branch && branch !== current) {
      await provider.act({ action: 'rename_branch', branch, expected_branch: current ?? '', repository_paths: [] });
    }
  });

  CommandsRegistry.registerCommand('git.createTag', async (accessor, context: unknown, item?: ISCMHistoryItem) => {
    const provider = withRepository(accessor, context)?.provider;
    if (!provider) return;
    const quick = accessor.get(IQuickInputService);
    const commit = item ? undefined : (await readHead(provider)).commit;
    const target = item ? { commit_id: item.id } : commit ? { ref: { id: 'HEAD', revision: commit } } : undefined;
    if (!target) throw new Error(t('workbench.git.tagMissingHead'));
    const name = await quick.input({ placeHolder: gitText('Tag name'),
      prompt: gitText('Please provide a tag name'), ignoreFocusLost: true });
    if (!name) return;
    const message = await quick.input({ placeHolder: gitText('Message'),
      prompt: gitText('Please provide a message to annotate the tag'), ignoreFocusLost: true });
    await provider.act({ action: 'create_tag', repository_paths: [], tag: sanitizeTagName(name), message, ...target });
  });

  CommandsRegistry.registerCommand('git.graph.deleteTag', async (accessor, context: unknown, item?: ISCMHistoryItem, refId?: string) => {
    const provider = withRepository(accessor, context)?.provider;
    const selected: WorkspaceGitHistoryItemRef | undefined = item?.references?.find(ref => ref.id === refId);
    if (provider && selected?.tagObject) await provider.act({ action: 'delete_tag', repository_paths: [],
      ref: { id: selected.id, revision: selected.tagObject } });
  });

  CommandsRegistry.registerCommand('git.deleteTag', async (accessor, context: unknown) => {
    const provider = withRepository(accessor, context)?.provider;
    if (!provider) return;
    const quick = accessor.get(IQuickInputService);
    const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
    const refs = readRefs(provider, config.get<boolean>('showReferenceDetails') === true).then(({ refs }) => {
      const tags = refPicks(refs, { kinds: ['tags'], noSeparators: true }, config);
      return tags.length ? tags : [{ label: gitText('$(info) This repository has no tags.') }];
    });
    const picked = await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef }>(refs, {
      sortByLabel: false, placeHolder: gitText('Select a tag to delete'),
    });
    const selected = picked?.ref;
    if (selected?.tag_object) await provider.act({ action: 'delete_tag', repository_paths: [],
      ref: { id: selected.id, revision: selected.tag_object } });
  });

  const deleteBranch = async (provider: WorkspaceGitProvider, dialogs: IDialogService, current: string | undefined,
    ref: { id: string; revision: string }) => {
    const request = { repository_id: provider.repositoryId, repository_paths: [], expected_branch: current ?? '', ref };
    const result = await provider.withOperation(() => runLocalGitAction(provider.owner, { ...request, action: 'delete_branch' }));
    if (result.outcome !== 'confirmation_required') return;
    const branch = ref.id.slice('refs/heads/'.length);
    const confirmed = await dialogs.confirm({ type: 'warning',
      message: translate('The branch "{0}" is not fully merged. Delete anyway?', branch),
      primaryButton: gitText('Delete Branch') });
    if (confirmed.confirmed) await provider.act({ ...request, action: 'force_delete_branch' });
  };

  for (const kind of ['Branch', 'Tag'] as const) {
    CommandsRegistry.registerCommand('git.repositories.delete' + kind, async (accessor, context: unknown, artifact?: GitArtifact) => {
      const provider = withRepository(accessor, context)?.provider;
      const selected = artifact?.ref;
      const revision = kind === 'Branch' ? selected?.revision : selected?.tag_object;
      if (!provider || !selected || !revision) return;
      const dialogs = accessor.get(IDialogService);
      const notifications = accessor.get(INotificationService);
      const { branch } = await readHead(provider);
      if (kind === 'Branch' && selected.id === 'refs/heads/' + branch) {
        notifications.info(gitText('The active branch cannot be deleted.'));
        return;
      }
      const { confirmed } = await dialogs.confirm({ type: 'warning', primaryButton: gitText(kind === 'Branch' ? 'Delete Branch' : 'Delete Tag'),
        message: translate(kind === 'Branch'
          ? 'Are you sure you want to delete branch "{0}"? This action will permanently remove the branch reference from the repository.'
          : 'Are you sure you want to delete tag "{0}"? This action will permanently remove the tag reference from the repository.', selected.name) });
      if (!confirmed) return;
      const ref = { id: selected.id, revision };
      if (kind === 'Branch') await deleteBranch(provider, dialogs, branch ?? undefined, ref);
      else await provider.act({ action: 'delete_tag', repository_paths: [], ref });
    });
  }

  CommandsRegistry.registerCommand('git.deleteBranch', async (accessor, context: unknown) => {
    const provider = withRepository(accessor, context)?.provider;
    if (!provider) return;
    const quick = accessor.get(IQuickInputService), dialogs = accessor.get(IDialogService);
    const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
    const state = await readRefs(provider, config.get<boolean>('showReferenceDetails') === true);
    const current = currentBranch(state);
    const items = refPicks(state.refs, { kinds: ['local'], omitCurrent: current, branchRows: true }, config);
    const picked = await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef }>(items, {
      sortByLabel: false, placeHolder: gitText('Select a branch to delete'),
    });
    const ref = refTarget(picked?.ref);
    if (ref) await deleteBranch(provider, dialogs, current, ref);
  });

  CommandsRegistry.registerCommand('git.graph.deleteBranch', async (accessor, context: unknown, item?: ISCMHistoryItem, refId?: string) => {
    const provider = withRepository(accessor, context)?.provider;
    const ref = item?.references?.find(ref => ref.id === refId);
    if (!provider || !ref?.revision) return;
    if (ref.id.startsWith('refs/remotes/')) {
      return accessor.get(ICommandService).executeCommand('git.deleteRemoteBranch', provider, { id: ref.id, revision: ref.revision });
    }
    if (!ref.id.startsWith('refs/heads/')) return;
    const dialogs = accessor.get(IDialogService), notifications = accessor.get(INotificationService);
    const { branch } = await readHead(provider);
    if (ref.id === 'refs/heads/' + branch) {
      notifications.info(gitText('The active branch cannot be deleted.'));
      return;
    }
    await deleteBranch(provider, dialogs, branch ?? undefined, { id: ref.id, revision: ref.revision });
  });
}
