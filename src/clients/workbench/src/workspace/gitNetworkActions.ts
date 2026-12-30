import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IDialogService, IFileDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { INotificationService, Severity } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IProgressService, ProgressLocation } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { fromNow } from '../../upstream/src/vs/base/common/date.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { ISCMService, ISCMViewService, VIEW_PANE_ID, type ISCMRepository } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { confirmForcePush, confirmSync, gitRefPicks, sanitizeRemoteName } from '../../upstream/extensions/git/src/commands.js';
import { choosePostCloneAction, PostCloneAction } from '../../upstream/extensions/git/src/cloneManager.js';
import { gitCloneFolder } from '../../upstream/extensions/git/src/git.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { getWorkspaceFileRoots, resolveWorkspaceFileReferences } from '../../../web/src/api/workspaceFilesystem.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import type { WorkspaceGitCloneRequest, WorkspaceGitHistoryRef, WorkspaceGitNetworkDTO, WorkspaceGitNetworkOptionsDTO, WorkspaceGitNetworkRequest, WorkspaceGitNetworkStartedDTO, WorkspaceGitRemoteTagsDTO, WorkspaceGitSelectedRef } from '@backyard/protocol/json/workspace/v2/public';
import { IWorkspaceBrowser } from './browseWorkspace.js';
import { workspaceFileSource, workspaceFileUri } from './workspaceFiles.js';
import { gateway, GatewayRequestError } from './agentApi.js';
import { gitConfiguration, readNetworkOptions, readRefs } from './gitLocalActions.js';
import type { WorkspaceGitProvider } from './sourceControl.js';
import { observeGitOperation } from './gitOutput.js';
import { openGitWindow } from './gitWindow.js';

