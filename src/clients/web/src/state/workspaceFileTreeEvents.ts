import type { WorkspaceDirectoryRevision, WorkspaceFileList } from "../types/backend";

export const WORKSPACE_FILE_CHANGES_EVENT = "backyard:workspace-file-changes";

export interface WorkspaceFileChangeNotice {
  path: string;
  kind: string;
}

export interface WorkspaceFileChangesEventDetail {
  workspaceId: string | null;
  changes: WorkspaceFileChangeNotice[];
  directories: WorkspaceDirectoryRevision[];
  snapshots: WorkspaceFileList[];
}

export function dispatchWorkspaceFileChanges(
  workspaceId: string | null,
  changes: readonly WorkspaceFileChangeNotice[],
  directories: readonly WorkspaceDirectoryRevision[] = [],
  snapshots: readonly WorkspaceFileList[] = [],
): void {
  if (changes.length === 0 && directories.length === 0) {
    return;
  }
  window.dispatchEvent(new CustomEvent<WorkspaceFileChangesEventDetail>(
    WORKSPACE_FILE_CHANGES_EVENT,
    { detail: { workspaceId, changes: [...changes], directories: [...directories], snapshots: [...snapshots] } },
  ));
}
