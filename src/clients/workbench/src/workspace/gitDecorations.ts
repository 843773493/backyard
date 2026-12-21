import { t } from '../../../shared/core/i18n/index.js';
import type { FileTreeDecoration } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTree.js';
import type { WorkspaceGitChangeDTO, WorkspaceGitRepositoryDTO, WorkspaceGitStatusDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { asCssVariable } from '../../upstream/src/vs/platform/theme/common/colorUtils.js';
import { Status } from '../../upstream/extensions/git/src/api/git.constants.js';
import { gitStatusColor } from '../../upstream/extensions/git/src/repository.js';

export function gitResourceStatus(entry: WorkspaceGitChangeDTO, staged: boolean): Status {
  if (entry.conflicted) {
    switch (entry.staged + entry.unstaged) {
      case 'DD': return Status.BOTH_DELETED;
      case 'AU': return Status.ADDED_BY_US;
      case 'UD': return Status.DELETED_BY_THEM;
      case 'UA': return Status.ADDED_BY_THEM;
      case 'DU': return Status.DELETED_BY_US;
      case 'AA': return Status.BOTH_ADDED;
      default: return Status.BOTH_MODIFIED;
    }
  }
  switch (staged ? entry.staged : entry.unstaged) {
    case 'A': return staged ? Status.INDEX_ADDED : Status.INTENT_TO_ADD;
    case 'D': return staged ? Status.INDEX_DELETED : Status.DELETED;
    case 'R': return staged ? Status.INDEX_RENAMED : Status.INTENT_TO_RENAME;
    case 'C': return Status.INDEX_COPIED;
    case 'T': return Status.TYPE_CHANGED;
    default: return staged ? Status.INDEX_MODIFIED : entry.untracked ? Status.UNTRACKED : Status.MODIFIED;
  }
}

export function gitDecoration(entry: WorkspaceGitChangeDTO) {
  const { conflicted, staged, unstaged, untracked } = entry;
  const label = conflicted ? t('workbench.git.conflict') : [
    staged && `${t('workbench.git.staged')} (${staged})`,
    unstaged && `${t('workbench.git.unstaged')} (${unstaged})`,
    untracked && t('workbench.git.untracked'),
  ].filter(Boolean).join(' · ');
  const marker = conflicted ? '!' : unstaged || (untracked ? 'U' : staged);
  const type = gitResourceStatus(entry, !unstaged && !untracked);
  const color = gitStatusColor(type);
  return { label, marker, color };
}

export function gitRepositoryForFile(repositories: readonly WorkspaceGitRepositoryDTO[], path: string): WorkspaceGitRepositoryDTO | undefined {
  let best: WorkspaceGitRepositoryDTO | undefined;
  for (const repo of repositories) {
    if ((path === repo.root_uri || path.startsWith(repo.root_uri + '/'))
      && (!best || repo.root_uri.length > best.root_uri.length)) best = repo;
  }
  // 工作区内的文件没有与外部父根共用 URI 前缀；该父根由 owner 明确给出同一文件的投影。
  return best;
}

export function gitFileTreeDecorations(status: WorkspaceGitStatusDTO): ReadonlyMap<string, FileTreeDecoration> {
  const entries = new Map<string, FileTreeDecoration>();
  for (const repo of status.repositories) for (const change of repo.changes) {
    const path = change.workspace_path;
    if (!path) continue;
    const owner = gitRepositoryForFile(status.repositories, path);
    if (owner && owner !== repo) continue;
    const root = path.indexOf('/resources/files/root/') + '/resources/files/root'.length;
    const decoration = gitDecoration(change);
    entries.set(path, { ...decoration, color: asCssVariable(decoration.color) });
    for (let slash = path.lastIndexOf('/'); slash > root; slash = path.lastIndexOf('/', slash - 1)) {
      const dir = path.slice(0, slash);
      if (entries.has(dir)) break;
      entries.set(dir, { color: asCssVariable(gitStatusColor(Status.MODIFIED)), label: t('workbench.git.containsChanges'), marker: '•' });
    }
  }
  return entries;
}
