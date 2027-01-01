import { useCompactFolders } from "./FileTreePreferences";
import TreeNameInput from "../../overlays/TreeNameInput";
import { useResourceTreeSelection, useTreeUndo } from "../../../hooks/useResourceTreeSelection";
import { beginTreeDrag, endTreeDrag, treeDrag, TREE_DRAG } from "../../../hooks/treeDrag";
import { cancelFileCut, currentCut, observeFileClipboard, qualifyFileUri } from "./fileClipboard";
import { useSyncExternalStore } from "react";
import { showTreeDragCount, useTreeDrop } from "../../../hooks/useTreeDrop";
import PanelFeedback from '../../feedback/PanelFeedback.js';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent as ReactDragEvent,
  useLayoutEffect,
  type ReactNode,
} from "react";
import { searchWorkspaceFileNames } from "../../../api/composerReferences";
import { t } from "../../../../../shared/core/i18n/index.js";
import { Virtuoso, type VirtuosoHandle } from "react-virtuoso";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import {
  DEFAULT_BACKEND_PORT,
  getWorkspaceFileRoots,
} from "../../../api";
import type {
  FileTreeShortcut,
  WorkspaceFileNode,
} from "../../../types/backend";
import {
  WORKSPACE_FILE_CHANGES_EVENT,
  type WorkspaceFileChangesEventDetail,
} from "../../../state/workspaceFileTreeEvents";
import { useWorkspaceFileWatch } from "../../../hooks/workspace/useWorkspaceFileWatch";
import { errorMessage } from "../../../utils/errorMessage";
import { formatByteSize } from "../../../utils/format";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";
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
  fileTreePathLabel,
  isExpandedBranch,
  isTreePathInside,
  parentFileTreePath,
  shortWorkspaceLabel,
} from "./workspaceFileTreePaths";

export interface WorkspaceFileTreeReveal {
  path: string;
  directory?: boolean;
  rootLabel?: string;
  missing: () => void;
}

export interface WorkspaceFileTreeProps {
  active: boolean;
  apiPort: number | null;
  workspaceId: string | null;
  workspaceName: string | null;
  activeFilePath: string | null;
  reveal?: WorkspaceFileTreeReveal;
  searchOpen: boolean;
  collapseVersion: number;
  shortcutControls?: FileTreeShortcutControls;
  expandedPaths: string[];
  onExpandedPathsChange: (paths: string[]) => void;
  onCloseSearch: () => void;
  onOpenFile: (node: WorkspaceFileNode, pinned?: boolean) => void;
  workspaceControls?: ReactNode;
  searchWorkspace?: boolean;
  decorations?: ReadonlyMap<string, FileTreeDecoration>;
  showFileTreeMenu?: import("./WorkspaceFileTreeContextMenu").ShowFileTreeMenu;
  registerFileDropTarget?: (element: HTMLElement, accepts: (hit: Element) => boolean) => () => void;
  onStatusChange: (text: string) => void;
}

export interface FileTreeShortcutControls {
  entries?: readonly FileTreeShortcut[];
  scope: FileTreeShortcut['source'];
  error: string | null;
  retry: () => void;
  add: (path: string, label: string) => Promise<void>;
  remove: (path: string) => Promise<void>;
}

const NO_SHORTCUTS: readonly FileTreeShortcut[] = [];

export interface FileTreeDecoration {
  color: string;
  marker: string;
  label: string;
}

type WorkspaceFileTreeNotificationKind =
  | "roots"
  | "action"
  | "settings";

interface WorkspaceFileTreeNotification {
  kind: WorkspaceFileTreeNotificationKind;
  message: string;
}

