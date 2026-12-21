import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { ISCMArtifact, ISCMArtifactProvider } from '../../upstream/src/vs/workbench/contrib/scm/common/artifact.js';
import { gitArtifactGroups, sortByWorktreeTypeAndNameAsc, sortRefByName } from '../../upstream/extensions/git/src/artifactProvider.js';
import type { WorkspaceGitHistoryRef, WorkspaceGitStashEntry, WorkspaceGitWorktree } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { readRefs, readWorktrees } from './gitLocalActions.js';
import { readStashes } from './gitStashActions.js';
import type { WorkspaceGitProvider } from './sourceControl.js';

export interface GitArtifact extends ISCMArtifact {
  readonly ref?: WorkspaceGitHistoryRef;
  readonly stash?: WorkspaceGitStashEntry;
  readonly worktree?: WorkspaceGitWorktree;
}

export class WorkspaceGitArtifacts extends Disposable implements ISCMArtifactProvider {
  private readonly changed = this._register(new Emitter<string[]>());
  readonly onDidChangeArtifacts = this.changed.event;
  private readonly groups;

  constructor(private readonly provider: WorkspaceGitProvider, private readonly configuration: IConfigurationService,
    private readonly translate: (message: string) => string) {
    super();
    this.groups = gitArtifactGroups(translate, {
      branch: Codicon.gitBranch, stash: Codicon.gitStash, tag: Codicon.tag, worktree: Codicon.worktree,
    });
  }

  async provideArtifactGroups() {
    return this.groups;
  }

  invalidate(): void {
    this.changed.fire(this.groups.map(group => group.id));
  }

  async provideArtifacts(group: string): Promise<GitArtifact[]> {
    const { provider } = this;
    const short = this.configuration.getValue<number>('git.commitShortHashLength', { resource: provider.rootUri }) ?? 7;
    if (group === 'branches' || group === 'tags') {
      const { head, refs } = await readRefs(provider, true, 'creatordate');
      const prefix = group === 'branches' ? 'refs/heads/' : 'refs/tags/';
      return refs.filter(ref => ref.id.startsWith(prefix))
        .map(ref => ({ ...ref, name: ref.id.slice(prefix.length) })).sort(sortRefByName)
        .map(ref => ({
          ref, id: ref.id, name: ref.name,
          description: [ref.revision?.slice(0, short), ref.subject].filter(Boolean).join(' • '),
          icon: ref.id === head?.id ? Codicon.target : group === 'branches' ? Codicon.gitBranch : Codicon.tag,
          timestamp: ref.timestamp == null ? undefined : Number(ref.timestamp),
        }));
    }
    if (group === 'stashes') {
      const { stashes } = await readStashes(provider.owner, provider.repositoryId);
      return stashes.map(stash => ({
        stash, id: `stash@{${stash.index}}`, name: stash.description, description: stash.branch ?? undefined,
        icon: Codicon.gitStash, timestamp: Number(stash.timestamp),
        command: { id: 'git.repositories.stashView', title: this.translate('View Stash') },
      }));
    }
    if (group === 'worktrees') {
      const worktrees = await readWorktrees(provider);
      return worktrees.sort(sortByWorktreeTypeAndNameAsc).map(worktree => ({
        worktree, id: worktree.native_root, name: worktree.name,
        description: [worktree.branch ?? this.translate('detached'), worktree.commit?.slice(0, short), worktree.subject]
          .filter(Boolean).join(' • '),
        icon: worktree.main ? Codicon.repo : /^(copilot|agents)-/.test(worktree.name) ? Codicon.chatSparkle : Codicon.worktree,
      }));
    }
    return [];
  }
}
