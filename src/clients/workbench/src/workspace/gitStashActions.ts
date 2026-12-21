import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { fromNow } from '../../upstream/src/vs/base/common/date.js';
import { basename } from '../../upstream/src/vs/base/common/resources.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { ISCMInput } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IWorkingCopyService } from '../../upstream/src/vs/workbench/services/workingCopy/common/workingCopyService.js';
import { gitStashPick } from '../../upstream/extensions/git/src/commands.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import type { WorkspaceGitLocalActionRequest, WorkspaceGitStashEntry, WorkspaceGitStashesDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { gateway } from './agentApi.js';
import type { WorkspaceGitProvider } from './sourceControl.js';
import type { GitArtifact } from './gitArtifacts.js';
import { workspaceFileSource } from './workspaceFiles.js';

const scheme = 'git-stash';

export async function readStashes(owner: WorkspaceRouteOwner, repositoryId: string) {
  const state = await gateway.request<WorkspaceGitStashesDTO>(
    '/api/v1/workspace/git/stashes?repository_id=' + repositoryId, {}, workspaceRequestKey(owner));
  if (state.workspace_id !== owner.workspaceId || state.repository_id !== repositoryId) throw new Error(t('workbench.git.ownerMismatch'));
  return state;
}

export function registerGitStashCommands(
  resolveRepository: (accessor: ServicesAccessor, context: unknown) => { provider: WorkspaceGitProvider; input: ISCMInput } | undefined,
  gitText: (message: string) => string,
  runAction: (owner: WorkspaceRouteOwner, request: WorkspaceGitLocalActionRequest) => Promise<unknown>,
): void {
  for (const [id, mode] of [['git.stash', 'push'], ['git.stashStaged', 'push_staged'],
    ['git.stashIncludeUntracked', 'push_untracked']] as const) {
    CommandsRegistry.registerCommand(id, async (accessor, context?: unknown) => {
      const selected = resolveRepository(accessor, context);
      if (!selected) return false;
      const { provider, input } = selected;
      const configuration = accessor.get(IConfigurationService), dialogs = accessor.get(IDialogService);
      const quick = accessor.get(IQuickInputService), notifications = accessor.get(INotificationService);
      const staged = provider.groups.find(group => group.kind === 'staged')?.resources ?? [];
      const unstaged = provider.groups.filter(group => group.kind === 'unstaged' || group.kind === 'untracked')
        .flatMap(group => group.resources);
      if (!staged.length && (mode === 'push_staged' || !unstaged.some(resource => mode === 'push_untracked' || !resource.entry.untracked))) {
        notifications.info(gitText(mode === 'push_staged' ? 'There are no staged changes to stash.' : 'There are no changes to stash.'));
        return false;
      }
      const scope = { resource: provider.rootUri };
      const policy = configuration.getValue<string>('git.promptToSaveFilesBeforeStash', scope);
      const root = workspaceFileSource(provider.rootUri).path;
      const key = gatewayWorkspaceKey(provider.owner);
      const copies = accessor.get(IWorkingCopyService).dirtyWorkingCopies;
      const { current } = await provider.branches();
      if (policy !== 'never') {
        const relevant = copies.filter(copy => {
          if (copy.resource.scheme !== provider.rootUri.scheme) return false;
          const source = workspaceFileSource(copy.resource);
          return gatewayWorkspaceKey(source) === key && source.path.startsWith(root + '/')
            && ((policy !== 'staged' && !staged.length) || staged.some(resource => resource.entry.path === source.path));
        });
        if (relevant.length) {
          const confirm = gitText(relevant.length === 1
            ? 'The following file has unsaved changes which won\'t be included in the stash if you proceed: {0}.\n\nWould you like to save it before stashing?'
            : 'There are {0} unsaved files.\n\nWould you like to save them before stashing?')
            .replace('{0}', relevant.length === 1 ? basename(relevant[0].resource) : String(relevant.length));
          const { result } = await dialogs.prompt({ type: 'warning', message: confirm, cancelButton: true,
            buttons: [{ label: gitText('Save All & Stash'), run: () => 'save' }, { label: gitText('Stash Anyway'), run: () => 'stash' }] });
          if (!result || (result === 'save' && !(await Promise.all(relevant.map(copy => copy.save()))).every(Boolean))) return false;
        }
      }
      const message = await quick.input({ value: configuration.getValue<boolean>('git.useCommitInputAsStashMessage', scope) ? input.value : undefined,
        prompt: gitText('Optionally provide a stash message'), placeHolder: gitText('Stash message') });
      if (message === undefined) return false;
      await provider.act({ action: 'stash', repository_paths: [], expected_branch: current ?? '', message, stash: { mode, confirmed_revisions: [] } });
      return true;
    });
  }

  const actions = [
    ['git.stashApply', 'apply', 'Pick a stash to apply'], ['git.stashApplyLatest', 'apply'],
    ['git.stashPop', 'pop', 'Pick a stash to pop'], ['git.stashPopLatest', 'pop'],
    ['git.stashDrop', 'drop', 'Pick a stash to drop'], ['git.stashDropAll', 'clear'],
    ['git.stashView', 'view', 'Pick a stash to view'],
    ['git.stashApplyEditor', 'apply'], ['git.stashPopEditor', 'pop'], ['git.stashDropEditor', 'drop'],
    ['git.repositories.stashApply', 'apply'], ['git.repositories.stashPop', 'pop'],
    ['git.repositories.stashDrop', 'drop'], ['git.repositories.stashView', 'view'],
  ] as const;
  for (const [id, mode, placeholder] of actions) {
    CommandsRegistry.registerCommand(id, async (accessor, context?: unknown, artifact?: GitArtifact) => {
      const fromEditor = id.endsWith('Editor');
      const fromArtifact = id.startsWith('git.repositories.');
      const commands = accessor.get(ICommandService), editors = accessor.get(IEditorService);
      const quick = accessor.get(IQuickInputService), dialogs = accessor.get(IDialogService);
      const notifications = accessor.get(INotificationService);
      const source = fromEditor ? (URI.isUri(context) ? context : editors.activeEditor?.resource) : undefined;
      const provider = fromEditor ? undefined : resolveRepository(accessor, context)?.provider;
      const [, workspaceId, idFromUri, indexFromUri, revisionFromUri] = source?.path.split('/') ?? [];
      if (fromEditor && (!source || source.scheme !== scheme || !source.authority || !workspaceId
        || !/^[a-f0-9]{64}$/.test(idFromUri ?? ''))) return;
      const owner = provider?.owner ?? (source && { gatewayId: source.authority, workspaceId });
      const repositoryId = provider?.repositoryId ?? idFromUri;
      if (!owner || !repositoryId) return;
      const state = await readStashes(owner, repositoryId);
      if (!state.stashes.length && !fromEditor && !fromArtifact) {
        notifications.info(gitText('There are no stashes in the repository.'));
        return;
      }
      let entry: WorkspaceGitStashEntry | undefined = state.stashes[0];
      if (fromEditor || fromArtifact) {
        const index = fromEditor ? Number(indexFromUri) : artifact?.stash?.index;
        const revision = fromEditor ? revisionFromUri : artifact?.stash?.revision;
        entry = state.stashes.find(stash => stash.index === index && stash.revision === revision);
        if (!entry) throw new Error(t('workbench.git.stashChanged'));
      } else if (placeholder) {
        const pick = await quick.pick(state.stashes.map(stash => gitStashPick(stash,
          value => [fromNow(value.timestamp), value.branch].filter(Boolean).join(' • '))), { placeHolder: gitText(placeholder) });
        entry = pick?.stash;
      }
      if (!entry) return;
      if (mode === 'view' && provider) {
        const [tracked, untracked] = await Promise.all([
          provider.history.provideHistoryItemChanges(entry.revision, entry.parents[0]),
          entry.parents[2] ? provider.history.provideHistoryItemChanges(entry.parents[2], undefined) : [],
        ]);
        const multiDiffSourceUri = URI.from({ scheme, authority: owner.gatewayId,
          path: `/${owner.workspaceId}/${repositoryId}/${entry.index}/${entry.revision}` });
        await commands.executeCommand('_workbench.openMultiDiffEditor', {
          multiDiffSourceUri, title: `Git Stash #${entry.index}: ${entry.description}`, resources: [...tracked, ...untracked],
        });
        return;
      }
      if (mode === 'view') return;
      if (mode === 'drop' || mode === 'clear') {
        const count = state.stashes.length;
        const message = mode === 'drop'
          ? gitText('Are you sure you want to drop the stash: {0}?').replace('{0}', entry.description)
          : gitText(count === 1
            ? 'Are you sure you want to drop ALL stashes? There is 1 stash that will be subject to pruning, and MAY BE IMPOSSIBLE TO RECOVER.'
            : 'Are you sure you want to drop ALL stashes? There are {0} stashes that will be subject to pruning, and MAY BE IMPOSSIBLE TO RECOVER.')
            .replace('{0}', String(count));
        if (!(await dialogs.confirm({ message, type: 'warning', primaryButton: gitText('Yes') })).confirmed) return;
      }
      if (fromEditor && mode !== 'drop') await commands.executeCommand('workbench.action.closeActiveEditor');
      const request: WorkspaceGitLocalActionRequest = {
        action: 'stash', repository_id: repositoryId, repository_paths: [], expected_branch: state.branch ?? '', stash: mode === 'clear'
        ? { mode, confirmed_revisions: state.stashes.map(stash => stash.revision) }
        : { mode, index: entry.index, revision: entry.revision, confirmed_revisions: [] },
      };
      if (provider) await provider.act(request);
      else await runAction(owner, request);
      if (fromEditor && mode === 'drop') await commands.executeCommand('workbench.action.closeActiveEditor');
    });
  }
}
