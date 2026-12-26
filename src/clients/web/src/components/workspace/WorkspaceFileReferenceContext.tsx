import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
} from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import {
  HttpRequestError,
  createWorkspaceFileDownloadRequest,
  getWorkspaceFiles,
} from "../../api";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { getWorkspaceFileDisplayPath, getWorkspaceFileReferenceTarget, revealWorkspaceFileEntry, type WorkspaceFileDownloadTarget } from "../../api/workspaceFilesystem";
import { getFileTransferHost } from "../../utils/fileTransferHost";
import { copyTextToClipboardFromPromise } from "../../utils/clipboard";
import type { WorkspaceFileContent, WorkspaceFileNode } from "../../types/backend";
import {
  isBrowserCaptureReference,
  isExplicitWorkspaceFileTarget,
  parseWorkspaceFileReference,
  type WorkspaceFileSelection,
  type WorkspaceFileReference,
} from "../../utils/workspaceFileReferences";
import { browserCaptureDownload, readBrowserCapture } from "../../api/workspaceResources";
import { TranscriptMediaViewer } from "../chat/TranscriptMedia";
import { previewLifetime } from "../../hooks/media/preview";
import { errorMessage } from "../../utils/errorMessage";

export type ResolvedWorkspaceReference = {
  status: "resolved";
  reference: WorkspaceFileReference;
  kind: "file" | "directory" | "capture";
  rootLabel?: string;
  previewable: boolean;
  nativeReveal: boolean;
  content?: WorkspaceFileContent;
};

export type WorkspaceFileReferenceResolution =
  | ResolvedWorkspaceReference
  | { status: "missing" }
  | { status: "error"; message: string };

interface WorkspaceFileReferenceContextValue {
  apiPort: number;
  workspaceId: string | null;
  resolve: (target: string, exact?: boolean, previewText?: boolean) => Promise<WorkspaceFileReferenceResolution>;
  openReference: (target: string, options?: { exact?: boolean; allowDownload?: boolean; signal?: AbortSignal }) => Promise<WorkspaceFileReferenceResolution>;
  openInEditor: (reference: WorkspaceFileReference) => void | Promise<void>;
  copyReferenceUri: (reference: WorkspaceFileReference, includeSelection?: boolean) => Promise<void>;
  copyReferencePath: (path: string, relative: boolean) => Promise<void>;
  revealInFiles: (target: ResolvedWorkspaceReference) => void;
  revealNative: (path: string) => Promise<void>;
  openInFiles: (reference: WorkspaceFileReference) => Promise<void>;
  openBrowser?: (url: string) => Promise<void>;
  download: (target: WorkspaceFileDownloadTarget) => Promise<void>;
  downloadReference: (target: ResolvedWorkspaceReference) => Promise<void>;
}

type WorkspaceFilePathLookup =
  | { status: "found"; path: string }
  | { status: "missing" }
  | { status: "ambiguous" };

const MAX_FILE_TREE_DIRECTORIES = 256;

