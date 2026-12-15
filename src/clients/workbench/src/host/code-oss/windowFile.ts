import { URI } from '../../../upstream/src/vs/base/common/uri.js';
import { prepareWorkspaceFileRestore, workspaceFileRestoreRoute, type FileRoute } from '../../workspace/workspaceFiles.js';

const fileKeys = ['openFile', 'diffFilePrimary', 'diffFileSecondary',
  'mergeFile1', 'mergeFile2', 'mergeFileBase', 'mergeFileResult'] as const;
type FileKey = typeof fileKeys[number];
export function setWindowFile(payload: Map<string, string>, key: FileKey, resource: URI): void {
  payload.set(key, resource.toString());
  const route = workspaceFileRestoreRoute(resource);
  if (route) payload.set(key + 'Route', JSON.stringify(route));
}

export function isWindowFilePayloadKey(key: string): boolean {
  return key === 'gotoLineMode' || fileKeys.some(name => key === name || key === name + 'Route');
}

export function restoreWindowFile(payload: Map<string, string>, key: FileKey, resource: URI): URI {
  const encoded = payload.get(key + 'Route');
  if (encoded !== undefined) {
    const route: FileRoute | null = JSON.parse(encoded);
    if (!route || (route.entry !== null && typeof route.entry !== 'string')
      || (route.connectionId !== undefined && typeof route.connectionId !== 'string')) {
      throw new Error('窗口文件定位缺少有效的入口 Gateway 或连接');
    }
    prepareWorkspaceFileRestore(resource, route);
  }
  return resource;
}
