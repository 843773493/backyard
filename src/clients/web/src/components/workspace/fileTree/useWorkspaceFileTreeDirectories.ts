import { useCallback, useRef, useState, type MutableRefObject } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { getWorkspaceFiles } from "../../../api";
import { HttpRequestError } from "../../../api/http";
import type { WorkspaceDirectoryKey, WorkspaceDirectoryRevision, WorkspaceFileList } from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import {
  failedDirectoryEntry,
  loadedDirectoryEntry,
  loadingDirectoryEntry,
  pruneDirectoryCache,
  restoreDirectoriesInOrder,
  type DirectoryCacheEntry,
} from "./workspaceFileTreeCache";
import {
  isExpandedBranch,
  isTreePathInside,
  parentFileTreePath,
} from "./workspaceFileTreePaths";

interface DirectoryRequest {
  controller: AbortController;
  promise: Promise<boolean>;
  minimumRevision: number;
}

interface UseWorkspaceFileTreeDirectoriesOptions {
  port: number;
  workspaceId: string | null;
  activeRef: MutableRefObject<boolean>;
  expandedPathsRef: MutableRefObject<Set<string>>;
  shortcutTreePathsRef: MutableRefObject<Set<string>>;
  activeFilePathRef: MutableRefObject<string | null>;
  reachableOnly?: boolean;
  onStatusChange: (text: string) => void;
}

interface WorkspaceFileTreeDirectories {
  directories: Record<string, DirectoryCacheEntry>;
  directoriesRef: MutableRefObject<Record<string, DirectoryCacheEntry>>;
  updateDirectories: (
    updater: (
      current: Record<string, DirectoryCacheEntry>,
    ) => Record<string, DirectoryCacheEntry>,
  ) => void;
  loadDirectory: (path: string, force?: boolean, append?: boolean) => Promise<boolean>;
  reloadExpandedDirectories: (roots: readonly string[], exact?: boolean) => void;
  reconcileDirectories: (directories: readonly WorkspaceDirectoryRevision[], forcePath?: string) => Promise<void>;
  acceptSnapshots: (snapshots: readonly WorkspaceFileList[], forcePath?: string) => void;
  directoryVersion: (path: string) => { key: WorkspaceDirectoryKey; revision: number } | null;
  invalidateDirectoriesUnder: (treePath: string) => void;
  abortAllDirectoryRequests: () => string[];
  resetDirectories: () => void;
}

/**
 * 目录缓存的唯一所有者：负责按路径懒加载目录、合并分页结果、在写入时按
 * 展开态/快捷路径/活动文件计算保护集做 LRU 淘汰，并把在途请求去重。
 * 展开态与活动文件夹在外部，通过 ref 传入以保证淘汰保护集读取到最新值。
 */
