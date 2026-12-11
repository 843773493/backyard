import { useCallback, useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type MouseEvent as ReactMouseEvent, type RefObject } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import {
  createWorkspaceFileDownloadRequest,
  decodeFileTreePath,
  revealWorkspaceFileEntry,
  type WorkspaceFileLocation,
} from "../../../api";
import type {
  WorkspaceDirectoryRevision,
  WorkspaceDirectoryKey,
  WorkspaceFileList,
  WorkspaceFileNode,
} from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import {
  copyTextToClipboard,
  readFilePathTextFromClipboard,
  readFilePathTextFromClipboardData,
} from "../../../utils/clipboard";
import { filesFromClipboardData, getFileTransferHost } from "../../../utils/fileTransferHost";
import { workspaceOwnerFromKey } from "../../../api/workspaceIdentity";
import { serverFileSourceOwner } from "../../../api/workspaceFileTransfers";
import { parentFileTreePath, parseClipboardFilePaths } from "./workspaceFileTreePaths";
import { useWorkspaceFileOperations, type PendingFileCreation } from "./useWorkspaceFileOperations";

export interface FileTreeContextMenuTarget {
  treePath: string;
  uri: string;
  label: string;
  kind: WorkspaceFileNode["kind"];
  shortcutSource: "session" | "workspace" | null;
  source: HTMLElement;
  anchor: HTMLElement | { x: number; y: number };
  createdByOperationId?: string;
}

export interface WorkspaceClipboardEntry {
  location: WorkspaceFileLocation;
  uri: string;
  label: string;
  workspaceId: string | null;
  cut?: boolean;
}

/** 右键目标归属目录：目录自身即目标，文件/软链接取其父目录。 */
export function contextTargetDirectory(target: FileTreeContextMenuTarget): string {
  return target.kind === "directory" ? target.treePath : parentFileTreePath(target.treePath);
}

export interface WorkspaceFileTreeContextMenuOptions {
  port: number;
  workspaceId: string | null;
  referenceForTreePath: (treePath: string) => string;
  reconcileDirectories: (directories: readonly WorkspaceDirectoryRevision[], forcePath?: string) => Promise<void>;
  acceptSnapshots: (snapshots: readonly WorkspaceFileList[], forcePath?: string) => void;
  directoryVersion: (path: string) => { key: WorkspaceDirectoryKey; revision: number } | null;
  onCommitted: (directoryPath: string) => void;
  loadDirectory: (path: string, force?: boolean, append?: boolean) => Promise<boolean>;
  onStatusChange: (text: string) => void;
}

export interface WorkspaceFileTreeContextMenuApi {
  contextMenu: FileTreeContextMenuTarget | null;
  copiedEntry: WorkspaceClipboardEntry | null;
  actionError: string | null;
  pendingCreations: PendingFileCreation[];
  clearActionError: () => void;
  closeContextMenu: (target: FileTreeContextMenuTarget) => void;
  openContextMenu: (
    event: ReactMouseEvent<HTMLElement> | ReactKeyboardEvent<HTMLElement>,
    treePath: string,
    label: string,
    kind: WorkspaceFileNode["kind"],
    shortcutSource?: "session" | "workspace" | null,
    createdByOperationId?: string,
  ) => void;
  runContextAction: (failurePrefix: string, action: () => Promise<unknown>) => void;
  /** 与 runContextAction 的区别：只把失败写进状态栏，不弹动作错误横幅。 */
  runStatusAction: (failurePrefix: string, action: () => Promise<unknown>) => void;
  onStatusChange: (text: string) => void;
  requestUpload: (target: FileTreeContextMenuTarget) => void;
  uploadInputRef: RefObject<HTMLInputElement>;
  handleUploadInput: (files: readonly File[]) => void;
  dropFiles: (treePath: string, files: readonly File[]) => void;
  createEntry: (target: FileTreeContextMenuTarget, kind: "file" | "directory") => Promise<void>;
  pasteEntries: (target: FileTreeContextMenuTarget, clipboardText?: string) => Promise<void>;
  copyEntryToClipboard: (target: FileTreeContextMenuTarget, cut?: boolean) => Promise<void>;
  changeEntry: (target: FileTreeContextMenuTarget, name?: string) => Promise<void>;
  copyPathToClipboard: (target: FileTreeContextMenuTarget) => Promise<void>;
  downloadEntry: (target: FileTreeContextMenuTarget) => Promise<void>;
  revealEntry: (target: FileTreeContextMenuTarget) => Promise<void>;
  refreshTargetDirectory: (target: FileTreeContextMenuTarget) => Promise<void>;
}

/**
 * 文件树右键菜单的唯一所有者：菜单目标与位置、剪贴板条目、动作错误横幅，
 * 以及所有通用文件操作。菜单渲染由
 * WorkspaceFileTreeContextMenu 组件承担，两者共享这里的 API。
 */
