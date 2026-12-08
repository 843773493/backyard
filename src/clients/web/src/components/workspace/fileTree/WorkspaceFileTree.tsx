import { failureSummary } from "../../../../../shared/core/failurePresentation";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
} from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { Virtuoso } from "react-virtuoso";
import {
  decodeFileTreePath,
  DEFAULT_BACKEND_PORT,
  getWorkspaceFileRoots,
  getSessionFileTreeSettings,
} from "../../../api";
import type {
  SessionFileTreeSettings,
  WorkspaceFileNode,
} from "../../../types/backend";
import {
  WORKSPACE_FILE_CHANGES_EVENT,
  type WorkspaceFileChangesEventDetail,
} from "../../../state/workspaceFileTreeEvents";
import { useWorkspaceFileWatch } from "../../../hooks/workspace/useWorkspaceFileWatch";
import { errorMessage } from "../../../utils/errorMessage";
import { formatByteSize } from "../../../utils/format";
import {
  restoreDirectoriesInOrder,
} from "./workspaceFileTreeCache";
import { useWorkspaceFileTreeDirectories } from "./useWorkspaceFileTreeDirectories";
import {
  useWorkspaceFileTreeContextMenu,
  type WorkspaceFileTreeContextMenuApi,
} from "./useWorkspaceFileTreeContextMenu";
import WorkspaceFileTreeContextMenu from "./WorkspaceFileTreeContextMenu";
import {
  buildVisibleFileTreeRows,
  createFileTreeSearchMatcher,
  FILE_TREE_VIRTUALIZATION_THRESHOLD,
  fileTreeNodeTextMatchesQuery,
  isExpandableFileTreeNode,
  type WorkspaceFileTreeRow,
} from "./workspaceFileTreeRows";
import {
  referenceForTreePath,
  changedPathToTreePath,
  isTreePathInside,
  parentFileTreePath,
  shortWorkspaceLabel,
} from "./workspaceFileTreePaths";

interface WorkspaceFileTreeProps {
  active: boolean;
  apiPort: number | null;
  workspaceId: string | null;
  workspaceName: string | null;
  sessionId: string;
  activeFilePath: string | null;
  searchOpen: boolean;
  collapseVersion: number;
  settingsVersion?: number;
  expandedPaths: string[];
  onExpandedPathsChange: (paths: string[]) => void;
  onCloseSearch: () => void;
  onOpenFile: (node: WorkspaceFileNode) => void;
  onFileOpenMenu?: import("./WorkspaceFileTreeContextMenu").FileOpenMenuHandler;
  registerFileDropTarget?: (element: HTMLElement) => () => void;
  onStatusChange: (text: string) => void;
}

type WorkspaceFileTreeNotificationKind =
  | "roots"
  | "action"
  | "settings";

interface WorkspaceFileTreeNotification {
  kind: WorkspaceFileTreeNotificationKind;
  message: string;
}

const SESSION_AUXILIARY_LOAD_DELAY_MS = 200;

function fileIcon(node: WorkspaceFileNode): string {
  if (node.kind === "directory") {
    return "▣";
  }
  if (node.kind === "symlink") {
    return "↪";
  }
  return "◇";
}

