import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import {
  createWorkspaceFileDownloadRequest,
  getWorkspaceFileDisplayPath,
  revealWorkspaceFileEntry,
} from "../../../api";
import type {
  WorkspaceDirectoryRevision,
  WorkspaceDirectoryKey,
  WorkspaceFileList,
  WorkspaceFileNode,
} from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import { copyTextToClipboardFromPromise } from "../../../utils/clipboard";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";
import { previewWorkspaceFilePlacements } from "../../../api/workspaceFilesystem";
import { useFileBatch, type FileSource } from "./useFileBatch";
import { matchFileClipboard, readFileClipboard, writeFileClipboard } from "./fileClipboard";
import { filesFromClipboardData, getFileTransferHost } from "../../../utils/fileTransferHost";
import { serverFileSourceOwner } from "../../../api/workspaceFileTransfers";
import { parentFileTreePath, parseClipboardFilePaths } from "./workspaceFileTreePaths";
import { useWorkspaceFileOperations, type PendingFileCreation } from "./useWorkspaceFileOperations";

export interface FileTreeContextMenuTarget {
  sources?: readonly FileSource[];
  check?: () => void;
  toggle?: () => void;
  selected?: boolean;
  treePath: string;
  uri: string;
  label: string;
  kind: WorkspaceFileNode["kind"];
  shortcutSource: "session" | "workspace" | null;
  source: HTMLElement;
  anchor: HTMLElement | { x: number; y: number };
  createdByOperationId?: string;
}

/** 右键目标归属目录：目录自身即目标，文件/软链接取其父目录。 */
export function contextTargetDirectory(target: FileTreeContextMenuTarget): string {
  return target.kind === "directory" ? target.treePath : parentFileTreePath(target.treePath);
}

export function canChangeEntry(target: FileTreeContextMenuTarget) {
  return resourceFileRootUri(target.uri)?.includes("/resources/files/")
    && parentFileTreePath(target.treePath) !== target.treePath
    && !target.sources?.some(item => item.kind !== "file" && item.kind !== "directory")
    && !target.shortcutSource && !target.createdByOperationId && (target.kind === "file" || target.kind === "directory");
}

export interface WorkspaceFileTreeContextMenuOptions {
  port: number;
  workspaceId: string | null;
  referenceForTreePath: (treePath: string) => string;
  selectionFor?: (path: string) => Pick<FileTreeContextMenuTarget, "sources" | "toggle" | "selected" | "check">;
  reconcileDirectories: (directories: readonly WorkspaceDirectoryRevision[], forcePath?: string) => Promise<void>;
  acceptSnapshots: (snapshots: readonly WorkspaceFileList[], forcePath?: string) => void;
  directoryVersion: (path: string) => { key: WorkspaceDirectoryKey; revision: number } | null;
  onCommitted: (directoryPath: string) => void;
  loadDirectory: (path: string, force?: boolean, append?: boolean) => Promise<boolean>;
  onStatusChange: (text: string) => void;
}