export function registerNetworkGitCommands(
  Provider: typeof WorkspaceGitProvider,
  resolve: (context: unknown, scm: ISCMService, view: ISCMViewService) => ISCMRepository | undefined,
  gitText: (message: string) => string,
): void {
  const translate = (message: string, ...values: (string | number)[]) =>
    gitText(message).replace(/\{(\d+)\}/g, (_, index: string) => String(values[Number(index)] ?? ''));
  CommandsRegistry.registerCommand('git.deleteRemoteBranch', async (accessor, context: unknown,
    selected?: Pick<WorkspaceGitHistoryRef, 'id' | 'revision'>) => {
    const provider = resolve(context, accessor.get(ISCMService), accessor.get(ISCMViewService))?.provider;
    if (!(provider instanceof Provider)) return;
    const quick = accessor.get(IQuickInputService), configuration = accessor.get(IConfigurationService);
    const progress = accessor.get(IProgressService), notifications = accessor.get(INotificationService);
    const config = gitConfiguration(configuration, provider.rootUri);
    const options = await readNetworkOptions(provider);
    if (!selected) {
      const refs = await readRefs(provider, config.get<boolean>('showReferenceDetails') === true);
      const choices = gitRefPicks(refs.refs, { kinds: ['remote'], omitUpstream: refs.upstream, branchRows: 'all' },
        config.get<number>('commitShortHashLength') ?? 7, translate, fromNow);
      selected = (await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef }>(choices, {
        placeHolder: gitText('Select a remote branch to delete'), sortByLabel: false,
      }))?.ref;
    }
    if (!selected?.revision || !selected.id.startsWith('refs/remotes/')) return;
    const expected_destination_commit = selected.revision;
    const tracking = selected.id.slice('refs/remotes/'.length);
    const remote = Object.keys(options.remote_revisions).filter(name => tracking.startsWith(name + '/'))
      .sort((a, b) => b.length - a.length)[0];
    if (!remote) throw new Error(gitText('Your repository has no remotes.'));
    const destination_ref = 'refs/heads/' + tracking.slice(remote.length + 1);
    if (options.upstream_remote === remote && options.upstream_ref === destination_ref) {
      notifications.info(gitText('The remote branch of the active branch cannot be deleted.'));
      return;
    }
    return provider.withOperation(() => executeNetworkAction(provider.owner, {
      action: 'delete_remote_branch', repository_id: provider.repositoryId, remote,
      expected_remote_revision: options.remote_revisions[remote], destination_ref,
      expected_destination_commit, fetch_all: false, prune: false, rebase: false, confirmed_conflicting_tags: [],
    }, progress, notifications, gitText('Delete Branch')));
  });
  CommandsRegistry.registerCommand('git.deleteRemoteTag', async (accessor, context: unknown) => {
    const provider = resolve(context, accessor.get(ISCMService), accessor.get(ISCMViewService))?.provider;
    if (!(provider instanceof Provider)) return;
    const quick = accessor.get(IQuickInputService), notifications = accessor.get(INotificationService);
    const config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
    const progress = accessor.get(IProgressService);
    const { remote_revisions, repository_id } = await readNetworkOptions(provider);
    const remotes = Object.keys(remote_revisions);
    if (!remotes.length) {
      notifications.error(gitText('Your repository has no remotes configured to push to.'));
      return;
    }
    const remote = remotes.length === 1 ? remotes[0] : (await quick.pick(
      remotes.map(name => ({ label: '$(cloud) ' + name, name })),
      { placeHolder: gitText('Select a remote to delete a tag from') }))?.name;
    if (!remote) return;
    const expected_remote_revision = remote_revisions[remote];
    const query = new URLSearchParams({ repository_id, remote, remote_revision: expected_remote_revision });
    const choices = gateway.request<WorkspaceGitRemoteTagsDTO>('/api/v1/workspace/git/remote-tags?' + query,
      {}, workspaceRequestKey(provider.owner)).then(result => {
      if (result.workspace_id !== provider.owner.workspaceId || result.repository_id !== repository_id || result.remote !== remote) {
        throw new Error(t('workbench.git.ownerMismatch'));
      }
      const short = config.get<number>('commitShortHashLength') ?? 7;
      return result.tags.length ? result.tags.map(tag => ({ tag, label: '$(tag) ' + tag.id.slice('refs/tags/'.length),
        description: translate('Remote tag at {0}', tag.revision.slice(0, short)) }))
        : [{ label: translate('$(info) Remote "{0}" has no tags.', remote) }];
    });
    const picked = await quick.pick<{ label: string; tag?: WorkspaceGitSelectedRef }>(choices,
      { placeHolder: gitText('Select a remote tag to delete') });
    if (!picked?.tag) return;
    return provider.withOperation(() => executeNetworkAction(provider.owner, {
      action: 'delete_remote_tag', repository_id, remote, expected_remote_revision, remote_tag: picked.tag,
      fetch_all: false, prune: false, rebase: false, confirmed_conflicting_tags: [],
    }, progress, notifications, gitText('Delete Tag')));
  });
  const variants = {
    fetch: 'fetch', fetchAll: 'fetch', fetchPrune: 'fetch', fetchRef: 'fetch', pull: 'pull', pullRef: 'pull', pullRebase: 'pull', pullFrom: 'pull',
    push: 'push', pushRef: 'push', pushForce: 'push', pushTo: 'push', pushToForce: 'push', pushTags: 'push', pushWithTags: 'push',
    pushWithTagsForce: 'push', sync: 'sync', syncRebase: 'sync', publish: 'publish',
    addRemote: 'add_remote', removeRemote: 'remove_remote',
  } as const;
  for (const [id, command] of Object.entries(variants)) {
    CommandsRegistry.registerCommand('git.' + id, async (accessor, context: unknown, input?: WorkspaceGitNetworkOptionsDTO | string) => {
      const afterCommit = typeof input === 'object' ? input : undefined;
      // 提交后的同步仍使用触发提交的仓库，不受提交期间视图切换影响。
      const provider = afterCommit && context instanceof Provider ? context
        : resolve(context, accessor.get(ISCMService), accessor.get(ISCMViewService))?.provider;
      if (!(provider instanceof Provider)) return;
      const dialogs = accessor.get(IDialogService), quick = accessor.get(IQuickInputService);
      const progress = accessor.get(IProgressService), notifications = accessor.get(INotificationService);
      const storage = accessor.get(IStorageService), config = gitConfiguration(accessor.get(IConfigurationService), provider.rootUri);
      const repository_id = provider.repositoryId;
      const options = afterCommit ?? await readNetworkOptions(provider);
      if (afterCommit && (afterCommit.workspace_id !== provider.owner.workspaceId || afterCommit.repository_id !== repository_id)) {
        throw new Error(t('workbench.git.ownerMismatch'));
      }
      const remoteNames = Object.keys(options.remote_revisions);
      const execute = (payload: WorkspaceGitNetworkRequest, title?: string) =>
        provider.withOperation(() => {
          const isSync = payload.action === 'sync';
          const canCancel = !isSync || config.get<boolean>('supportCancellation') === true;
          const progressTitle = isSync ? gitText('Syncing. Cancelling may cause serious damages to the repository') : title ?? ('Git: ' + payload.action);
          return executeNetworkAction(provider.owner, payload, progress, notifications, progressTitle, canCancel);
        },
          ['pull', 'push', 'publish', 'sync'].includes(payload.action) ? 'sync' : 'other');
      const addRemote = async () => {
        const source = (await quick.input({ placeHolder: gitText('Provide repository URL'),
          prompt: gitText('Add remote from URL'), ignoreFocusLost: true }))?.trim();
        if (!source) return undefined;
        const input = await quick.input({ placeHolder: gitText('Remote name'),
          prompt: gitText('Please provide a remote name'), ignoreFocusLost: true,
          validateInput: async value => {
            const name = sanitizeRemoteName(value);
            if (!name) return gitText('Remote name format invalid');
            if (remoteNames.includes(name)) return translate('Remote "{0}" already exists.', name);
            return undefined;
          },
        });
        const remote = sanitizeRemoteName(input ?? '');
        if (!remote) return undefined;
        const result = await execute({ action: 'add_remote', remote, remote_source: source, repository_id,
          fetch_all: false, prune: false, rebase: false, confirmed_conflicting_tags: [] }, gitText('Add Remote'));
        return result ? remote : undefined;
      };
      if (id === 'addRemote') return addRemote();
      if (id === 'removeRemote') {
        if (!remoteNames.length) { notifications.error(gitText('Your repository has no remotes.')); return; }
        const picked = await quick.pick(remoteNames.map(remote => ({ remote, label: '$(cloud) ' + remote })),
          { placeHolder: gitText('Pick a remote to remove') });
        if (picked) await execute({ action: 'remove_remote', remote: picked.remote, repository_id,
          expected_remote_revision: options.remote_revisions[picked.remote], fetch_all: false, prune: false, rebase: false,
          confirmed_conflicting_tags: [] },
        gitText('Remove Remote'));
        return;
      }
      const prompt = async (message: string, _options: { modal: boolean }, ...labels: string[]) =>
        (await dialogs.prompt({ type: 'warning', message, cancelButton: true,
          buttons: labels.map(label => ({ label, run: () => label })) })).result;
      const force = id.endsWith('Force');
      const forceMode = force ? await confirmForcePush(config, prompt, message => notifications.error(message), translate) : undefined;
      if (force && !forceMode) return;
      let action: WorkspaceGitNetworkRequest['action'] = command;
      const tags = id === 'pushTags' ? 'all' : id.startsWith('pushWithTags')
        || command === 'sync' && config.get<boolean>('followTagsWhenSync') ? 'follow' : undefined;
      const pushTo = id === 'pushTo' || id === 'pushToForce';
      if (command !== 'fetch' && tags !== 'all' && !options.branch) {
        notifications.warn(gitText('Please check out a branch to push to a remote.'));
        return;
      }
      if (!options.upstream_ref && ((command === 'push' && !pushTo && !tags) || command === 'sync')) {
        if (storage.getBoolean('git.confirmBranchPublish', StorageScope.PROFILE, true)) {
          const yes = gitText('OK'), never = gitText("OK, Don't Ask Again");
          const picked = await prompt(translate('The branch "{0}" has no remote branch. Would you like to publish this branch?', options.branch!),
            { modal: true }, yes, never);
          if (picked !== yes && picked !== never) return;
          if (picked === never) storage.store('git.confirmBranchPublish', false, StorageScope.PROFILE, StorageTarget.USER);
        }
        action = 'publish';
      }
      if (!remoteNames.length && !options.upstream_remote) {
        if (action === 'push' || action === 'publish') {
          const label = gitText('Add Remote');
          if (await prompt(gitText('Your repository has no remotes configured to push to.'), { modal: true }, label) === label) {
            await addRemote();
          }
          return;
        }
        notifications.warn(gitText(action === 'fetch' ? 'This repository has no remotes configured to fetch from.'
          : action === 'pull' ? 'Your repository has no remotes configured to pull from.'
            : 'Your repository has no remotes configured to publish to.'));
        return;
      }
      let remote = options.upstream_remote ?? undefined;
      let fetchAll = id === 'fetchAll';
      let destination_ref: string | undefined;
      let revisions = options.remote_revisions;
      if (id === 'fetchRef' || id === 'pullRef') {
        const prefix = 'refs/remotes/';
        if (typeof input === 'string') {
          const tracking = input.startsWith(prefix) ? input.slice(prefix.length) : input;
          remote = remoteNames.filter(name => tracking.startsWith(name + '/')).sort((a, b) => b.length - a.length)[0];
          if (!remote) return;
          destination_ref = 'refs/heads/' + tracking.slice(remote.length + 1);
        } else {
          destination_ref = options.upstream_ref ?? undefined;
        }
        if (!remote || !destination_ref) return;
        if (id === 'fetchRef' && remote === '.') return;
      } else if (action === 'fetch') {
        remote = undefined;
        if (id === 'fetch' && remoteNames.length > 1) {
          const remotes = [...remoteNames].sort((a, b) => Number(b === options.upstream_remote) - Number(a === options.upstream_remote));
          const picked = await quick.pick<{ label: string; remote?: string }>([
            ...remotes.map(remote => ({ label: remote, remote })), { type: 'separator' },
            { label: translate('{0} Fetch all remotes', '$(cloud-download)') },
          ], { placeHolder: gitText('Select a remote to fetch') });
          if (!picked) return;
          remote = picked.remote;
          fetchAll = !remote;
        }
      } else if (id === 'pullFrom' || pushTo || (tags === 'all' && !remote) || action === 'publish') {
        const remotes = [...remoteNames].sort((a, b) => Number(b === options.upstream_remote) - Number(a === options.upstream_remote));
        const placeholder = id === 'pullFrom' ? gitText('Pick a remote to pull the branch from')
          : tags === 'all' ? gitText('Select a remote to push tags')
          : translate('Pick a remote to publish the branch "{0}" to:', options.branch ?? '');
        if (remotes.length === 1 && !pushTo) remote = remotes[0];
        else {
          const canAdd = pushTo || action === 'publish';
          const picked = await quick.pick<{ label: string; remote?: string }>([
            ...remotes.map(remote => ({ label: remote, remote })),
            ...(canAdd ? [{ label: '$(plus) ' + gitText('Add a new remote...') }] : []),
          ], { placeHolder: placeholder });
          if (!picked) return;
          remote = picked.remote ?? await addRemote();
          if (remote && !picked.remote) revisions = (await readNetworkOptions(provider)).remote_revisions;
        }
        if (!remote) return;
        if (id === 'pullFrom') {
          const prefix = 'refs/remotes/' + remote + '/';
          const choices = readRefs(provider, config.get<boolean>('showReferenceDetails') === true).then(value =>
            gitRefPicks<WorkspaceGitHistoryRef>(value.refs.filter(ref => ref.id.startsWith(prefix)), { kinds: ['remote'], noSeparators: true },
              config.get<number>('commitShortHashLength') ?? 7, translate, fromNow));
          const picked = await quick.pick<{ label: string; ref?: WorkspaceGitHistoryRef }>(choices,
            { placeHolder: gitText('Pick a branch to pull from'), sortByLabel: false });
          if (!picked?.ref) return;
          destination_ref = 'refs/heads/' + picked.ref.id.slice(prefix.length);
        } else if (pushTo) {
          destination_ref = 'refs/heads/' + options.branch;
        }
      }
      if (action !== 'fetch' && !remote) throw new Error(t('workbench.git.noUpstream'));
      if (action === 'sync' && remote && options.upstream_ref &&
        !await confirmSync(config, { upstream: { remote, name: options.upstream_ref.replace(/^refs\/heads\//, '') } },
          false, prompt, translate)) return;
      const pulls = action === 'pull' || action === 'sync';
      const fetchBeforePull = pulls && config.get<boolean>('fetchOnPull') === true;
      const payload: WorkspaceGitNetworkRequest = { action, repository_id, remote,
        confirmed_conflicting_tags: [],
        expected_branch: options.branch, expected_upstream_remote: options.upstream_remote, expected_upstream_ref: options.upstream_ref,
        expected_remote_revision: remote && remote !== '.' ? revisions[remote] : undefined, fetch_all: fetchAll, destination_ref, tags,
        prune: (action === 'fetch' || fetchBeforePull) && (id === 'fetchPrune' || config.get<boolean>('pruneOnFetch') === true),
        fetch_before_pull: fetchBeforePull || undefined,
        pull_tags: pulls ? config.get<boolean>('pullTags') : undefined,
        skip_rebase_warning: pulls && config.get<boolean>('ignoreRebaseWarning') === true || undefined,
        replace_conflicting_tags: pulls && config.get<boolean>('replaceTagsWhenPull') === true || undefined,
        auto_stash: pulls ? config.get<boolean>('autoStash') : undefined,
        rebase: action === 'pull' && id === 'pullRebase'
          || action === 'sync' && (id === 'syncRebase' || config.get<boolean>('rebaseWhenSync') === true),
        ...(forceMode && action === 'push' ? { force_mode: forceMode } : {}) };
      let result = await execute(payload);
      const afterPrefetch = () => result?.completed.includes('fetch')
        ? { fetch_before_pull: false, prune: false } : {};
      if (result?.rebase_warning) {
        const choice = await new Promise<'once' | 'always' | undefined>(resolve => {
          notifications.prompt(Severity.Warning,
            options.branch
              ? translate('It looks like the current branch "{0}" might have been rebased. Are you sure you still want to pull into it?', options.branch)
              : gitText('It looks like the current branch might have been rebased. Are you sure you still want to pull into it?'), [
              { label: gitText('Always Pull'), run: () => resolve('always') },
              { label: gitText('Pull'), run: () => resolve('once') },
              { label: gitText("Don't Pull"), run: () => resolve(undefined) },
            ], { onCancel: () => resolve(undefined) });
        });
        if (!choice) return;
        if (choice === 'always') await config.update('ignoreRebaseWarning', true);
        Object.assign(payload, afterPrefetch(), { skip_rebase_warning: true });
        result = await execute(payload);
      }
      if (result?.conflicting_tags?.length) {
        const tags = result.conflicting_tags;
        const replace = gitText('Replace Local Tag(s)');
        const alwaysReplace = gitText('Always Replace Local Tag(s)');
        const choice = (await dialogs.prompt({ type: 'error', cancelButton: true,
          message: translate('Unable to pull from remote repository due to conflicting tag(s): {0}. Would you like to resolve the conflict by replacing the local tag(s)?',
            tags.map(tag => tag.id.slice('refs/tags/'.length)).join(', ')),
          buttons: [replace, alwaysReplace].map(label => ({ label, run: () => label })),
        })).result;
        if (!choice) return;
        if (choice === alwaysReplace) await config.update('replaceTagsWhenPull', true);
        result = await execute({ ...payload, ...afterPrefetch(), confirmed_conflicting_tags: tags,
          replace_conflicting_tags: undefined, skip_rebase_warning: true });
        if (result?.conflicting_tags?.length) throw new Error(result.detail ?? t('workbench.git.outcomeUnknown'));
      }
      if ((action === 'push' || action === 'publish') && result?.completed.includes('push') && config.get<boolean>('showPushSuccessNotification')) {
        notifications.info(gitText('Successfully pushed.'));
      }
    });
  }
}

async function executeNetworkAction(
  owner: WorkspaceRouteOwner, request: WorkspaceGitNetworkRequest | WorkspaceGitCloneRequest,
  progress: IProgressService, notifications: INotificationService, title: string,
  cancellable = true,
): Promise<WorkspaceGitNetworkDTO | undefined> {
  const cloning = 'source' in request;
  const action = cloning ? 'clone' : request.action;
  const repositoryId = cloning ? undefined : request.repository_id;
  return observeGitOperation(owner, repositoryId ?? undefined, action, async () => {
    const key = workspaceRequestKey(owner);
    let started: WorkspaceGitNetworkStartedDTO;
    try {
      started = await gateway.request('/api/v1/workspace/git/' + (cloning ? 'clone' : 'network-action'),
        { method: 'POST', body: JSON.stringify(request) }, key);
    } catch (error) {
      if (error instanceof GatewayRequestError && error.status < 500) throw error;
      throw new Error(t('workbench.git.outcomeUnknown'), { cause: error });
    }
    if (started.workspace_id !== owner.workspaceId || (started.repository_id ?? undefined) !== repositoryId ||
      !/^[0-9a-f]{32}$/.test(started.operation_id)) throw new Error(t('workbench.git.ownerMismatch'));
    const path = '/api/v1/workspace/git/network-action/' + started.operation_id;
    let cancellation: Promise<WorkspaceGitNetworkDTO | undefined> | undefined;
    const waitForResult = async () => {
      try {
        return await gateway.request<WorkspaceGitNetworkDTO>(path, {}, key);
      } catch (error) {
        const receipt = await cancellation;
        if (receipt) return receipt;
        if (error instanceof GatewayRequestError && (error.status === 409 || error.status === 422)) throw error;
        throw new Error(t('workbench.git.outcomeUnknown'), { cause: error });
      }
    };
    const result = await (cancellable ? progress.withProgress({ location: ProgressLocation.Notification, cancellable: true,
      delay: 600, title }, waitForResult, () => {
      cancellation ??= gateway.request<WorkspaceGitNetworkDTO>(path + '/cancel', { method: 'POST' }, key)
        .catch(error => { notifications.warn(String(error)); return undefined; });
    }) : waitForResult());
    if (result.workspace_id !== owner.workspaceId || result.action !== action ||
      (!cloning && result.repository_id !== repositoryId)) throw new Error(t('workbench.git.ownerMismatch'));
    if (result.outcome === 'succeeded' || result.conflicting_tags?.length || result.rebase_warning) return result;
    const reason = result.detail ?? t('workbench.git.outcomeUnknown');
    const message = result.completed.length ? t('workbench.git.networkPartial', result.completed.join(', '), reason) : reason;
    if (result.outcome !== 'cancelled') throw new Error(message);
    notifications.info(message);
    return undefined;
  });
}

export function registerCloneGitCommands(gitText: (message: string) => string, revealRepository: (key: string, id: string) => void): void {
  for (const id of ['git.clone', 'git.cloneRecursive']) {
    CommandsRegistry.registerCommand(id, async (accessor, url?: string) => {
      const browser = accessor.get(IWorkspaceBrowser), input = accessor.get(IQuickInputService);
      const picker = accessor.get(IFileDialogService), dialogs = accessor.get(IDialogService);
      const views = accessor.get(IViewsService), progress = accessor.get(IProgressService);
      const notifications = accessor.get(INotificationService);
      const configuration = accessor.get(IConfigurationService);
      const { target, selectedKey, requestKey, gatewayConnectionId } = browser.state;
      if (!target || !selectedKey || !requestKey || !gatewayConnectionId && target.status !== 'ready') throw new Error(t('workbench.files.workspaceMissing'));
      const owner = { ...gatewayWorkspaceOwner(target), gatewayConnectionId };
      const source = (typeof url === 'string' ? url : await input.input({
        placeHolder: gitText('Provide repository URL'), prompt: gitText('Clone from URL'), ignoreFocusLost: true,
      }))?.trim().replace(/^git\s+clone\s+/, '');
      if (!source) return;
      const roots = await getWorkspaceFileRoots(0, requestKey);
      const root = workspaceFileUri(owner, roots.workspace_uri, roots.workspace_uri);
      const configuredDirectory = configuration.getValue<string | null>('git.defaultCloneDirectory', { resource: root });
      const [configuredUri] = configuredDirectory ? await resolveWorkspaceFileReferences(0, [configuredDirectory], requestKey) : [];
      if (configuredUri && resourceFileRootUri(configuredUri) !== roots.workspace_uri) {
        throw new Error(t('workbench.git.cloneDirectoryOutsideWorkspace'));
      }
      const selected = (await picker.showOpenDialog({
        defaultUri: configuredUri ? workspaceFileUri(owner, configuredUri, roots.workspace_uri) : root,
        availableFileSystems: [root.scheme], canSelectFolders: true, canSelectFiles: false,
        canSelectMany: false, openLabel: gitText('Select as Repository Destination'),
      }))?.[0];
      if (!selected) return;
      const destination = workspaceFileSource(selected);
      if (destination.root !== roots.workspace_uri || gatewayWorkspaceKey(destination) !== selectedKey) {
        throw new Error(t('workbench.git.ownerMismatch'));
      }
      const result = await executeNetworkAction(owner, {
        source, parent: destination.path, folder: gitCloneFolder(source), recursive: id === 'git.cloneRecursive',
      }, progress, notifications, gitText('Cloning git repository...'));
      if (!result) return;
      if (!result.root_uri || !result.repository_id || !result.root_uri.startsWith(roots.workspace_uri + '/')) {
        throw new Error(t('workbench.git.ownerMismatch'));
      }
      const action = await choosePostCloneAction(gitConfiguration(configuration, root).get('openAfterClone'), true,
        async (message, choices) => (await dialogs.prompt({ message, type: 'info', cancelButton: true,
          buttons: choices.map(label => ({ label, run: () => label })) })).result, gitText);
      if (action === PostCloneAction.OpenNewWindow) {
        openGitWindow({ ...owner, repositoryId: result.repository_id, root: result.root_uri });
      } else if (action === PostCloneAction.Open || action === PostCloneAction.AddToWorkspace) {
        if (browser.state.requestKey !== requestKey) throw new Error(t('workbench.managementTarget.accessChanged'));
        await browser.openRepository(selectedKey, roots.workspace_uri, result.root_uri);
        if (browser.state.requestKey !== requestKey) return;
        if (action === PostCloneAction.Open) {
          await views.openView(VIEW_PANE_ID, true);
          if (browser.state.requestKey === requestKey) revealRepository(selectedKey, result.repository_id);
        }
      }
    });
  }
}