export default function WorkspaceFileTree({
  active,
  apiPort,
  workspaceId,
  workspaceName,
  sessionId,
  activeFilePath,
  searchOpen,
  collapseVersion,
  settingsVersion = 0,
  expandedPaths: restoredExpandedPaths,
  onExpandedPathsChange,
  onCloseSearch,
  onOpenFile,
  onFileOpenMenu,
  registerFileDropTarget,
  onStatusChange,
}: WorkspaceFileTreeProps) {
  const port = apiPort ?? DEFAULT_BACKEND_PORT;
  const [roots, setRoots] = useState<Awaited<ReturnType<typeof getWorkspaceFileRoots>> | null>(null);
  const treeRef = useRef<HTMLDivElement>(null);
  const acceptsFileDrop = active && roots !== null;
  useEffect(() => {
    if (acceptsFileDrop && treeRef.current) return registerFileDropTarget?.(treeRef.current);
  }, [acceptsFileDrop, registerFileDropTarget]);
  const [rootsError, setRootsError] = useState<string | null>(null);
  const [rootsReloadNonce, setRootsReloadNonce] = useState(0);
  const ROOT_PATH = roots?.workspace_uri ?? "";
  const FILESYSTEM_ROOT_PATH = roots?.filesystem_uri ?? "";
  const filesystemLabel = roots?.filesystem_label ?? t("fileTree.filesystem");
  useEffect(() => {
    let cancelled = false;
    setRoots(null);
    setRootsError(null);
    void getWorkspaceFileRoots(port, workspaceId).then((result) => {
      if (!cancelled) setRoots(result);
    }).catch((error: unknown) => {
      if (!cancelled) setRootsError(errorMessage(error));
    });
    return () => { cancelled = true; };
  }, [port, workspaceId, rootsReloadNonce]);
  const [expandedPaths, setExpandedPaths] = useState<Set<string>>(
    () => new Set(restoredExpandedPaths),
  );
  const [searchQuery, setSearchQuery] = useState("");
  const [settings, setSettings] = useState<SessionFileTreeSettings | null>(null);
  // 快捷路径设置读取失败的独立终态：settings 保持 null 是「尚未读到」，
  // 若无此状态，设置接口一旦失败就再也无法区分「加载中」与「加载失败」，
  // 顶部会永久停在「正在加载工作区文件…」。
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [settingsReloadNonce, setSettingsReloadNonce] = useState(0);
  const [activeNotificationKind, setActiveNotificationKind] =
    useState<WorkspaceFileTreeNotificationKind>("roots");
  const lastCollapseVersionRef = useRef(collapseVersion);
  const restoredExpandedPathsRef = useRef(restoredExpandedPaths);
  const shortcutTreePathsRef = useRef<Set<string>>(new Set());
  const activeFilePathRef = useRef(activeFilePath);
  const activeRef = useRef(active);
  const previousActiveRef = useRef(active);
  const expandedPathsRef = useRef(expandedPaths);
  const pendingExpandedPersistenceRef = useRef<{
    callback: (paths: string[]) => void;
    paths: string[];
  } | null>(null);
  const expandedPersistenceTimerRef = useRef<number | null>(null);
  const pendingFileChangesRef = useRef<Map<string, { kind: string; path: string; parentCovered: boolean }>>(
    new Map(),
  );
  const fileChangeFlushTimerRef = useRef<number | null>(null);

  const {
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
  } = useWorkspaceFileTreeDirectories({
    port,
    workspaceId,
    expandedPathsRef,
    shortcutTreePathsRef,
    activeFilePathRef,
    onStatusChange,
  });

  const workspaceRoot = directories[ROOT_PATH]?.directoryKey?.root ?? null;
  const rootLabel = useMemo(
    () => shortWorkspaceLabel(workspaceRoot, workspaceName),
    [workspaceName, workspaceRoot],
  );
  const acceptFileTreeSettings = useCallback((result: SessionFileTreeSettings) => {
    shortcutTreePathsRef.current = new Set(
      (result.effective_shortcuts ?? []).map((shortcut) => (
        shortcut.path
      )),
    );
    setSettings(result);
    updateDirectories((current) => current);
  }, [updateDirectories]);

  const commitExpandedPaths = (next: Set<string>) => {
    expandedPathsRef.current = next;
    setExpandedPaths(next);
  };

  const flushExpandedPathsPersistence = useCallback(() => {
    if (expandedPersistenceTimerRef.current !== null) {
      window.clearTimeout(expandedPersistenceTimerRef.current);
      expandedPersistenceTimerRef.current = null;
    }
    const pending = pendingExpandedPersistenceRef.current;
    pendingExpandedPersistenceRef.current = null;
    pending?.callback(pending.paths);
  }, []);

  const scheduleExpandedPathsPersistence = useCallback((paths: string[]) => {
    pendingExpandedPersistenceRef.current = {
      callback: onExpandedPathsChange,
      paths,
    };
    if (expandedPersistenceTimerRef.current !== null) {
      window.clearTimeout(expandedPersistenceTimerRef.current);
    }
    expandedPersistenceTimerRef.current = window.setTimeout(
      flushExpandedPathsPersistence,
      250,
    );
  }, [flushExpandedPathsPersistence, onExpandedPathsChange]);
  const scheduleExpandedPathsPersistenceRef = useRef(
    scheduleExpandedPathsPersistence,
  );

  useEffect(() => {
    scheduleExpandedPathsPersistenceRef.current = scheduleExpandedPathsPersistence;
  }, [scheduleExpandedPathsPersistence]);

  useEffect(() => {
    restoredExpandedPathsRef.current = restoredExpandedPaths;
  }, [restoredExpandedPaths]);

  useEffect(() => {
    activeFilePathRef.current = activeFilePath;
    updateDirectories((current) => current);
  }, [activeFilePath, updateDirectories]);

  useEffect(() => {
    updateDirectories((current) => current);
  }, [expandedPaths, updateDirectories]);

  useEffect(() => flushExpandedPathsPersistence, [
    flushExpandedPathsPersistence,
    workspaceId,
  ]);

  const watchedShortcutPaths = useMemo(
    () => (settings?.effective_shortcuts ?? [])
      .map((shortcut) => shortcut.path)
      .filter((path) => !/^\/$|^[A-Za-z]:[\\/]?$/.test(path.trim())),
    [settings],
  );
  useWorkspaceFileWatch({
    active: active && roots !== null && (!sessionId || settings !== null),
    port,
    workspaceId,
    paths: watchedShortcutPaths,
    onOverflow: reloadExpandedDirectories,
    onStatusChange,
  });

  useEffect(() => {
    const flushFileChanges = () => {
      fileChangeFlushTimerRef.current = null;
      const changes = [...pendingFileChangesRef.current.values()];
      pendingFileChangesRef.current.clear();
      const changedParents = new Set<string>();
      let nextExpanded = new Set(expandedPathsRef.current);
      let expandedChanged = false;

      // 删除必须先让对应子树整体失效：丢弃缓存并中止在途请求，
      // 否则迟到的响应会把已删除目录重新写回缓存。
      for (const change of changes) {
        const treePath = changedPathToTreePath(change.path);
        if (treePath === null) {
          onStatusChange(t("fileTree.status.unlocatableChangeIgnored", change.path));
          continue;
        }
        if (change.kind === "delete") {
          invalidateDirectoriesUnder(treePath);
          for (const expandedPath of nextExpanded) {
            if (isTreePathInside(expandedPath, treePath)) {
              nextExpanded.delete(expandedPath);
              expandedChanged = true;
            }
          }
        }
        if (!change.parentCovered) changedParents.add(parentFileTreePath(treePath));
      }

      if (expandedChanged) {
        commitExpandedPaths(nextExpanded);
        scheduleExpandedPathsPersistenceRef.current([...nextExpanded].sort());
      }

      // 权威增量只按受影响父目录收敛：丢弃受影响子树缓存，再重取其中仍然可见的
      // 展开目录（自父到子）。已折叠或被删除的缓存只丢弃、不补发请求，等下次
      // 展开再取，避免把已删除目录重新拉回。
      const reloadPaths = new Set<string>();
      for (const parentPath of changedParents) {
        invalidateDirectoriesUnder(parentPath);
        if (!activeRef.current) {
          continue;
        }
        for (const expandedPath of nextExpanded) {
          if (isTreePathInside(expandedPath, parentPath)) {
            reloadPaths.add(expandedPath);
          }
        }
      }
      if (reloadPaths.size > 0) {
        void restoreDirectoriesInOrder(
          [...reloadPaths],
          (path) => loadDirectory(path, true),
          parentFileTreePath,
        );
      }
    };

    const handleFileChanges = (event: Event) => {
      const detail = (event as CustomEvent<WorkspaceFileChangesEventDetail>).detail;
      if (detail.workspaceId && detail.workspaceId !== workspaceId) {
        return;
      }
      if (detail.directories.length > 0) {
        acceptSnapshots(detail.snapshots);
        void reconcileDirectories(detail.directories).catch((error: unknown) => {
          onStatusChange(t("fileTree.status.directorySyncFailed", errorMessage(error)));
        });
      }
      for (const change of detail.changes) {
        const treePath = changedPathToTreePath(change.path);
        const parent = treePath === null ? null : parentFileTreePath(treePath);
        const covered = parent !== null && detail.directories.some((revision) => (
          revision.directory_key.path === parent
        ));
        if (covered && change.kind !== "delete") continue;
        pendingFileChangesRef.current.set(`${change.kind}:${change.path}`, { ...change, parentCovered: covered });
      }
      if (pendingFileChangesRef.current.size === 0) return;
      if (fileChangeFlushTimerRef.current !== null) {
        window.clearTimeout(fileChangeFlushTimerRef.current);
      }
      fileChangeFlushTimerRef.current = window.setTimeout(flushFileChanges, 250);
    };

    window.addEventListener(WORKSPACE_FILE_CHANGES_EVENT, handleFileChanges);
    return () => {
      window.removeEventListener(WORKSPACE_FILE_CHANGES_EVENT, handleFileChanges);
      if (fileChangeFlushTimerRef.current !== null) {
        window.clearTimeout(fileChangeFlushTimerRef.current);
        fileChangeFlushTimerRef.current = null;
      }
      pendingFileChangesRef.current.clear();
    };
  }, [
    loadDirectory,
    reconcileDirectories,
    acceptSnapshots,
    onStatusChange,
    invalidateDirectoriesUnder,
    workspaceId,
    workspaceRoot, ROOT_PATH, FILESYSTEM_ROOT_PATH, roots?.filesystem_label,
  ]);

  const referenceForPath = referenceForTreePath;

  const displayPathForTreePath = useCallback((treePath: string): string => {
    const location = decodeFileTreePath(treePath);
    if (location.scope === "filesystem" || workspaceRoot) {
      return referenceForPath(treePath);
    }
    return location.path || rootLabel;
  }, [referenceForPath, rootLabel, workspaceRoot]);

  useEffect(() => {
    shortcutTreePathsRef.current.clear();
    setSettings(null);
    setSettingsError(null);
    updateDirectories((current) => current);
    if (!sessionId) {
      return;
    }
    let cancelled = false;
    const timerId = window.setTimeout(() => {
      void getSessionFileTreeSettings(port, sessionId, workspaceId)
        .then((result) => {
          if (!cancelled) {
            acceptFileTreeSettings(result);
            setSettingsError(null);
          }
        })
        .catch((error: unknown) => {
          if (!cancelled) {
            const message = errorMessage(error);
            setSettingsError(message);
            onStatusChange(t("fileTree.status.shortcutLoadFailed", message));
          }
        });
    }, SESSION_AUXILIARY_LOAD_DELAY_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timerId);
    };
  }, [
    acceptFileTreeSettings,
    onStatusChange,
    port,
    sessionId,
    settingsReloadNonce,
    settingsVersion,
    updateDirectories,
    workspaceId,
  ]);

  useEffect(() => {
    abortAllDirectoryRequests();
    if (!roots) return;
    const restoredPaths = new Set(restoredExpandedPathsRef.current.filter((path) => path.startsWith("boxteam://")));
    if (restoredPaths.size === 0) restoredPaths.add(roots.workspace_uri);
    commitExpandedPaths(restoredPaths);
    resetDirectories();
    if (activeRef.current) {
      void restoreDirectoriesInOrder(
        [...restoredPaths],
        (path) => loadDirectory(path),
        parentFileTreePath,
      );
    }
    return () => {
      abortAllDirectoryRequests();
    };
  }, [abortAllDirectoryRequests, loadDirectory, resetDirectories, workspaceId, roots]);

  useEffect(() => {
    if (!roots) return;
    const resumedAfterPause = !previousActiveRef.current && active;
    previousActiveRef.current = active;
    activeRef.current = active;
    if (!active) {
      const abortedPaths = abortAllDirectoryRequests();
      updateDirectories((current) => {
        const next = { ...current };
        for (const path of abortedPaths) {
          const entry = next[path];
          if (entry) {
            next[path] = { ...entry, loading: false };
          }
        }
        return next;
      });
      return;
    }
    const pathsToRestore = [...expandedPathsRef.current].filter((path) => {
      const entry = directoriesRef.current[path];
      return resumedAfterPause || !entry;
    });
    void restoreDirectoriesInOrder(
      pathsToRestore,
      (path) => loadDirectory(path, resumedAfterPause),
      parentFileTreePath,
    );
  }, [abortAllDirectoryRequests, active, loadDirectory, updateDirectories, roots]);

  useEffect(() => {
    if (lastCollapseVersionRef.current === collapseVersion) {
      return;
    }
    lastCollapseVersionRef.current = collapseVersion;
    if (!ROOT_PATH) return;
    const collapsedPaths = [ROOT_PATH];
    commitExpandedPaths(new Set(collapsedPaths));
    scheduleExpandedPathsPersistence(collapsedPaths);
    onStatusChange(t("fileTree.status.collapsedAll"));
  }, [collapseVersion, onStatusChange, scheduleExpandedPathsPersistence, ROOT_PATH]);

  useEffect(() => {
    if (!searchOpen) {
      setSearchQuery("");
    }
  }, [searchOpen]);

  const toggleDirectory = (path: string, status: string) => {
    const next = new Set(expandedPathsRef.current);
    const wasExpanded = next.has(path);
    if (wasExpanded) {
      next.delete(path);
    } else {
      next.add(path);
    }
    commitExpandedPaths(next);
    scheduleExpandedPathsPersistence([...next].sort());
    if (!wasExpanded) {
      const cached = directoriesRef.current[path];
      if (cached) {
        updateDirectories((current) => ({
          ...current,
          [path]: {
            ...cached,
            lastAccessedAt: Date.now(),
          },
        }));
      }
      if (!cached) {
        void loadDirectory(path);
      }
    }
    onStatusChange(status);
  };

  const menu: WorkspaceFileTreeContextMenuApi = useWorkspaceFileTreeContextMenu({
    port,
    workspaceId,
    sessionId,
    referenceForTreePath: referenceForPath,
    reconcileDirectories,
    acceptSnapshots,
    directoryVersion,
    onCommitted: (path) => {
      const next = new Set(expandedPathsRef.current);
      next.add(path);
      commitExpandedPaths(next);
      scheduleExpandedPathsPersistenceRef.current([...next].sort());
    },
    loadDirectory,
    acceptFileTreeSettings,
    onStatusChange,
  });
  const openContextMenu = menu.openContextMenu;

  const handleNodeClick = (node: WorkspaceFileNode) => {
    if (!isExpandableFileTreeNode(node)) {
      const size = formatByteSize(node.size);
      onOpenFile(node);
      const uri = referenceForPath(node.path);
      onStatusChange(size ? `${uri} · ${size}` : uri);
      return;
    }
    toggleDirectory(node.path, referenceForPath(node.path));
  };

  // 搜索时扁平行构建和递归 DOM 渲染共用匹配缓存，避免分别深搜相同的已加载目录。
  const nodeMatchesSearch = useMemo(
    () => searchQuery.trim()
      ? createFileTreeSearchMatcher(directories, searchQuery)
      : undefined,
    [directories, searchQuery],
  );

  const renderDirectory = (path: string, depth: number) => {
    const directory = directories[path];
    if (!directory || (directory.loading && directory.items.length === 0)) {
      return (
        <div className="files-tree-item files-tree-loading" style={{ paddingLeft: `${22 + depth * 14}px` }}>
          <span className="file-icon">◇</span>
          <span className="file-label">{t("fileTree.row.loading")}</span>
        </div>
      );
    }

    if (directory.error) {
      return (
        <div className="files-tree-error bt-error-notice" role="alert" style={{ marginLeft: `${22 + depth * 14}px` }}>
          <span className="failure-summary">{failureSummary(directory.error)}</span>
          <button type="button" className="button-with-icon bt-error-action" onClick={() => void loadDirectory(path)}>
            {t("fileTree.retry")}
          </button>
        </div>
      );
    }

    const visibleItems = nodeMatchesSearch
      ? directory.items.filter(nodeMatchesSearch)
      : directory.items;

    if (directory.items.length === 0) {
      return (
        <div className="files-tree-item muted" style={{ paddingLeft: `${22 + depth * 14}px` }}>
          <span className="file-icon">◇</span>
          <span className="file-label">{t("fileTree.row.empty")}</span>
        </div>
      );
    }

    if (visibleItems.length === 0) {
      return (
        <div className="files-tree-item muted" style={{ paddingLeft: `${22 + depth * 14}px` }}>
          <span className="file-icon">◇</span>
          <span className="file-label">{t("fileTree.row.noMatches")}</span>
        </div>
      );
    }

    return (
      <>
        {visibleItems.map((node) => renderNode(node, depth))}
        {directory.nextCursor ? (
          <button
            type="button"
            className="files-tree-load-more"
            style={{ marginLeft: `${22 + depth * 14}px` }}
            disabled={directory.loading}
            onClick={() => void loadDirectory(path, false, true)}
          >
            {directory.loading
              ? t("fileTree.row.loadingNextPage")
              : t("fileTree.row.loadMore", directory.items.length)}
          </button>
        ) : directory.truncated ? (
          <div className="files-tree-note" style={{ marginLeft: `${22 + depth * 14}px` }}>
            {t("fileTree.row.truncated")}
          </div>
        ) : null}
      </>
    );
  };

  // 文件树节点行的唯一渲染实现：树形递归路径与虚拟滚动扁平行共用，
  // 避免两处逐字重复维护出偏移。
  const allowFileDrop = (event: DragEvent) => {
    if (event.dataTransfer.types.includes("Files")) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    }
  };
  const dropFiles = (event: DragEvent, directory: string) => {
    const files = Array.from(event.dataTransfer.files);
    if (files.length === 0) return;
    event.preventDefault();
    event.stopPropagation();
    menu.dropFiles(directory, files);
  };

  const renderNodeButton = (
    node: WorkspaceFileNode,
    depth: number,
    expanded: boolean,
  ) => {
    const isDirectory = isExpandableFileTreeNode(node);
    return (
      <button
        type="button"
        className={`files-tree-item files-tree-row${isDirectory ? " directory" : ""}${activeFilePath === node.path ? " active" : ""}`}
        title={displayPathForTreePath(node.path)}
        style={{ paddingLeft: `${8 + depth * 14}px` }}
        onClick={() => handleNodeClick(node)}
        onDrop={(event) => dropFiles(event, isDirectory ? node.path : parentFileTreePath(node.path))}
        onContextMenu={(event) => openContextMenu(
          event,
          node.path,
          node.name,
          node.kind,
        )}
      >
        <span
          className={`codicon files-tree-chevron${isDirectory ? ` codicon-chevron-${expanded ? "down" : "right"}` : ""}`}
          aria-hidden="true"
        />
        <span className={`file-icon ${node.kind}`}>{fileIcon(node)}</span>
        <span className="file-label">{node.name}</span>
        {node.kind === "file" ? (
          <span className="files-tree-meta">{formatByteSize(node.size)}</span>
        ) : null}
      </button>
    );
  };

  const renderNode = (node: WorkspaceFileNode, depth: number) => {
    const isDirectory = isExpandableFileTreeNode(node);
    const expanded = expandedPaths.has(node.path);
    return (
      <div className="files-tree-node" key={node.path}>
        {renderNodeButton(node, depth, expanded)}
        {isDirectory && expanded ? renderDirectory(node.path, depth + 1) : null}
      </div>
    );
  };

  const shortcuts = settings?.effective_shortcuts ?? [];
  const defaultShortcutPaths = useMemo(
    () => new Set((settings?.default_shortcuts ?? []).map((shortcut) => shortcut.path)),
    [settings],
  );
  const rootExpanded = Boolean(roots && expandedPaths.has(ROOT_PATH));
  const filesystemRootExpanded = Boolean(roots && expandedPaths.has(FILESYSTEM_ROOT_PATH));
  const visibleRows = useMemo(() => roots ? buildVisibleFileTreeRows({
    directories,
    expandedPaths,
    shortcuts,
    searchQuery,
    searchMatcher: nodeMatchesSearch,
    workspaceLabel: rootLabel,
    workspaceTitle: workspaceRoot || rootLabel,
    workspaceRootPath: ROOT_PATH,
    filesystemRootPath: FILESYSTEM_ROOT_PATH, filesystemLabel,
  }) : [], [
    directories,
    expandedPaths,
    rootLabel,
    searchQuery,
    nodeMatchesSearch,
    shortcuts,
    workspaceRoot, ROOT_PATH, FILESYSTEM_ROOT_PATH, filesystemLabel,
  ]);

  const searchStatus = useMemo(() => {
    const query = searchQuery.trim();
    if (!query) {
      return null;
    }
    const loadedDirectories = Object.values(directories).filter(
      (directory) => !directory.loading && !directory.error,
    );
    if (loadedDirectories.length === 0) {
      return t("fileTree.search.filteringLoaded");
    }
    const normalizedQuery = query.toLowerCase();
    let hasDirectMatch = false;
    let hasUnloadedDirectory = false;
    for (const directory of loadedDirectories) {
      for (const node of directory.items) {
        if (fileTreeNodeTextMatchesQuery(node, normalizedQuery)) {
          hasDirectMatch = true;
          break;
        }
        if (isExpandableFileTreeNode(node) && !directories[node.path]) {
          hasUnloadedDirectory = true;
        }
      }
      if (hasDirectMatch) {
        break;
      }
    }
    if (hasDirectMatch) {
      return t("fileTree.search.filtering", query);
    }
    return hasUnloadedDirectory
      ? t("fileTree.search.noLoadedMatches", query)
      : t("fileTree.search.noMatches", query);
  }, [directories, searchQuery]);

  const directoryLoading = useMemo(
    () => Object.values(directories).some((directory) => directory.loading),
    [directories],
  );
  const fileTreeLoading = Boolean(
    active && sessionId && (
      (settings === null && settingsError === null) || directoryLoading
    ),
  );
  const showSettingsError = active && sessionId !== "" && settingsError !== null;
  const notifications: WorkspaceFileTreeNotification[] = [];
  if (rootsError !== null) {
    notifications.push({ kind: "roots", message: rootsError });
  }
  if (menu.actionError !== null) {
    notifications.push({ kind: "action", message: menu.actionError });
  }
  if (showSettingsError && settingsError !== null) {
    notifications.push({ kind: "settings", message: settingsError });
  }
  const activeNotificationIndex = Math.max(
    0,
    notifications.findIndex((notification) => notification.kind === activeNotificationKind),
  );
  const activeNotification = notifications[activeNotificationIndex] ?? null;

  const renderFlatRow = (row: WorkspaceFileTreeRow) => {
    if (row.kind === "root") {
      return (
        <button
          type="button"
          className="files-tree-item root files-tree-row"
          title={row.title}
          aria-expanded={row.expanded}
          onClick={() => toggleDirectory(row.treePath, row.title)}
          onDrop={(event) => dropFiles(event, row.treePath)}
          onContextMenu={(event) => openContextMenu(
            event,
            row.treePath,
            row.label,
            "directory",
            row.shortcutSource,
          )}
        >
          <span
            className={`codicon files-tree-chevron codicon-chevron-${row.expanded ? "down" : "right"}`}
            aria-hidden="true"
          />
          {row.icon === "shortcut" ? (
            <span className="codicon codicon-bookmark file-icon" aria-hidden="true" />
          ) : row.icon === "filesystem" ? (
            <span className="codicon codicon-file-directory file-icon directory" aria-hidden="true" />
          ) : (
            <span className="file-icon directory">▣</span>
          )}
          <span className="file-label">{row.label}</span>
          {row.icon === "shortcut" ? (
            <span className="files-tree-shortcut-kind">{t("fileTree.shortcut.label")}</span>
          ) : null}
        </button>
      );
    }
    if (row.kind === "node") {
      return renderNodeButton(row.node, row.depth, row.expanded);
    }
    if (row.status === "error") {
      return (
        <div className="files-tree-error bt-error-notice" role="alert" style={{ marginLeft: `${22 + row.depth * 14}px` }}>
          <span>{row.text}</span>
          <button type="button" className="button-with-icon bt-error-action" onClick={() => void loadDirectory(row.directoryPath)}>
            {t("fileTree.retry")}
          </button>
        </div>
      );
    }
    if (row.status === "load-more") {
      return (
        <button
          type="button"
          className="files-tree-load-more"
          style={{ marginLeft: `${22 + row.depth * 14}px` }}
          disabled={directories[row.directoryPath]?.loading}
          onClick={() => void loadDirectory(row.directoryPath, false, true)}
        >
          {row.text}
        </button>
      );
    }
    if (row.status === "truncated") {
      return (
        <div className="files-tree-note" style={{ marginLeft: `${22 + row.depth * 14}px` }}>
          {row.text}
        </div>
      );
    }
    return (
      <div
        className={`files-tree-item${row.status === "loading" ? " files-tree-loading" : " muted"}`}
        style={{ paddingLeft: `${22 + row.depth * 14}px` }}
      >
        <span className="file-icon">◇</span>
        <span className="file-label">{row.text}</span>
      </div>
    );
  };

  return (
    <div className="workspace-file-tree" aria-busy={fileTreeLoading}>
      <div className="files-tree-notifications">
        {activeNotification ? (
          <div className="files-tree-notification-row">
            {activeNotification.kind === "action" ? (
              <div className="files-tree-action-error bt-error-notice" role="alert">
                <span className="codicon codicon-error" aria-hidden="true" />
                <span title={activeNotification.message}>{activeNotification.message}</span>
                <button
                  type="button"
                  className="bt-error-action"
                  aria-label={t("fileTree.status.closeActionError")}
                  onClick={menu.clearActionError}
                >
                  <span className="codicon codicon-close" aria-hidden="true" />
                </button>
              </div>
            ) : (
              <div
                className={`files-tree-error bt-error-notice${activeNotification.kind === "settings"
                  ? " files-tree-settings-error"
                  : ""}`}
                role="alert"
              >
                <span
                  title={activeNotification.kind === "settings"
                    ? t("fileTree.status.shortcutLoadFailed", activeNotification.message)
                    : activeNotification.message}
                >
                  {activeNotification.kind === "settings"
                    ? t("fileTree.status.shortcutLoadFailed", activeNotification.message)
                    : activeNotification.message}
                </span>
                <button
                  type="button"
                  className={`button-with-icon bt-error-action${activeNotification.kind === "settings" ? " files-tree-settings-retry" : ""}`}
                  onClick={() => {
                    if (activeNotification.kind === "settings") {
                      setSettingsReloadNonce((nonce) => nonce + 1);
                    } else {
                      setRootsReloadNonce((value) => value + 1);
                    }
                  }}
                >
                  {t("fileTree.retry")}
                </button>
              </div>
            )}
            {notifications.length > 1 ? (
              <button
                type="button"
                className="files-tree-notification-next button-with-icon bt-error-action"
                title={t("fileTree.status.nextNotification", activeNotificationIndex + 1, notifications.length)}
                aria-label={t("fileTree.status.nextNotification", activeNotificationIndex + 1, notifications.length)}
                onClick={() => {
                  const nextIndex = (activeNotificationIndex + 1) % notifications.length;
                  setActiveNotificationKind(notifications[nextIndex].kind);
                }}
              >
                <span>{activeNotificationIndex + 1}/{notifications.length}</span>
                <span className="codicon codicon-chevron-right" aria-hidden="true" />
              </button>
            ) : null}
          </div>
        ) : null}
      </div>
      {searchOpen ? (
        <div className="files-tree-search">
          <input
            type="search"
            value={searchQuery}
            placeholder={t("fileTree.search.placeholder")}
            aria-label={t("fileTree.search.placeholder")}
            autoFocus
            onChange={(event) => setSearchQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                onCloseSearch();
              }
            }}
          />
          {searchQuery ? (
            <button
              type="button"
              className="files-tree-search-clear"
              aria-label={t("fileTree.search.clear")}
              title={t("fileTree.search.clearTitle")}
              onClick={() => setSearchQuery("")}
            >
              <span className="codicon codicon-close" aria-hidden="true" />
            </button>
          ) : null}
          <div
            className="files-tree-search-status"
            role="status"
            aria-hidden={searchStatus === null}
          >
            <span title={searchStatus ?? undefined}>{searchStatus}</span>
            {searchQuery ? (
              <button type="button" onClick={() => setSearchQuery("")}>{t("fileTree.search.clear")}</button>
            ) : null}
          </div>
        </div>
      ) : null}
      {menu.pendingCreations.map((entry) => (
        <button type="button" className="files-tree-item files-tree-row muted" key={entry.clientRef}
          disabled={entry.state === "pending_local"}
          onContextMenu={(event) => openContextMenu(event,
            `${entry.directoryPath}${entry.directoryPath.endsWith("/") || !entry.directoryPath ? "" : "/"}${entry.name}`,
            entry.name, "directory", null, entry.operationId)}>
          <span className="file-label">{entry.name}</span>
          <span className="files-tree-meta">{entry.state === "pending_local" ? t("fileTree.operation.waitingAcceptance") : t("fileTree.operation.acceptedWaitingCompletion")}</span>
        </button>
      ))}
      <div ref={treeRef} className="files-tree-root" role="tree" aria-label={t("fileTree.ariaLabel")} aria-busy={fileTreeLoading}
        onDragOver={allowFileDrop} onDrop={(event) => { if (roots) dropFiles(event, ROOT_PATH); }}>
        {visibleRows.length > FILE_TREE_VIRTUALIZATION_THRESHOLD ? (
          <Virtuoso
            className="files-tree-virtualized"
            data={visibleRows}
            computeItemKey={(_, row) => row.key}
            increaseViewportBy={240}
            itemContent={(_, row) => renderFlatRow(row)}
          />
        ) : (
          <>
        {shortcuts.map((shortcut) => {
          const treePath = shortcut.path;
          const expanded = expandedPaths.has(treePath);
          return (
            <div className="files-tree-shortcut" key={shortcut.path}>
              <div className="files-tree-quick-row">
                <button
                  type="button"
                  className="files-tree-item root files-tree-row files-tree-quick-main"
                  title={shortcut.path}
                  aria-expanded={expanded}
                  onClick={() => toggleDirectory(treePath, shortcut.path)}
                  onDrop={(event) => dropFiles(event, treePath)}
                  onContextMenu={(event) => openContextMenu(
                    event,
                    treePath,
                    shortcut.label,
                    "directory",
                    shortcut.source,
                  )}
                >
                  <span
                    className={`codicon files-tree-chevron codicon-chevron-${expanded ? "down" : "right"}`}
                    aria-hidden="true"
                  />
                  <span className="codicon codicon-bookmark file-icon" aria-hidden="true" />
                  <span className="file-label">{shortcut.label}</span>
                  <span className="files-tree-shortcut-kind">{t("fileTree.shortcut.label")}</span>
                </button>
              </div>
              {expanded ? renderDirectory(treePath, 0) : null}
            </div>
          );
        })}
        <button
          type="button"
          className="files-tree-item root files-tree-row"
          title={workspaceRoot || rootLabel}
          disabled={!roots}
          aria-expanded={rootExpanded}
          onClick={() => toggleDirectory(
            ROOT_PATH,
            workspaceRoot || rootLabel,
          )}
          onContextMenu={(event) => openContextMenu(
            event,
            ROOT_PATH,
            rootLabel,
            "directory",
          )}
        >
          <span
            className={`codicon files-tree-chevron codicon-chevron-${rootExpanded ? "down" : "right"}`}
            aria-hidden="true"
          />
          <span className="file-icon directory">▣</span>
          <span className="file-label">{rootLabel}</span>
        </button>
        {rootExpanded ? renderDirectory(ROOT_PATH, 0) : null}
        <button
          type="button"
          className="files-tree-item root files-tree-row"
          title={filesystemLabel}
          disabled={!roots}
          aria-expanded={filesystemRootExpanded}
          onClick={() => toggleDirectory(FILESYSTEM_ROOT_PATH, filesystemLabel)}
          onDrop={(event) => { if (roots) dropFiles(event, FILESYSTEM_ROOT_PATH); }}
          onContextMenu={(event) => openContextMenu(
            event,
            FILESYSTEM_ROOT_PATH,
            filesystemLabel,
            "directory",
          )}
        >
          <span
            className={`codicon files-tree-chevron codicon-chevron-${filesystemRootExpanded ? "down" : "right"}`}
            aria-hidden="true"
          />
          <span className="codicon codicon-file-directory file-icon directory" aria-hidden="true" />
          <span className="file-label">{filesystemLabel}</span>
        </button>
        {filesystemRootExpanded ? renderDirectory(FILESYSTEM_ROOT_PATH, 0) : null}
          </>
        )}
      </div>
      <input
        ref={menu.uploadInputRef}
        type="file"
        multiple
        hidden
        aria-label={t("fileTree.menu.uploadLocal")}
        onChange={(event) => {
          const files = Array.from(event.currentTarget.files ?? []);
          event.currentTarget.value = "";
          menu.handleUploadInput(files);
        }}
      />
      <WorkspaceFileTreeContextMenu
        key={workspaceId ?? undefined}
        menu={menu}
        shortcuts={shortcuts}
        defaultShortcutPaths={defaultShortcutPaths}
        onFileOpenMenu={onFileOpenMenu}
      />
    </div>
  );
}
