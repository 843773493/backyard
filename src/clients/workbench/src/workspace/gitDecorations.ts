import { t } from '../../../shared/core/i18n/index.js';
import type { FileTreeDecoration } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTree.js';
import type { WorkspaceGitChangeDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { asCssVariable } from '../../upstream/src/vs/platform/theme/common/colorUtils.js';
import { gitColors } from '../theme/gitColors.js';

export function gitDecoration(entry: WorkspaceGitChangeDTO) {
  const { conflicted, staged, unstaged, untracked } = entry;
  const label = conflicted ? t('workbench.git.conflict') : [
    staged && `${t('workbench.git.staged')} (${staged})`,
    unstaged && `${t('workbench.git.unstaged')} (${unstaged})`,
    untracked && t('workbench.git.untracked'),
  ].filter(Boolean).join(' · ');
  const marker = conflicted ? '!' : unstaged || (untracked ? 'U' : staged);
  const color = conflicted ? gitColors.conflict
    : marker === 'D' ? unstaged ? gitColors.deleted : gitColors.stagedDeleted
    : marker === 'U' ? gitColors.untracked : marker === 'A' ? gitColors.added
    : unstaged ? gitColors.modified : gitColors.staged;
  return { label, marker, color };
}

export function gitFileTreeDecorations(changes: readonly WorkspaceGitChangeDTO[]): ReadonlyMap<string, FileTreeDecoration> {
  const entries = new Map<string, FileTreeDecoration>();
  for (const change of changes) {
    const root = change.path.indexOf('/resources/files/root/') + '/resources/files/root'.length;
    const decoration = gitDecoration(change);
    entries.set(change.path, { ...decoration, color: asCssVariable(decoration.color) });
    for (let slash = change.path.lastIndexOf('/'); slash > root; slash = change.path.lastIndexOf('/', slash - 1)) {
      const dir = change.path.slice(0, slash);
      if (entries.has(dir)) break;
      entries.set(dir, { color: asCssVariable(gitColors.modified), label: t('workbench.git.containsChanges'), marker: '•' });
    }
  }
  return entries;
}
