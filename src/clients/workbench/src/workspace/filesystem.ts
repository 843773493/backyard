import { IndexedDB } from '../../upstream/src/vs/base/browser/indexedDB.js';
import { IndexedDBFileSystemProvider } from '../../upstream/src/vs/platform/files/browser/indexedDBFileSystemProvider.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { isEqual } from '../../upstream/src/vs/base/common/resources.js';
import type { IWorkspace } from '../../upstream/src/vs/platform/workspace/common/workspace.js';

export const workspaceFolder = URI.parse('workbench:/Workspace');

export function isPlaceholderFolder(uri: URI): boolean {
  return isEqual(uri, workspaceFolder);
}

export function isDefaultWorkbenchWorkspace(workspace: IWorkspace): boolean {
  return !workspace.configuration && workspace.folders.length === 1 && isPlaceholderFolder(workspace.folders[0].uri);
}

// 必须先于上游工作区校验注册，不能等到 Workbench contribution 启动。
export async function installWorkspaceFileSystem(files: IFileService): Promise<void> {
  const database = await IndexedDB.create('boxteam-workbench-files', 1, ['files']);
  const provider = new IndexedDBFileSystemProvider('workbench', database, 'files', true);
  await provider.mkdir(workspaceFolder);
  files.registerProvider('workbench', provider);
}