export function useWorkspaceFileTreeDirectories({
  port,
  workspaceId,
  activeRef,
  expandedPathsRef,
  shortcutTreePathsRef,
  activeFilePathRef,
  reachableOnly = false,
  onStatusChange,
}: UseWorkspaceFileTreeDirectoriesOptions): WorkspaceFileTreeDirectories {
  const [directories, setDirectories] = useState<Record<string, DirectoryCacheEntry>>({});
  const directoriesRef = useRef<Record<string, DirectoryCacheEntry>>({});
  const directoryRequestsRef = useRef<Map<string, DirectoryRequest>>(new Map());
  const minimumRevisionsRef = useRef<Map<string, number>>(new Map());

  const updateDirectories = useCallback((
    updater: (
      current: Record<string, DirectoryCacheEntry>,
    ) => Record<string, DirectoryCacheEntry>,
  ) => {
    {
      const current = directoriesRef.current;
      const candidate = updater(current);
      const protectedPaths = new Set(expandedPathsRef.current);
      for (const [path, entry] of Object.entries(candidate)) {
        if (entry.directoryKey?.path === entry.directoryKey?.root) protectedPaths.add(path);
      }
      for (const shortcutPath of shortcutTreePathsRef.current) {
        protectedPaths.add(shortcutPath);
      }
      let activePath = activeFilePathRef.current;
      const visitedActivePaths = new Set<string>();
      while (activePath && !visitedActivePaths.has(activePath)) {
        visitedActivePaths.add(activePath);
        const parentPath = parentFileTreePath(activePath);
        protectedPaths.add(parentPath);
        activePath = parentPath;
      }
      const next = pruneDirectoryCache(candidate, protectedPaths);
      directoriesRef.current = next;
      for (const path of minimumRevisionsRef.current.keys()) {
        if (!next[path]) minimumRevisionsRef.current.delete(path);
      }
      setDirectories(next);
    }
  }, [activeFilePathRef, expandedPathsRef, shortcutTreePathsRef]);

  const cancelDirectoryRequest = useCallback((path: string) => {
    directoryRequestsRef.current.get(path)?.controller.abort();
    directoryRequestsRef.current.delete(path);
  }, []);

  const discardDirectories = useCallback((paths: readonly string[]) => {
    if (!paths.length) return;
    for (const path of paths) cancelDirectoryRequest(path);
    updateDirectories((current) => {
      const next = { ...current };
      for (const path of paths) delete next[path];
      return next;
    });
  }, [cancelDirectoryRequest, updateDirectories]);

  // 只有确认目录消失时才连同后代一起移除，迟到响应不能恢复已删除的子树。
  const invalidateDirectoriesUnder = useCallback((treePath: string) => {
    discardDirectories(Object.keys(directoriesRef.current).filter(path => isTreePathInside(path, treePath)));
  }, [discardDirectories]);

  const loadDirectory = useCallback(
    (path: string, force = false, append = false): Promise<boolean> => {
      const existingRequest = directoryRequestsRef.current.get(path);
      if (existingRequest && !force) {
        return existingRequest.promise;
      }
      existingRequest?.controller.abort();
      const currentEntry = directoriesRef.current[path];
      const cursor = append ? currentEntry?.nextCursor : null;
      if (append && !cursor) {
        return Promise.resolve(true);
      }
      const controller = new AbortController();
      updateDirectories((prev) => ({
        ...prev,
        [path]: loadingDirectoryEntry(prev[path], Date.now()),
      }));

      const promise = (async (): Promise<boolean> => {
        try {
          const result = await getWorkspaceFiles(
            port,
            path,
            workspaceId,
            controller.signal,
            { cursor },
          );
          if (directoryRequestsRef.current.get(path)?.controller !== controller) {
            return false;
          }
          const previous = directoriesRef.current[path];
          if ((result.directory_revision < (minimumRevisionsRef.current.get(path) ?? 0))
            || (sameDirectoryKey(previous?.directoryKey, result.directory_key)
              && result.directory_revision < (previous?.directoryRevision ?? 0))) {
            updateDirectories((prev) => ({ ...prev, [path]: { ...prev[path], loading: false } }));
            return false;
          }
          if (append && (!sameDirectoryKey(previous?.directoryKey, result.directory_key)
            || previous?.directoryRevision !== result.directory_revision)) {
            return await loadDirectory(path, true);
          }
          updateDirectories((prev) => {
            const previousItems = append ? prev[path]?.items ?? [] : [];
            const itemsByPath = new Map(
              previousItems.map((item) => [item.path, item]),
            );
            for (const item of result.items ?? []) {
              itemsByPath.set(item.path, item);
            }
            return {
              ...prev,
              [path]: loadedDirectoryEntry(result, Date.now(), [...itemsByPath.values()]),
            };
          });
          return true;
        } catch (error) {
          if (error instanceof Error && error.name === "AbortError") {
            return false;
          }
          if (directoryRequestsRef.current.get(path)?.controller !== controller) {
            return false;
          }
          if (append && error instanceof HttpRequestError && error.status === 409) {
            return await loadDirectory(path, true);
          }
          if (error instanceof HttpRequestError && (error.status === 401 || error.status === 403)) {
            invalidateDirectoriesUnder(path);
          }
          const message = errorMessage(error);
          updateDirectories((prev) => ({
            ...prev,
            [path]: failedDirectoryEntry(prev[path], message, Date.now()),
          }));
          onStatusChange(t("fileTree.status.loadFailed", message));
          return false;
        } finally {
          if (directoryRequestsRef.current.get(path)?.controller === controller) {
            directoryRequestsRef.current.delete(path);
          }
        }
      })();
      directoryRequestsRef.current.set(path, { controller, promise, minimumRevision: minimumRevisionsRef.current.get(path) ?? 0 });
      return promise;
    },
    [invalidateDirectoriesUnder, onStatusChange, port, updateDirectories, workspaceId],
  );

  // 普通变化和订阅就绪只核对指定目录，事件丢失时才核对该范围内的已缓存子树。
  const reloadExpandedDirectories = useCallback((roots: readonly string[], exact = false) => {
    const current = directoriesRef.current;
    const affected = exact ? new Set(roots)
      : Object.keys(current).filter(path => roots.some(root => isTreePathInside(path, root)));
    const visible = (path: string) => activeRef.current && expandedPathsRef.current.has(path)
      && (!reachableOnly || isExpandedBranch(path, expandedPathsRef.current, shortcutTreePathsRef.current));
    const refresh: string[] = [];
    const discard: string[] = [];
    for (const path of affected) {
      if (!visible(path)) {
        if (current[path]) discard.push(path);
        continue;
      }
      // 等待父级返回期间也要拦截旧请求，但保留已展示的列表和版本水位。
      cancelDirectoryRequest(path);
      refresh.push(path);
    }
    discardDirectories(discard);
    void restoreDirectoriesInOrder(refresh, async path => {
      // 排队期间目录可能已删除、折叠或收到更新的权威快照。
      if (directoriesRef.current[path] !== current[path]) return false;
      if (!visible(path)) {
        discardDirectories([path]);
        return false;
      }
      const parent = parentFileTreePath(path);
      const listing = directoriesRef.current[parent];
      // 同组父级刚返回完整列表时，已删除或变成文件的目录不再派发子请求。
      if (parent !== path && exact && roots.includes(parent) && listing?.directoryKey && !listing.truncated
        && !listing.nextCursor && !shortcutTreePathsRef.current.has(path)
        && !listing.items.some(item => item.path === path && item.kind === "directory")) {
        invalidateDirectoriesUnder(path);
        return false;
      }
      return loadDirectory(path, true);
    }, parentFileTreePath);
  }, [activeRef, cancelDirectoryRequest, discardDirectories, expandedPathsRef, invalidateDirectoriesUnder, loadDirectory, reachableOnly, shortcutTreePathsRef]);

  const reconcileDirectories = useCallback(async (revisions: readonly WorkspaceDirectoryRevision[], forcePath?: string) => {
    const reload = new Set<string>();
    for (const revision of revisions) {
      const key = revision.directory_key;
      const path = key.path;
      const cached = directoriesRef.current[path];
      if (!cached && path !== forcePath) continue;
      if (cached?.directoryKey && !sameDirectoryKey(cached.directoryKey, key)) continue;
      if (!revision.exists) { invalidateDirectoriesUnder(path); continue; }
      const minimum = Math.max(minimumRevisionsRef.current.get(path) ?? 0, revision.directory_revision);
      minimumRevisionsRef.current.set(path, minimum);
      if (reachableOnly && path !== forcePath && !isExpandedBranch(path, expandedPathsRef.current, shortcutTreePathsRef.current)) {
        if ((cached?.directoryRevision ?? 0) < minimum) discardDirectories([path]);
        continue;
      }
      const request = directoryRequestsRef.current.get(path);
      if ((cached?.directoryRevision ?? 0) < minimum && (!request || request.minimumRevision < minimum)) reload.add(path);
    }
    if (forcePath !== undefined && (revisions.length === 0 || !directoriesRef.current[forcePath])) reload.add(forcePath);
    await Promise.all([...reload].map((path) => loadDirectory(path, true)));
  }, [discardDirectories, expandedPathsRef, invalidateDirectoriesUnder, loadDirectory, reachableOnly, shortcutTreePathsRef]);

  const acceptSnapshots = useCallback((snapshots: readonly WorkspaceFileList[], forcePath?: string) => {
    for (const snapshot of snapshots) {
      const key = snapshot.directory_key;
      const path = key.path;
      const cached = directoriesRef.current[path];
      if (!cached && path !== forcePath) continue;
      if (cached?.directoryKey && !sameDirectoryKey(cached.directoryKey, key)) continue;
      if (snapshot.directory_revision < Math.max(cached?.directoryRevision ?? 0, minimumRevisionsRef.current.get(path) ?? 0)) continue;
      cancelDirectoryRequest(path);
      minimumRevisionsRef.current.set(path, snapshot.directory_revision);
      const result = snapshot;
      updateDirectories((current) => ({ ...current, [path]: loadedDirectoryEntry(result, Date.now()) }));
    }
  }, [cancelDirectoryRequest, updateDirectories]);

  const directoryVersion = useCallback((path: string) => {
    const cached = directoriesRef.current[path];
    return cached?.directoryKey && cached.directoryRevision !== null
      ? { key: cached.directoryKey, revision: cached.directoryRevision } : null;
  }, []);

  const abortAllDirectoryRequests = useCallback((): string[] => {
    const abortedPaths = [...directoryRequestsRef.current.keys()];
    for (const request of directoryRequestsRef.current.values()) {
      request.controller.abort();
    }
    directoryRequestsRef.current.clear();
    return abortedPaths;
  }, []);

  const resetDirectories = useCallback(() => {
    minimumRevisionsRef.current.clear();
    directoriesRef.current = {};
    setDirectories({});
  }, []);

  return {
    directories,
    directoriesRef,
    updateDirectories,
    loadDirectory,
    reloadExpandedDirectories,
    reconcileDirectories,
    acceptSnapshots,
    directoryVersion,
    invalidateDirectoriesUnder,
    abortAllDirectoryRequests,
    resetDirectories,
  };
}

function sameDirectoryKey(left: WorkspaceDirectoryKey | null | undefined, right: WorkspaceDirectoryKey): boolean {
  return !!left && left.workspace_id === right.workspace_id && left.scope === right.scope
    && left.root === right.root && left.path === right.path;
}