async function findUniqueWorkspaceFilePath(
  apiPort: number,
  workspaceId: string | null,
  referencePath: string,
): Promise<WorkspaceFilePathLookup> {
  const normalizedReferencePath = referencePath.replace(/^\.\//, "");
  const pathSegments = normalizedReferencePath.split("/").filter(Boolean);
  const fileName = pathSegments[pathSegments.length - 1] ?? "";
  const directories = [{ path: "", depth: 0, relativePath: "" }];
  const matches: string[] = [];
  let visitedDirectories = 0;

  while (directories.length > 0) {
    const directory = directories.shift();
    if (!directory) break;
    visitedDirectories += 1;
    if (visitedDirectories > MAX_FILE_TREE_DIRECTORIES) {
      return { status: "ambiguous" };
    }

    let cursor: string | null = null;
    do {
      let listing;
      try {
        listing = await getWorkspaceFiles(
          apiPort,
          directory.path,
          workspaceId,
          undefined,
          { cursor },
        );
      } catch (error: unknown) {
        // 会话运行时目录可能在递归查找期间被创建、压缩或回收；已经消失的
        // 目录不是工作区文件引用错误。其它 HTTP/网络错误仍交给调用方展示。
        if (error instanceof HttpRequestError && error.status === 404) {
          break;
        }
        throw error;
      }
      for (const node of listing.items as WorkspaceFileNode[]) {
        const relativePath = [directory.relativePath, node.name].filter(Boolean).join("/");
        if (node.kind === "directory") {
          if (directory.depth < 12) {
            directories.push({ path: node.path, depth: directory.depth + 1, relativePath });
          }
        } else if (
          node.name === fileName
          && (
            !normalizedReferencePath.includes("/")
            || relativePath === normalizedReferencePath
            || relativePath.endsWith(`/${normalizedReferencePath}`)
          )
        ) {
          matches.push(node.path);
          if (matches.length > 1) return { status: "ambiguous" };
        }
      }
      cursor = listing.next_cursor ?? null;
    } while (cursor);
  }

  return matches[0]
    ? { status: "found", path: matches[0] }
    : { status: "missing" };
}

const WorkspaceFileReferenceContext = createContext<WorkspaceFileReferenceContextValue | null>(
  null,
);

/** 用户发起的所有动作共用相对简写解析，显式目标不改投。 */
async function lookupReference<T>(
  apiPort: number, workspaceId: string, path: string, exact: boolean,
  read: (path: string) => Promise<T>,
): Promise<T> {
  try {
    return await read(path);
  } catch (error) {
    if (exact || !(error instanceof HttpRequestError && error.status === 404)
        || isExplicitWorkspaceFileTarget(path) || path.includes("\\")
        || path.split("/").includes("..")) throw error;
    const lookup = await findUniqueWorkspaceFilePath(apiPort, workspaceId, path);
    if (lookup.status === "missing") throw error;
    if (lookup.status === "ambiguous") throw new Error(t("workspace.fileReference.ambiguousName", path));
    return read(lookup.path);
  }
}

function CaptureViewer({ port, workspace, uri, onClose }: {
  port: number; workspace: string; uri: string; onClose: () => void;
}) {
  const [source, setSource] = React.useState<string>();
  const [error, setError] = React.useState<string>();
  useEffect(() => {
    const preview = previewLifetime(port, workspace, cause => {
      setSource(undefined);
      setError(errorMessage(cause));
    });
    void readBrowserCapture(port, workspace, uri, preview.signal).then(blob => {
      setSource(preview.display(blob));
    }).catch(cause => { if (!preview.signal.aborted) setError(errorMessage(cause)); });
    return preview.close;
  }, [port, workspace, uri]);
  return <TranscriptMediaViewer kind={uri.endsWith(".webm") ? "video" : "image"}
    name={uri.slice(uri.lastIndexOf("/") + 1)} source={source} error={error} onClose={onClose} />;
}

export function WorkspaceFileReferenceProvider({
  apiPort,
  workspaceId,
  onOpenInEditor,
  onOpenInFiles,
  onRevealInFiles,
  onCopyUri,
  onOpenBrowser,
  children,
}: {
  apiPort: number;
  workspaceId: string | null;
  onOpenInEditor: (reference: WorkspaceFileReference) => void | Promise<void>;
  onOpenInFiles: (content: WorkspaceFileContent, reference: WorkspaceFileReference) => void;
  onRevealInFiles: (target: { path: string; rootLabel?: string; directory: boolean }) => void;
  onCopyUri: (path: string, selection?: WorkspaceFileSelection) => Promise<void>;
  onOpenBrowser?: (url: string) => Promise<void>;
  children: React.ReactNode;
}) {
  const [capture, setCapture] = React.useState<{ uri: string; workspaceId: string | null; apiPort: number }>();
  useEffect(() => setCapture(undefined), [workspaceId, apiPort]);
  const resolve = useCallback(
    async (target: string, exact = false, previewText = true): Promise<WorkspaceFileReferenceResolution> => {
      if (!workspaceId) return { status: "error", message: t("workspace.fileReference.missingWorkspace") };
      try {
        const reference = parseWorkspaceFileReference(target);
        if (!reference) return { status: "missing" };
        if (isBrowserCaptureReference(reference.path)) {
          return { status: "resolved", kind: "capture", previewable: true, nativeReveal: false, reference };
        }
        const entry = await lookupReference(apiPort, workspaceId, reference.path, exact,
          path => getWorkspaceFileReferenceTarget(apiPort, path, workspaceId, previewText));
        if (entry.kind !== "file" && entry.kind !== "directory") {
          throw new Error(t("chat.file.invalidTarget", target));
        }
        return { status: "resolved", kind: entry.kind, previewable: entry.previewable,
          nativeReveal: entry.native_reveal, rootLabel: entry.root_label, content: entry.preview,
          reference: { ...reference, path: entry.path, selection: entry.kind === "directory" ? null : reference.selection } };
      } catch (error: unknown) {
        return !exact && error instanceof HttpRequestError && error.status === 404
          ? { status: "missing" }
          : { status: "error", message: errorMessage(error) };
      }
    },
    [apiPort, workspaceId],
  );

  const download = useCallback((target: WorkspaceFileDownloadTarget) =>
    getFileTransferHost().downloadWorkspaceFile(createWorkspaceFileDownloadRequest(
      apiPort, target.path, target.name, gatewayWorkspaceKey(target),
    )), [apiPort]);

  const downloadReference = useCallback(async ({ kind, reference: { path } }: ResolvedWorkspaceReference) => {
    if (!workspaceId) throw new Error(t("workspace.fileReference.missingWorkspace"));
    if (kind === "capture") {
      await getFileTransferHost().downloadWorkspaceFile(browserCaptureDownload(apiPort, workspaceId, path));
      return;
    }
    const segment = decodeURIComponent(path.slice(path.lastIndexOf("/") + 1));
    await getFileTransferHost().downloadWorkspaceFile(createWorkspaceFileDownloadRequest(
      apiPort, path, kind === "directory" ? `${segment}.zip` : segment, workspaceId));
  }, [apiPort, workspaceId]);
  const revealInFiles = useCallback(({ kind, rootLabel, reference }: ResolvedWorkspaceReference) => {
    onRevealInFiles({ path: reference.path, rootLabel, directory: kind === "directory" });
  }, [onRevealInFiles]);

  const openIntent = useRef(0);
  useEffect(() => () => { openIntent.current++; }, [workspaceId, apiPort]);
  const openReference = useCallback(async (target: string,
    { exact, allowDownload, signal }: { exact?: boolean; allowDownload?: boolean; signal?: AbortSignal } = {}) => {
    const intent = ++openIntent.current;
    const result = await resolve(target, exact);
    if (openIntent.current !== intent || signal?.aborted || result.status !== "resolved") return result;
    if (result.kind === "capture") setCapture({ uri: result.reference.path, workspaceId, apiPort });
    else if (result.kind === "directory") revealInFiles(result);
    else if (result.content) onOpenInFiles(result.content, result.reference);
    else if (allowDownload && !result.previewable) await downloadReference(result);
    return result;
  }, [apiPort, workspaceId, downloadReference, onOpenInFiles, revealInFiles, resolve]);
  const value = useMemo(() => ({
    apiPort, workspaceId, resolve, openReference, openInEditor: onOpenInEditor, download, downloadReference, revealInFiles,
    openBrowser: onOpenBrowser,
    copyReferenceUri: (reference: WorkspaceFileReference, includeSelection?: boolean) =>
      onCopyUri(reference.path, includeSelection ? reference.selection ?? undefined : undefined),
    copyReferencePath: (path: string, relative: boolean) =>
      copyTextToClipboardFromPromise(getWorkspaceFileDisplayPath(apiPort, workspaceId, path, relative)),
    revealNative: async (path: string) => { await revealWorkspaceFileEntry(apiPort, path, workspaceId); },
    openInFiles: async (reference: WorkspaceFileReference) => {
      const intent = ++openIntent.current;
      if (!workspaceId) throw new Error(t("workspace.fileReference.missingWorkspace"));
      const target = await getWorkspaceFileReferenceTarget(apiPort, reference.path, workspaceId, true);
      if (!target.preview) throw new Error(t("chat.file.notPreviewable", reference.path));
      if (intent === openIntent.current) onOpenInFiles(target.preview, reference);
    },
  }), [apiPort, workspaceId, resolve, openReference, onOpenInEditor, onOpenBrowser, onCopyUri, onOpenInFiles,
    download, downloadReference, revealInFiles]);
  return (
    <WorkspaceFileReferenceContext.Provider value={value}>
      {children}
      {workspaceId && capture?.workspaceId === workspaceId && capture.apiPort === apiPort && <CaptureViewer key={capture.uri} port={apiPort} workspace={workspaceId}
        uri={capture.uri} onClose={() => setCapture(undefined)} />}
    </WorkspaceFileReferenceContext.Provider>
  );
}

export function useWorkspaceFileReferenceContext() {
  return useContext(WorkspaceFileReferenceContext);
}