export interface WorkspaceFileTreeContextMenuApi {
  batch: ReturnType<typeof useFileBatch>;
  contextMenu: FileTreeContextMenuTarget | null;
  actionError: string | null;
  pendingCreations: PendingFileCreation[];
  clearActionError: () => void;
  closeContextMenu: (target: FileTreeContextMenuTarget) => void;
  rowProps: (treePath: string, label: string, kind: WorkspaceFileNode["kind"],
    shortcutSource?: FileTreeContextMenuTarget["shortcutSource"], createdByOperationId?: string) => React.HTMLAttributes<HTMLElement>;
  runContextAction: (failurePrefix: string, action: () => Promise<unknown>) => void;
  onStatusChange: (text: string) => void;
  requestUpload: (target: FileTreeContextMenuTarget) => void;
  uploadInputRef: RefObject<HTMLInputElement>;
  handleUploadInput: (files: readonly File[]) => void;
  dropFiles: (treePath: string, files: readonly File[]) => void;
  createEntry: (target: FileTreeContextMenuTarget, kind: "file" | "directory", name: string) => Promise<void>;
  pasteEntries: (target: FileTreeContextMenuTarget, data?: DataTransfer | null) => Promise<void>;
  copyEntryToClipboard: (target: FileTreeContextMenuTarget, cut?: boolean) => Promise<void>;
  changeEntry: (target: FileTreeContextMenuTarget, name?: string) => Promise<void>;
  copyPathToClipboard: (target: FileTreeContextMenuTarget, format: "absolute" | "relative") => Promise<void>;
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
  selectionFor,
  reconcileDirectories,
  acceptSnapshots,
  directoryVersion,
  onCommitted,
  loadDirectory,
  onStatusChange,
}: WorkspaceFileTreeContextMenuOptions): WorkspaceFileTreeContextMenuApi {
  const [contextMenu, setContextMenu] = useState<FileTreeContextMenuTarget | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const uploadTargetRef = useRef<FileTreeContextMenuTarget | null>(null);
  const reportActionError = useCallback((message: string) => {
    setActionError(message);
    onStatusChange(message);
  }, [onStatusChange]);
  const operations = useWorkspaceFileOperations({ port, workspaceId, reconcileDirectories, acceptSnapshots, directoryVersion, onCommitted, onStatusChange,
    onError: reportActionError });
  const batch = useFileBatch(port, workspaceId, operations.submit, reportActionError);

  const createEntry = async (
    target: FileTreeContextMenuTarget,
    kind: "file" | "directory",
    name: string,
  ) => {
    target.check?.();
    const directoryPath = contextTargetDirectory(target);
    await operations.submit(directoryPath, { kind: "create", name, entryKind: kind }, target.createdByOperationId);
  };

  const pasteEntries = async (
    target: FileTreeContextMenuTarget,
    data?: DataTransfer | null,
  ) => {
    const directoryPath = contextTargetDirectory(target);
    const { text, html } = await readFileClipboard(data);
    target.check?.();
    const sourcePaths = parseClipboardFilePaths(text);
    const copiedEntry = matchFileClipboard(text, html);
    try {
      const source = sourcePaths.length === 1 ? sourcePaths[0] : null;
      if (copiedEntry && copiedEntry.workspaceId === workspaceId && !target.createdByOperationId
        && copiedEntry.sources.every(item => resourceFileRootUri(item.uri)?.includes("/resources/files/"))) {
        await batch.place(copiedEntry.sources, copiedEntry.cut ? "move" : "copy", directoryPath);
        return;
      }
      if (copiedEntry?.cut) throw new Error(t(target.createdByOperationId
        ? "fileTree.relocation.existingDestination" : "fileTree.paste.crossWorkspaceMove"));
      const sourceOwner = source && serverFileSourceOwner(source);
      if (source && sourceOwner && sourceOwner !== workspaceId) {
        await operations.submit(directoryPath, { kind: "serverTransfer", source }, target.createdByOperationId);
        return;
      }
      if (copiedEntry && copiedEntry.workspaceId !== workspaceId) throw new Error(t("fileTree.paste.crossWorkspaceCopy"));
      await operations.submit(directoryPath, { kind: "paste", sourcePaths }, target.createdByOperationId);
    } catch (error) {
      await loadDirectory(directoryPath, true);
      throw error;
    }
  };

  const uploadEntries = async (
    target: Pick<FileTreeContextMenuTarget, "treePath" | "kind" | "createdByOperationId" | "check">,
    files: readonly File[],
  ) => {
    target.check?.();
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
    target.check?.();
    if (!canChangeEntry(target)) throw new Error(t("tree.changed"));
    if (name === target.label) return;
    await batch.place(target.sources ?? [target], name === undefined ? "delete" : "move", undefined, name);
  };

  const copyEntryToClipboard = async (target: FileTreeContextMenuTarget, cut = false) => {
    const sources = target.sources ?? [{ uri: target.uri, label: target.label, kind: target.kind }];
    if (cut) target.check?.();
    if (cut && (!workspaceId || !canChangeEntry(target))) throw new Error(t("tree.changed"));
    const versions = cut && workspaceId ? await previewWorkspaceFilePlacements(port, workspaceId,
      sources.map(item => ({ kind: "delete", name: item.label, source_path: item.uri, directory_path: parentFileTreePath(item.uri) }))) : [];
    if (cut) target.check?.();
    await writeFileClipboard(sources.map((item, index) => ({ uri: item.uri, kind: item.kind, label: item.label,
      version: versions[index]?.source_version })), workspaceId, cut);
    onStatusChange(t(cut ? "fileTree.relocation.cutReady" : "fileTree.status.fileCopied", target.label));
  };

  const copyPathToClipboard: WorkspaceFileTreeContextMenuApi["copyPathToClipboard"] = async (target, format) => {
    const text = Promise.all((target.sources ?? [target]).map(item =>
      getWorkspaceFileDisplayPath(port, workspaceId, item.uri, format === "relative"))).then(paths => paths.join("\n"));
    await copyTextToClipboardFromPromise(text);
    onStatusChange(t("fileTree.status.pathCopied", await text));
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

  const paste = (target: FileTreeContextMenuTarget, event: ClipboardEvent) => {
    event.preventDefault();
    event.stopPropagation();
    const files = filesFromClipboardData(event.clipboardData);
    runContextAction(t(files.length ? "fileTree.menu.uploadLocal" : "fileTree.menu.pasteFailed"),
      () => files.length ? uploadEntries(target, files) : pasteEntries(target, event.clipboardData));
  };

  const copyOrCut = (target: FileTreeContextMenuTarget, event: KeyboardEvent) => {
    if (event.isComposing || !(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
    const key = event.key.toLowerCase();
    if (key !== "c" && key !== "x") return;
    if (parentFileTreePath(target.treePath) === target.treePath || (key === "x" && !canChangeEntry(target))) return;
    event.preventDefault();
    event.stopPropagation();
    runContextAction(t("fileTree.menu.copyFileFailed"), () => copyEntryToClipboard(target, key === "x"));
  };

  const rowProps: WorkspaceFileTreeContextMenuApi["rowProps"] = (treePath, label, kind, shortcutSource = null, createdByOperationId) => {
    const target = (source: HTMLElement): FileTreeContextMenuTarget => ({
      ...selectionFor?.(treePath), treePath, label, kind, shortcutSource, createdByOperationId, source, anchor: source, uri: referenceForTreePath(treePath),
    });
    return {
      onContextMenu(event) {
        event.preventDefault();
        event.stopPropagation();
        setContextMenu({ ...target(event.currentTarget), anchor: { x: event.pageX, y: event.pageY } });
      },
      onKeyDown(event) {
        if (event.target !== event.currentTarget) return;
        if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
          event.preventDefault();
          event.stopPropagation();
          setContextMenu(target(event.currentTarget));
        } else copyOrCut(target(event.currentTarget), event.nativeEvent);
      },
      onPaste(event) {
        if (event.target === event.currentTarget) paste(target(event.currentTarget), event.nativeEvent);
      },
    };
  };

  useEffect(() => {
    if (!contextMenu) return;
    const view = contextMenu.source.ownerDocument.defaultView!;
    const editable = (event: Event) => (event.composedPath()[0] as Element)?.closest?.("input, textarea, [contenteditable=true]");
    const handlePaste = (event: ClipboardEvent) => {
      if (!event.defaultPrevented && !editable(event)) paste(contextMenu, event);
    };
    const handleKey = (event: KeyboardEvent) => {
      if (!event.defaultPrevented && !editable(event)) copyOrCut(contextMenu, event);
    };
    view.addEventListener("paste", handlePaste);
    view.addEventListener("keydown", handleKey);
    return () => {
      view.removeEventListener("paste", handlePaste);
      view.removeEventListener("keydown", handleKey);
    };
  }, [contextMenu, reportActionError]);

  const runContextAction = useCallback((failurePrefix: string, action: () => Promise<unknown>) => {
    setContextMenu(null);
    setActionError(null);
    void action().catch((error: unknown) => {
      reportActionError(t("fileTree.status.actionFailed", failurePrefix, errorMessage(error)));
    });
  }, [reportActionError]);

  return {
    batch, pendingCreations: operations.pendingCreations,
    contextMenu,
    actionError,
    clearActionError: () => setActionError(null),
    closeContextMenu: target => setContextMenu(current => current === target ? null : current),
    rowProps,
    runContextAction,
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