function visibleBranches(expanded: ReadonlySet<string>, shortcuts: ReadonlySet<string>): string[] {
  return [...expanded].filter(path => path && isExpandedBranch(path, expanded, shortcuts));
}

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
  activeFilePath,
  reveal,
  searchOpen,
  collapseVersion,
  shortcutControls,
  expandedPaths: restoredExpandedPaths,
  onExpandedPathsChange,
  onCloseSearch,
  onOpenFile,
  workspaceControls,
  searchWorkspace = false,
  decorations,
  showFileTreeMenu,
  registerFileDropTarget,
  onStatusChange,
}: WorkspaceFileTreeProps) {
  const port = apiPort ?? DEFAULT_BACKEND_PORT;
  const [rootResult, setRootResult] = useState<{
    port: number; workspaceId: string | null; value: Awaited<ReturnType<typeof getWorkspaceFileRoots>>;
  } | null>(null);
  const roots = rootResult?.port === port && rootResult.workspaceId === workspaceId ? rootResult.value : null;
  const treeRef = useRef<HTMLDivElement>(null);
  const internalDrop = useTreeDrop();
  const [highlight, setHighlight] = useState<string>();
  const [announcement, announce] = useState<string>();
  const cut = useSyncExternalStore(observeFileClipboard, currentCut, () => undefined);
  const clearInternalDrop = () => { internalDrop.clear(); setHighlight(undefined); announce(undefined); };
  useEffect(() => {
    const document = treeRef.current?.ownerDocument;
    document?.addEventListener("dragend", clearInternalDrop, true);
    return () => document?.removeEventListener("dragend", clearInternalDrop, true);
  }, []);
  const { compact, toggleCompact } = useCompactFolders();
  const [editing, setEditing] = useState<string>();
  const [rootsError, setRootsError] = useState<string | null>(null);
  const [rootsReloadNonce, setRootsReloadNonce] = useState(0);
  const ROOT_PATH = roots?.workspace_uri ?? "";
  const FILESYSTEM_ROOT_PATH = roots?.filesystem_uri ?? "";
  const filesystemLabel = roots?.filesystem_label ?? t("fileTree.filesystem");
  const shortcuts = shortcutControls?.entries ?? NO_SHORTCUTS;
  const shortcutRevealRoot = reveal && shortcuts.find(shortcut => isTreePathInside(reveal.path, shortcut.path))?.path;
  const revealRoot = reveal && resourceFileRootUri(reveal.path);
  const revealedRoot = useMemo(() => revealRoot && reveal?.rootLabel && !shortcutRevealRoot
    && revealRoot !== ROOT_PATH && revealRoot !== FILESYSTEM_ROOT_PATH
    ? { path: revealRoot, label: reveal.rootLabel } : undefined,
  [revealRoot, reveal?.rootLabel, shortcutRevealRoot, ROOT_PATH, FILESYSTEM_ROOT_PATH]);
  const previousRevealedRoot = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setRootsError(null);
    void getWorkspaceFileRoots(port, workspaceId, controller.signal).then((result) => {
      if (!controller.signal.aborted) setRootResult(current => {
        const previous = current?.value;
        return current?.port === port && current.workspaceId === workspaceId && previous?.workspace_uri === result.workspace_uri
          && previous.filesystem_uri === result.filesystem_uri && previous.filesystem_label === result.filesystem_label
          ? current : { port, workspaceId, value: result };
      });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setRootsError(errorMessage(error));
    });
    return () => controller.abort();
  }, [active, port, workspaceId, rootsReloadNonce]);
  const [expandedPaths, setExpandedPaths] = useState<Set<string>>(
    () => new Set(restoredExpandedPaths),
  );
  const [searchQuery, setSearchQuery] = useState("");
  const [searchResult, setSearchResult] = useState<{
    key: string; nodes: WorkspaceFileNode[]; limited: boolean; error?: string;
  } | null>(null);
  const workspaceQuery = searchWorkspace && searchOpen ? searchQuery.trim() : "";
  const searchKey = JSON.stringify([port, workspaceId, ROOT_PATH, workspaceQuery]);
  useEffect(() => {
    if (!active || !workspaceQuery || !workspaceId || !ROOT_PATH) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void searchWorkspaceFileNames(port, workspaceId, ROOT_PATH, workspaceQuery, controller.signal, 100).then(page => {
        if (controller.signal.aborted) return;
        setSearchResult({ key: searchKey, limited: page.truncated, nodes: page.entries.map(entry => {
          const path = entry.canonical_uri ?? entry.uri;
          return { path, name: decodeURIComponent(path.split("/").at(-1)!), kind: "file", size: entry.stat?.size };
        }) });
      }).catch((error: unknown) => {
        if (!controller.signal.aborted) setSearchResult({ key: searchKey, error: errorMessage(error), nodes: [], limited: false });
      });
    }, 140);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [active, workspaceId, port, ROOT_PATH, workspaceQuery, searchKey]);
  const currentSearch = searchResult?.key === searchKey ? searchResult : null;
  const settingsError = shortcutControls?.error ?? null;
  const shortcutsReady = !shortcutControls || shortcutControls.entries !== undefined || settingsError !== null;
  const [activeNotificationKind, setActiveNotificationKind] =
    useState<WorkspaceFileTreeNotificationKind>("roots");
  const lastCollapseVersionRef = useRef(collapseVersion);
  const restoredExpandedPathsRef = useRef(restoredExpandedPaths);
  const shortcutTreePaths = useMemo(() => new Set(shortcuts.map(shortcut => shortcut.path)), [shortcuts]);
  const shortcutTreePathsRef = useRef(shortcutTreePaths);
  const activeFilePathRef = useRef(activeFilePath);
  const activeRef = useRef(active);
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
    activeRef,
    expandedPathsRef,
    shortcutTreePathsRef,
    activeFilePathRef,
    reachableOnly: searchWorkspace,
    onStatusChange,
  });

  const workspaceRoot = directories[ROOT_PATH]?.directoryKey?.root ?? null;
  const rootLabel = useMemo(
    () => shortWorkspaceLabel(workspaceRoot, workspaceName),
    [workspaceName, workspaceRoot],
  );
  useEffect(() => {
    shortcutTreePathsRef.current = shortcutTreePaths;
    updateDirectories(current => current);
  }, [shortcutTreePaths, updateDirectories]);

  const commitExpandedPaths = useCallback((next: Set<string>) => {
    expandedPathsRef.current = next;
    setExpandedPaths(next);
  }, []);

  useEffect(() => {
    const previous = previousRevealedRoot.current;
    previousRevealedRoot.current = revealedRoot?.path;
    if (previous && previous !== revealedRoot?.path) {
      commitExpandedPaths(new Set([...expandedPathsRef.current].filter(path => !isTreePathInside(path, previous))));
    }
  }, [commitExpandedPaths, revealedRoot]);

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
      paths: revealedRoot ? paths.filter(path => !isTreePathInside(path, revealedRoot.path)) : paths,
    };
    if (expandedPersistenceTimerRef.current !== null) {
      window.clearTimeout(expandedPersistenceTimerRef.current);
    }
    expandedPersistenceTimerRef.current = window.setTimeout(
      flushExpandedPathsPersistence,
      250,
    );
  }, [flushExpandedPathsPersistence, onExpandedPathsChange, revealedRoot]);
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

  const watchedDirectories = useMemo(
    () => visibleBranches(expandedPaths, shortcutTreePaths),
    [expandedPaths, shortcutTreePaths],
  );
  const [syncError, setSyncError] = useState<string>();
  const watch = useWorkspaceFileWatch({
    active: active && roots !== null && shortcutsReady,
    port,
    workspaceId,
    paths: watchedDirectories,
    onOverflow: reloadExpandedDirectories,
    onStatusChange,
  });

  useEffect(() => {
    const flushFileChanges = () => {
      fileChangeFlushTimerRef.current = null;
      const changes = [...pendingFileChangesRef.current.values()];
      pendingFileChangesRef.current.clear();
      const changedParents = new Set<string>();
      const nextExpanded = new Set(expandedPathsRef.current);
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

      // 文件变化只影响直接父目录的列表，未变化的展开子目录继续使用原缓存。
      if (changedParents.size) reloadExpandedDirectories([...changedParents], true);
    };

    const handleFileChanges = (event: Event) => {
      const detail = (event as CustomEvent<WorkspaceFileChangesEventDetail>).detail;
      if (detail.workspaceId && detail.workspaceId !== workspaceId) {
        return;
      }
      if (detail.directories.length > 0) {
        acceptSnapshots(detail.snapshots);
        void reconcileDirectories(detail.directories).catch((error: unknown) => {
          setSyncError(t("fileTree.status.directorySyncFailed", errorMessage(error)));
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
    reloadExpandedDirectories,
    reconcileDirectories,
    acceptSnapshots,
    onStatusChange,
    invalidateDirectoriesUnder,
    workspaceId,
  ]);

  const referenceForPath = referenceForTreePath;

  useEffect(() => {
    abortAllDirectoryRequests();
    if (!roots) return;
    const restoredPaths = new Set(restoredExpandedPathsRef.current.filter((path) => path.startsWith("backyard://")));
    if (restoredPaths.size === 0) restoredPaths.add(roots.workspace_uri);
    commitExpandedPaths(restoredPaths);
    resetDirectories();
    return () => { abortAllDirectoryRequests(); };
  }, [abortAllDirectoryRequests, commitExpandedPaths, resetDirectories, workspaceId, roots]);

  useLayoutEffect(() => {
    // 首开和切回均由浅观察登记后的首帧按组读取，避免先读再取消。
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
    }
    return () => { activeRef.current = false; };
  }, [abortAllDirectoryRequests, active, updateDirectories]);

  const [locatedReveal, setLocatedReveal] = useState<WorkspaceFileTreeReveal>();
  useEffect(() => {
    if (!active || !reveal || locatedReveal === reveal || !roots || (revealedRoot && !shortcutsReady)) return;
    const root = [ROOT_PATH, FILESYSTEM_ROOT_PATH, shortcutRevealRoot, revealedRoot?.path].find(
      path => path && isTreePathInside(reveal.path, path),
    );
    if (!root) return;
    setSearchQuery("");
    const entries: string[] = [];
    for (let path = reveal.path; path !== root; path = parentFileTreePath(path)) entries.unshift(path);
    const parents = entries.length ? [root, ...entries.slice(0, -1)] : [];
    const next = new Set([...expandedPathsRef.current, ...parents, ...(reveal.directory ? [reveal.path] : [])]);
    if (next.size !== expandedPathsRef.current.size) {
      commitExpandedPaths(next);
      scheduleExpandedPathsPersistenceRef.current([...next].sort());
      return;
    }
    // 展开后等同组首帧提供目录基线，定位只负责为目标继续翻页。
    for (const [index, parent] of parents.entries()) {
      const entry = directories[parent];
      if (!entry?.directoryKey || entry.loading || entry.error) return;
      if (entry.items.some(item => item.path === entries[index])) continue;
      if (entry.nextCursor) void loadDirectory(parent, false, true);
      else reveal.missing();
      return;
    }
    if (!reveal.directory || directories[reveal.path]?.directoryKey) setLocatedReveal(reveal);
  }, [active, roots, ROOT_PATH, FILESYSTEM_ROOT_PATH, shortcutRevealRoot, shortcutsReady, revealedRoot,
    reveal, locatedReveal, directories, expandedPaths, commitExpandedPaths, loadDirectory]);

  const focusRevealedRow = useCallback((row: HTMLButtonElement | null) => {
    if (!reveal || locatedReveal !== reveal || !row) return;
    requestAnimationFrame(() => {
      if (!row.isConnected) return;
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: "nearest" });
    });
  }, [locatedReveal, reveal]);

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
    onStatusChange(status);
  };

  const menu: WorkspaceFileTreeContextMenuApi = useWorkspaceFileTreeContextMenu({
    port,
    workspaceId,
    referenceForTreePath: referenceForPath,
    selectionFor: path => {
      const rows = selection.snapshot(path);
      if (!rows[0]) return {};
      return {
        check: () => {
          if (!activeRef.current || rows.some(row => liveRows.current.get(row.key) !== row.node)) throw new Error(t("tree.changed"));
        },
        sources: rows.map(({ node }) => ({ uri: node.path, kind: node.kind, label: node.name })),
        selected: selection.selected.has(path), toggle: () => selection.select(path, "toggle"),
      };
    },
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
    onStatusChange,
  });
  useTreeUndo(treeRef, () => {
    if (active && menu.batch.canUndo) menu.runContextAction(t("tree.undoFile"), menu.batch.undo);
  });
  const contextMenuProps = showFileTreeMenu ? menu.rowProps : () => ({});

  const handleNodeClick = (node: WorkspaceFileNode, pinned?: boolean) => {
    if (!isExpandableFileTreeNode(node)) {
      const size = formatByteSize(node.size);
      if (pinned) onOpenFile(node, true);
      else onOpenFile(node);
      const uri = referenceForPath(node.path);
      onStatusChange(size ? `${uri} · ${size}` : uri);
      return;
    }
    toggleDirectory(node.path, referenceForPath(node.path));
  };

  // 普通和虚拟列表共用可见逻辑行，不重复遍历目录。
  const nodeMatchesSearch = useMemo(
    () => !searchWorkspace && searchQuery.trim()
      ? createFileTreeSearchMatcher(directories, searchQuery)
      : undefined,
    [directories, searchQuery, searchWorkspace],
  );

  const dropTarget = useCallback((hit: Element) => {
    const tree = treeRef.current;
    if (!active || !tree || !roots || rootsError) return;
    const row = hit.closest<HTMLElement>("[data-drop-directory]");
    const directory = row?.dataset.dropDirectory;
    if (!row || !tree.contains(row) || !directory || !resourceFileRootUri(directory)?.includes("/resources/files/")) return;
    const snapshot = directories[directory];
    if (snapshot?.loading || snapshot?.error) return;
    return { row, directory, roots, snapshot };
  }, [active, roots, rootsError, directories]);
  const previousDrop = useRef<ReturnType<typeof dropTarget>>(undefined);
  useLayoutEffect(() => {
    if (active && treeRef.current && roots) return registerFileDropTarget?.(treeRef.current, hit => !!dropTarget(hit));
  }, [active, roots, dropTarget, registerFileDropTarget]);
  const handleTreeDrag = (event: ReactDragEvent<HTMLElement>, dropping: boolean) => {
    const { dataTransfer, currentTarget } = event;
    if (!dataTransfer.types.includes(TREE_DRAG)) return false;
    event.preventDefault();
    event.stopPropagation();
    const drag = treeDrag(currentTarget.ownerDocument, dataTransfer, dropping);
    const target = dropTarget(event.target as Element);
    const copy = /Mac|iPhone|iPad/.test(navigator.platform) ? event.altKey : event.ctrlKey;
    const previous = previousDrop.current;
    const valid = drag && drag.type === "files" && drag.workspaceId === workspaceId && target
      && drag.resources.every(item => resourceFileRootUri(item.path) === resourceFileRootUri(target.directory)
        && !isTreePathInside(target.directory, item.path) && ["directory", "file"].includes(item.kind));
    if (!dropping) {
      announce(drag ? t("tree.drag", drag.resources.length,
        t(valid ? copy ? "fileTree.menu.copy" : "tree.inside" : "tree.invalid")) : undefined);
      previousDrop.current = valid ? target : undefined;
      dataTransfer.dropEffect = valid ? copy ? "copy" : "move" : "none";
      if (valid && target) {
        setHighlight(target.directory);
        internalDrop.over(event, target.directory,
          target.snapshot?.directoryRevision && !expandedPaths.has(target.directory) ? target.directory : undefined);
      } else { internalDrop.leave(); setHighlight(undefined); }
      return true;
    }
    previousDrop.current = undefined;
    clearInternalDrop();
    endTreeDrag();
    if (!valid || !target || !drag || previous?.row !== target.row || target.roots !== previous.roots
      || previous.snapshot !== target.snapshot || previous.directory !== target.directory
      || !internalDropHit(target.row, event)) {
      onStatusChange(t("fileTree.status.invalidDrop"));
      return true;
    }
    menu.runContextAction(t("fileTree.menu.pasteFailed"), () => menu.batch.place(
      drag.resources.map(item => ({ ...item, uri: item.path })), copy ? "copy" : "move", target.directory));
    return true;
  };
  const internalDropHit = (element: HTMLElement, event: ReactDragEvent) =>
    element.contains((element.getRootNode() as Document | ShadowRoot).elementFromPoint(event.clientX, event.clientY));
  const allowFileDrop = (event: ReactDragEvent<HTMLElement>) => {
    if (handleTreeDrag(event, false)) return;
    previousDrop.current = event.dataTransfer.types.includes("Files") ? dropTarget(event.target as Element) : undefined;
    if (!previousDrop.current) return;
    event.preventDefault();
    event.stopPropagation();
    event.dataTransfer.dropEffect = "copy";
  };
  const dropFiles = (event: ReactDragEvent<HTMLElement>) => {
    if (handleTreeDrag(event, true)) return;
    const previous = previousDrop.current;
    previousDrop.current = undefined;
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    event.stopPropagation();
    const current = dropTarget(event.target as Element);
    const files = Array.from(event.dataTransfer.files);
    if (!current || !internalDropHit(current.row, event) || current.row !== previous?.row || current.directory !== previous.directory ||
        current.roots !== previous.roots || current.snapshot !== previous.snapshot || !files.length) {
      onStatusChange(t("fileTree.status.invalidDrop"));
      return;
    }
    menu.dropFiles(current.directory, files);
  };

  const pathLabel = (uri: string) => fileTreePathLabel(uri,
    isTreePathInside(uri, ROOT_PATH) ? rootLabel
      : isTreePathInside(uri, FILESYSTEM_ROOT_PATH) ? filesystemLabel : revealedRoot?.label ?? "");

  const renderNodeButton = (
    node: WorkspaceFileNode,
    depth: number,
    expanded: boolean,
    segment?: "first" | "next",
  ) => {
    const isDirectory = isExpandableFileTreeNode(node);
    if (editing === node.path && treeRef.current) {
      const source = treeRef.current;
      return <TreeNameInput name={node.name} close={() => setEditing(undefined)} submit={value => menu.changeEntry({
        treePath: node.path, uri: referenceForPath(node.path), label: node.name, kind: node.kind,
        shortcutSource: null, source, anchor: source,
      }, value)} />;
    }
    const decoration = decorations?.get(node.path);
    const label = workspaceQuery && node.path.startsWith(ROOT_PATH + "/")
      ? decodeURIComponent(node.path.slice(ROOT_PATH.length + 1)) : node.name;

    return (
      <TooltipButton
        tooltipMode="list"
        tooltip={[pathLabel(node.path), decoration?.label].filter(Boolean).join("\n")}
        type="button"
        ref={element => { selection.mounted(element); if (reveal?.path === node.path) focusRevealedRow(element); }}
        role="treeitem" aria-level={depth + 2} aria-selected={selection.selected.has(node.path)}
        {...selection.bind(node.path)}
        data-cut={cut?.workspaceId === workspaceId && cut?.sources.some(source => source.uri === node.path) || undefined}
        data-tree-drop={highlight === node.path || undefined}
        draggable={!!workspaceId && node.kind !== "symlink" && !!showFileTreeMenu}
        onDragStart={event => {
          if (!workspaceId) { event.preventDefault(); return; }
          const chosen = selection.snapshot(node.path);
          if (chosen.some(row => !row || row.node.kind === "symlink")) { event.preventDefault(); return; }
          const resources = chosen.map(({ node }) => ({ path: node.path, kind: node.kind, label: node.name,
            uri: qualifyFileUri(node.path, workspaceId) }));
          beginTreeDrag(event.dataTransfer, event.currentTarget, { type: "files", workspaceId, resources,
            valid: () => !!treeRef.current && activeRef.current && chosen.every(row => liveRows.current.get(row.key) === row.node) });
          showTreeDragCount(event, resources.length);
        }}
        className={`files-tree-item files-tree-row${isDirectory ? " directory" : ""}${activeFilePath === node.path ? " active" : ""}`}
        data-file-uri={node.path}
        aria-expanded={isDirectory ? expanded : undefined}
        style={{ paddingLeft: segment === "next" ? 0 : `${8 + depth * 14}px` }}
        aria-label={decoration ? `${label} · ${decoration.label}` : workspaceQuery ? label : undefined}
        onClick={(event) => { if (!searchWorkspace || event.detail < 2) handleNodeClick(node); }}
        onDoubleClick={searchWorkspace && !isDirectory ? () => handleNodeClick(node, true) : undefined}
        data-drop-directory={isDirectory ? node.path : parentFileTreePath(node.path)}
        {...contextMenuProps(node.path, node.name, node.kind)}
      >
        {segment !== "next" && <><span
          className={`codicon files-tree-chevron${isDirectory ? ` codicon-chevron-${expanded ? "down" : "right"}` : ""}`}
          aria-hidden="true"
        />
        <span className={`file-icon ${node.kind}`}>{fileIcon(node)}</span></>}
        <span className="file-label" style={decoration ? { color: decoration.color } : undefined}>{label}</span>
        {decoration ? <span className="files-tree-meta" style={{ color: decoration.color }} aria-hidden="true">{decoration.marker}</span> : node.kind === "file" ? (
          <span className="files-tree-meta">{formatByteSize(node.size)}</span>
        ) : null}
      </TooltipButton>
    );
  };

  const displayExpanded = useMemo(() => internalDrop.expanded.size
    ? new Set([...expandedPaths, ...internalDrop.expanded]) : expandedPaths, [expandedPaths, internalDrop.expanded]);
  const visibleRows = useMemo(() => roots ? buildVisibleFileTreeRows({
    compact, directories,
    expandedPaths: displayExpanded,
    shortcuts,
    searchQuery: searchWorkspace ? "" : searchQuery,
    searchMatcher: nodeMatchesSearch,
    workspaceLabel: rootLabel,
    workspaceTitle: workspaceRoot || rootLabel,
    workspaceRootPath: ROOT_PATH,
    filesystemRootPath: FILESYSTEM_ROOT_PATH, filesystemLabel, revealedRoot,
  }) : [], [
    compact, directories,
    displayExpanded,
    rootLabel,
    searchQuery, searchWorkspace,
    nodeMatchesSearch,
    shortcuts,
    workspaceRoot, ROOT_PATH, FILESYSTEM_ROOT_PATH, filesystemLabel, revealedRoot,
  ]);
  const virtualTree = useRef<VirtuosoHandle>(null);
  const logicalRows = useMemo(() => {
    let segment = 0;
    const rows: { key: string; scope: string; segment: number; node: WorkspaceFileNode;
      index: number; parent?: string; expanded?: boolean }[] = [];
    const append = (node: WorkspaceFileNode, index: number, expanded?: boolean) => {
      rows.push({ key: node.path, scope: JSON.stringify([workspaceId, resourceFileRootUri(node.path)]),
        node, index, segment, parent: parentFileTreePath(node.path), expanded });
    };
    if (workspaceQuery) currentSearch?.nodes.forEach((node, index) => append(node, index));
    else visibleRows.forEach((row, index) => {
      if (row.kind === "node" && row.segments) row.segments.forEach(node => append(node, index, node !== row.node || row.expanded));
      else if (row.kind === "node") append(row.node, index, row.node.kind === "directory" ? row.expanded : undefined);
      else if (row.kind === "status" && !["empty", "no-match"].includes(row.status)) segment++;
    });
    return { rows, partial: segment > 0 || currentSearch?.limited };
  }, [workspaceId, workspaceQuery, currentSearch, visibleRows]);
  const selection = useResourceTreeSelection(logicalRows.rows, onStatusChange, {
    partial: logicalRows.partial,
    expand: row => handleNodeClick(row.node),
    open: row => handleNodeClick(row.node),
    cancel: () => {
      if (highlight) { clearInternalDrop(); endTreeDrag(); return true; }
      return cancelFileCut();
    },
    rename: row => {
      if (showFileTreeMenu && row.node.kind !== "symlink") setEditing(row.key);
    },
    reveal: row => virtualTree.current?.scrollToIndex({ index: row.index, align: "center" }),
  });
  const liveRows = useRef(new Map<string, WorkspaceFileNode>());
  liveRows.current = new Map(logicalRows.rows.map(row => [row.key, row.node]));
  const scrolledReveal = useRef<WorkspaceFileTreeReveal>();
  useEffect(() => {
    if (!reveal || locatedReveal !== reveal || scrolledReveal.current === reveal || !active || !virtualTree.current) return;
    const index = visibleRows.findIndex(row => row.kind === "node" ? row.node.path === reveal.path || !!row.segments?.some(node => node.path === reveal.path)
      : row.kind === "root" && row.treePath === reveal.path);
    if (index >= 0) {
      scrolledReveal.current = reveal;
      virtualTree.current.scrollToIndex({ index, align: "center" });
    }
  }, [active, reveal, locatedReveal, visibleRows]);

  const localSearchStatus = useMemo(() => {
    if (searchWorkspace) return null;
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
  }, [directories, searchQuery, searchWorkspace]);
  const searchStatus = workspaceQuery
    ? currentSearch?.error ?? (currentSearch ? currentSearch.limited ? t("fileTree.search.limited") :
      currentSearch.nodes.length ? null : t("fileTree.search.noMatches", workspaceQuery) : t("fileTree.search.searching"))
    : localSearchStatus;

  const directoryLoading = useMemo(
    () => Object.values(directories).some((directory) => directory.loading),
    [directories],
  );
  const fileTreeLoading = Boolean(
    active && (
      (!roots && rootsError === null)
      || (shortcutControls && !shortcutControls.entries && settingsError === null)
      || directoryLoading
    ),
  );
  const showSettingsError = active && settingsError !== null;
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
        <TooltipButton
          tooltipMode="list"
          tooltip={row.icon === "shortcut" ? pathLabel(row.treePath) : row.label}
          type="button"
          ref={reveal?.path === row.treePath ? focusRevealedRow : undefined}
          className={`files-tree-item root files-tree-row${activeFilePath === row.treePath ? " active" : ""}`}
          data-file-uri={row.treePath} role="treeitem" aria-level={1}
          aria-expanded={row.expanded}
          onClick={() => toggleDirectory(row.treePath, row.title)}
          data-drop-directory={row.treePath} data-tree-drop={highlight === row.treePath || undefined}
          {...contextMenuProps(row.treePath, row.label, "directory", row.shortcutSource)}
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
            <span className="files-tree-shortcut-kind">{t(row.shortcutSource === "workspace" ? "fileTree.shortcut.workspace" : "fileTree.shortcut.session")}</span>
          ) : null}
        </TooltipButton>
      );
    }
    if (row.kind === "node") {
      if (row.segments) return <div className="files-compact-chain">
        {row.segments.map((node, index) => <span key={node.path}>
          {index > 0 && <span aria-hidden="true">/</span>}
          {renderNodeButton(node, row.depth, node !== row.node || row.expanded, index ? "next" : "first")}
        </span>)}
      </div>;
      return renderNodeButton(row.node, row.depth, row.expanded);
    }
    if (row.status === "error") {
      return (
        <div className="files-tree-error bkyd-error-notice" role="alert" style={{ marginLeft: `${22 + row.depth * 14}px` }}>
          <span>{row.text}</span>
          <button type="button" className="button-with-icon bkyd-error-action" onClick={() => void loadDirectory(row.directoryPath)}>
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
      {(watch.failure || syncError) && <span className="feedback-corner"><PanelFeedback
        message={[watch.failure, syncError].filter(Boolean).join("\n")}
        retry={() => { setSyncError(undefined); watch.retry(); }} /></span>}
      <div className="files-tree-notifications">
        {activeNotification ? (
          <div className="files-tree-notification-row">
            {activeNotification.kind === "action" ? (
              <div className="files-tree-action-error bkyd-error-notice" role="alert">
                <span className="codicon codicon-error" aria-hidden="true" />
                <TooltipText tooltip={activeNotification.message}>{activeNotification.message}</TooltipText>
                <button
                  type="button"
                  className="bkyd-error-action"
                  aria-label={t("fileTree.status.closeActionError")}
                  onClick={menu.clearActionError}
                >
                  <span className="codicon codicon-close" aria-hidden="true" />
                </button>
              </div>
            ) : (
              <div
                className={`files-tree-error bkyd-error-notice${activeNotification.kind === "settings"
                  ? " files-tree-settings-error"
                  : ""}`}
                role="alert"
              >
                <TooltipText
                  tooltip={activeNotification.kind === "settings"
                    ? t("fileTree.status.shortcutLoadFailed", activeNotification.message)
                    : activeNotification.message}
                >
                  {activeNotification.kind === "settings"
                    ? t("fileTree.status.shortcutLoadFailed", activeNotification.message)
                    : activeNotification.message}
                </TooltipText>
                <button
                  type="button"
                  className={`button-with-icon bkyd-error-action${activeNotification.kind === "settings" ? " files-tree-settings-retry" : ""}`}
                  onClick={() => {
                    if (activeNotification.kind === "settings") {
                      shortcutControls?.retry();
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
                className="files-tree-notification-next button-with-icon bkyd-error-action"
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
            autoFocus={!searchWorkspace}
            onChange={(event) => setSearchQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                if (searchWorkspace) setSearchQuery("");
                else onCloseSearch();
              }
            }}
          />
          {searchQuery ? (
            <TooltipButton
              type="button"
              className="files-tree-search-clear"
              aria-label={t("fileTree.search.clear")}
              tooltip={t("fileTree.search.clearTitle")}
              onClick={() => setSearchQuery("")}
            >
              <span className="codicon codicon-close" aria-hidden="true" />
            </TooltipButton>
          ) : null}
          <div
            className="files-tree-search-status"
            role="status"
            aria-hidden={searchStatus === null}
          >
            <TooltipText tooltip={searchStatus ?? undefined}>{searchStatus}</TooltipText>
            {searchQuery ? (
              <button type="button" onClick={() => setSearchQuery("")}>{t("fileTree.search.clear")}</button>
            ) : null}
          </div>
        </div>
      ) : null}
      {workspaceControls}
      {menu.batch.feedback}
      {menu.pendingCreations.map((entry) => (
        <button type="button" className="files-tree-item files-tree-row muted" key={entry.clientRef}
          disabled={entry.state === "pending_local"}
          {...contextMenuProps(`${entry.directoryPath}${entry.directoryPath.endsWith("/") || !entry.directoryPath ? "" : "/"}${entry.name}`,
            entry.name, "directory", null, entry.operationId)}>
          <span className="file-label">{entry.name}</span>
          <span className="files-tree-meta">{entry.state === "pending_local" ? t("fileTree.operation.waitingAcceptance") : t("fileTree.operation.acceptedWaitingCompletion")}</span>
        </button>
      ))}
      <span className="tree-selection-status" aria-live="polite">{announcement || t("tree.count", selection.selected.size)}</span>
      <div ref={treeRef} className="files-tree-root" role="tree" aria-label={t("fileTree.ariaLabel")} aria-busy={fileTreeLoading} aria-multiselectable="true"
        onDragOver={allowFileDrop} onDrop={dropFiles}
        onDragLeave={event => { if (!event.relatedTarget || !("nodeType" in event.relatedTarget) || !event.currentTarget.contains(event.relatedTarget as Node)) {
          previousDrop.current = undefined; clearInternalDrop();
        } }}>
        {!roots ? [rootLabel, filesystemLabel].map((label, index) =>
          <button type="button" key={index} className="files-tree-item root files-tree-row" disabled>{label}</button>
        ) : workspaceQuery ? currentSearch?.nodes.map(node =>
          <div className="files-tree-node" key={node.path}>{renderNodeButton(node, 0, false)}</div>
        ) : visibleRows.length > FILE_TREE_VIRTUALIZATION_THRESHOLD ? (
          <Virtuoso
            ref={virtualTree}
            className="files-tree-virtualized"
            data={visibleRows}
            computeItemKey={(_, row) => row.key}
            increaseViewportBy={240}
            itemContent={(_, row) => renderFlatRow(row)}
          />
        ) : (
          visibleRows.map(row => <div key={row.key} className={row.kind === "node" ? "files-tree-node" : undefined}>
            {renderFlatRow(row)}
          </div>)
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
        active={active}
        menu={menu}
        compact={compact} toggleCompact={toggleCompact}
        shortcuts={shortcuts}
        shortcutControls={shortcutControls}
        showFileTreeMenu={showFileTreeMenu}
      />
    </div>
  );
}