export function useWorkspaceFileTreeContextMenu({
  port,
  workspaceId,
  referenceForTreePath,
  reconcileDirectories,
  acceptSnapshots,
  directoryVersion,
  onCommitted,
  loadDirectory,
  onStatusChange,
}: WorkspaceFileTreeContextMenuOptions): WorkspaceFileTreeContextMenuApi {
  const [contextMenu, setContextMenu] = useState<FileTreeContextMenuTarget | null>(null);
  const [copiedEntry, setCopiedEntry] = useState<WorkspaceClipboardEntry | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const uploadTargetRef = useRef<FileTreeContextMenuTarget | null>(null);
  const reportActionError = useCallback((message: string) => {
    setActionError(message);
    onStatusChange(message);
  }, [onStatusChange]);
  const operations = useWorkspaceFileOperations({ port, workspaceId, reconcileDirectories, acceptSnapshots, directoryVersion, onCommitted, onStatusChange,
    onError: reportActionError });

  const openContextMenu = (
    event: ReactMouseEvent<HTMLElement> | ReactKeyboardEvent<HTMLElement>,
    treePath: string,
    label: string,
    kind: WorkspaceFileNode["kind"],
    shortcutSource: "session" | "workspace" | null = null,
    createdByOperationId?: string,
  ) => {
    event.preventDefault();
    event.stopPropagation();
    const source = event.currentTarget;
    setContextMenu({
      treePath,
      uri: referenceForTreePath(treePath),
      label,
      kind,
      shortcutSource,
      source,
      anchor: "key" in event ? source : { x: event.pageX, y: event.pageY },
      createdByOperationId,
    });
  };

  const createEntry = async (
    target: FileTreeContextMenuTarget,
    kind: "file" | "directory",
  ) => {
    const name = window.prompt(kind === "file" ? t("fileTree.create.fileName") : t("fileTree.create.directoryName"));
    if (name === null) {
      return;
    }
    const directoryPath = contextTargetDirectory(target);
    await operations.submit(directoryPath, { kind: "create", name, entryKind: kind }, target.createdByOperationId);
  };

  const pasteEntries = async (
    target: FileTreeContextMenuTarget,
    clipboardText?: string,
  ) => {
    const directoryPath = contextTargetDirectory(target);
    const sourcePaths = parseClipboardFilePaths(
      clipboardText ?? await readFilePathTextFromClipboard(),
    );
    try {
      const source = sourcePaths.length === 1 ? sourcePaths[0] : null;
      if (source && copiedEntry?.cut && source === copiedEntry.uri) {
        if (copiedEntry.workspaceId !== workspaceId) throw new Error(t("fileTree.paste.crossWorkspaceUnsupported"));
        if (target.createdByOperationId) throw new Error(t("fileTree.relocation.existingDestination"));
        const sourcePath = copiedEntry.location.path;
        if (parentFileTreePath(sourcePath) === directoryPath) return;
        await operations.submit(directoryPath, { kind: "move", sourcePath, name: copiedEntry.label });
        setCopiedEntry(current => current === copiedEntry ? null : current);
        return;
      }
      const sourceOwner = source && serverFileSourceOwner(source);
      if (source && sourceOwner && sourceOwner !== workspaceId) {
        await operations.submit(directoryPath, { kind: "serverTransfer", source }, target.createdByOperationId);
        return;
      }
      if (
        copiedEntry
        && sourcePaths.length === 1
        && sourcePaths[0] === copiedEntry.uri
      ) {
        if (copiedEntry.workspaceId !== workspaceId) {
          throw new Error(t("fileTree.paste.crossWorkspaceUnsupported"));
        }
        await operations.submit(directoryPath, { kind: "copy", sourcePath: copiedEntry.location.path,
          sourceScope: copiedEntry.location.scope }, target.createdByOperationId);
        return;
      }
      await operations.submit(directoryPath, { kind: "paste", sourcePaths }, target.createdByOperationId);
    } catch (error) {
      await loadDirectory(directoryPath, true);
      throw error;
    }
  };

  const uploadEntries = async (
    target: Pick<FileTreeContextMenuTarget, "treePath" | "kind" | "createdByOperationId">,
    files: readonly File[],
  ) => {
    const directoryPath = target.kind === "directory" ? target.treePath : parentFileTreePath(target.treePath);
    try {
      await operations.submit(directoryPath, { kind: "upload", entries: files.map((file) => ({
        file, name: file.name, relativePath: file.webkitRelativePath || file.name,
      })) }, target.createdByOperationId);
    } catch (error) {
      await loadDirectory(directoryPath, true);
      throw error;
    }
  };

  const changeEntry = async (target: FileTreeContextMenuTarget, name?: string) => {
    if (name === target.label) return;
    await operations.submit(parentFileTreePath(target.treePath), name === undefined
      ? { kind: "delete", sourcePath: target.uri }
      : { kind: "move", sourcePath: target.uri, name });
  };

  const copyEntryToClipboard = async (target: FileTreeContextMenuTarget, cut = false) => {
    const uri = workspaceId && target.uri.startsWith("boxteam://workspace/")
      && target.uri.includes("/resources/files/root/")
      ? `boxteam://${workspaceOwnerFromKey(workspaceId).gatewayId}/${target.uri.slice("boxteam://".length)}`
      : target.uri;
    setCopiedEntry({
      location: decodeFileTreePath(target.treePath),
      uri,
      label: target.label,
      workspaceId,
      cut,
    });
    await copyTextToClipboard(uri);
    onStatusChange(t(cut ? "fileTree.relocation.cutReady" : "fileTree.status.fileCopied", cut ? target.label : uri));
  };

  const copyPathToClipboard = async (target: FileTreeContextMenuTarget) => {
    await copyTextToClipboard(target.uri);
    onStatusChange(t("fileTree.status.pathCopied", target.uri));
  };

  const downloadEntry = async (target: FileTreeContextMenuTarget) => {
    const request = createWorkspaceFileDownloadRequest(
      port,
      target.treePath,
      target.kind === "directory" ? `${target.label}.zip` : target.label,
      workspaceId,
    );
    await getFileTransferHost().downloadWorkspaceFile(request);
    onStatusChange(t("fileTree.status.downloadStarted", target.label));
  };

  const revealEntry = async (target: FileTreeContextMenuTarget) => {
    const result = await revealWorkspaceFileEntry(port, target.treePath, workspaceId);
    onStatusChange(t("fileTree.status.revealRequested", result.path));
  };

  const refreshTargetDirectory = async (target: FileTreeContextMenuTarget) => {
    const directoryPath = contextTargetDirectory(target);
    await loadDirectory(directoryPath, true);
    onStatusChange(t("fileTree.status.directoryRefreshed", referenceForTreePath(directoryPath)));
  };

  const requestUpload = (target: FileTreeContextMenuTarget) => {
    uploadTargetRef.current = target;
    uploadInputRef.current?.click();
  };

  const handleUploadInput = (files: readonly File[]) => {
    const target = uploadTargetRef.current;
    uploadTargetRef.current = null;
    if (!target || files.length === 0) {
      return;
    }
    void uploadEntries(target, files).catch((error: unknown) => {
      reportActionError(t("fileTree.status.uploadFailed", errorMessage(error)));
    });
  };

  const dropFiles = (treePath: string, files: readonly File[]) => {
    void uploadEntries({ treePath, kind: "directory" }, files).catch((error: unknown) => {
      reportActionError(t("fileTree.status.uploadFailed", errorMessage(error)));
    });
  };

  useEffect(() => {
    if (!contextMenu) {
      return;
    }
    const handlePaste = (event: ClipboardEvent) => {
      event.preventDefault();
      const target = contextMenu;
      setContextMenu(null);
      setActionError(null);
      const files = filesFromClipboardData(event.clipboardData);
      if (files.length > 0) {
        void uploadEntries(target, files).catch((error: unknown) => {
          reportActionError(t("fileTree.status.uploadFailed", errorMessage(error)));
        });
        return;
      }
      let clipboardText: string;
      try {
        clipboardText = readFilePathTextFromClipboardData(event.clipboardData);
      } catch (error) {
        reportActionError(t("fileTree.status.pasteFailed", errorMessage(error)));
        return;
      }
      void pasteEntries(target, clipboardText).catch((error: unknown) => {
        reportActionError(t("fileTree.status.pasteFailed", errorMessage(error)));
      });
    };
    const handleCopyShortcut = (event: KeyboardEvent) => {
      if (
        !(event.ctrlKey || event.metaKey)
        || event.key.toLowerCase() !== "c"
        || parentFileTreePath(contextMenu.treePath) === contextMenu.treePath
      ) {
        return;
      }
      event.preventDefault();
      const target = contextMenu;
      setContextMenu(null);
      void copyEntryToClipboard(target).catch((error: unknown) => {
        onStatusChange(t("fileTree.status.copyFileFailed", errorMessage(error)));
      });
    };
    window.addEventListener("paste", handlePaste);
    window.addEventListener("keydown", handleCopyShortcut);
    return () => {
      window.removeEventListener("paste", handlePaste);
      window.removeEventListener("keydown", handleCopyShortcut);
    };
  }, [contextMenu, copiedEntry, reportActionError]);

  const runContextAction = useCallback((failurePrefix: string, action: () => Promise<unknown>) => {
    setContextMenu(null);
    setActionError(null);
    void action().catch((error: unknown) => {
      reportActionError(t("fileTree.status.actionFailed", failurePrefix, errorMessage(error)));
    });
  }, [reportActionError]);

  const runStatusAction = useCallback((failurePrefix: string, action: () => Promise<unknown>) => {
    void action().catch((error: unknown) => {
      onStatusChange(t("fileTree.status.actionFailed", failurePrefix, errorMessage(error)));
    });
  }, [onStatusChange]);

  return {
    pendingCreations: operations.pendingCreations,
    contextMenu,
    copiedEntry,
    actionError,
    clearActionError: () => setActionError(null),
    closeContextMenu: target => setContextMenu(current => current === target ? null : current),
    openContextMenu,
    runContextAction,
    runStatusAction,
    onStatusChange,
    requestUpload,
    uploadInputRef,
    handleUploadInput,
    dropFiles,
    createEntry,
    pasteEntries,
    copyEntryToClipboard,
    changeEntry,
    copyPathToClipboard,
    downloadEntry,
    revealEntry,
    refreshTargetDirectory,
  };
}
