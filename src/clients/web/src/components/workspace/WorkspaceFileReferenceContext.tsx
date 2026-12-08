import React, {
  createContext,
  useCallback,
  useContext,
  useMemo,
} from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import {
  HttpRequestError,
  createWorkspaceFileDownloadRequest,
  getWorkspaceFileContent,
  getWorkspaceFiles,
  resolveWorkspaceFileReferences,
} from "../../api";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { getWorkspaceRawFileMimeType, type WorkspaceFileDownloadTarget } from "../../api/workspaceFilesystem";
import { getFileTransferHost } from "../../utils/fileTransferHost";
import type { WorkspaceFileContent, WorkspaceFileNode } from "../../types/backend";
import {
  isExplicitWorkspaceFileTarget,
  isWorkspaceTextFilePath,
  parseWorkspaceFileReference,
  type WorkspaceFileReference,
} from "../../utils/workspaceFileReferences";
import { errorMessage } from "../../utils/errorMessage";

export type WorkspaceFileReferenceResolution =
  | {
      status: "resolved";
      reference: WorkspaceFileReference;
      content: WorkspaceFileContent;
    }
  | { status: "missing" }
  | { status: "error"; message: string };

interface WorkspaceFileReferenceContextValue {
  apiPort: number;
  workspaceId: string | null;
  resolve: (target: string, exact?: boolean) => Promise<WorkspaceFileReferenceResolution>;
  open: (
    resolution: Extract<WorkspaceFileReferenceResolution, { status: "resolved" }>,
  ) => void | Promise<void>;
  openInEditor: (target: string, exact?: boolean) => Promise<void>;
  copyReferenceUri: (target: string, exact?: boolean) => Promise<void>;
  openInFiles?: (target: string, exact?: boolean) => Promise<void>;
  download: (target: WorkspaceFileDownloadTarget) => Promise<void>;
  downloadReference: (target: string) => Promise<void>;
}

type WorkspaceFileLookup =
  | { status: "resolved"; content: WorkspaceFileContent }
  | { status: "missing" }
  | { status: "error"; message: string };

type WorkspaceFilePathLookup =
  | { status: "found"; path: string }
  | { status: "missing" }
  | { status: "ambiguous" };

const MAX_FILE_TREE_DIRECTORIES = 256;

function isProtectedWorkspaceMetadataPath(path: string): boolean {
  const normalizedPath = path.replace(/\\/g, "/").replace(/^\.\//, "");
  return normalizedPath === ".boxteam" || normalizedPath.startsWith(".boxteam/");
}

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
        if (isProtectedWorkspaceMetadataPath(relativePath)) {
          continue;
        }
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

/** 相对简写的同名查找在预览与复制中使用同一规则，显式目标不改投。 */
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

export function WorkspaceFileReferenceProvider({
  apiPort,
  workspaceId,
  onOpen,
  onOpenInFiles,
  onCopyUri,
  children,
}: {
  apiPort: number;
  workspaceId: string | null;
  onOpen: (reference: WorkspaceFileReference) => void | Promise<void>;
  onOpenInFiles?: (content: WorkspaceFileContent, reference: WorkspaceFileReference) => void;
  onCopyUri: (path: string) => Promise<void>;
  children: React.ReactNode;
}) {
  const resolve = useCallback(
    async (target: string, exact = false): Promise<WorkspaceFileReferenceResolution> => {
      if (!workspaceId) return { status: "error", message: t("workspace.fileReference.missingWorkspace") };
      let reference: WorkspaceFileReference | null;
      try {
        reference = parseWorkspaceFileReference(target);
      } catch (error: unknown) {
        return { status: "error", message: errorMessage(error) };
      }
      if (!reference) {
        return { status: "missing" };
      }
      if (!isWorkspaceTextFilePath(reference.path)) {
        return { status: "missing" };
      }
      const request = (async (): Promise<WorkspaceFileLookup> => {
          try {
            return { status: "resolved", content: await lookupReference(apiPort, workspaceId, reference.path, exact,
              path => getWorkspaceFileContent(apiPort, path, workspaceId)) };
          } catch (error: unknown) {
            return !exact && error instanceof HttpRequestError && error.status === 404
              ? { status: "missing" }
              : { status: "error", message: errorMessage(error) };
          }
        })();
      return request.then((lookup): WorkspaceFileReferenceResolution =>
        lookup.status === "resolved"
          ? { ...lookup, reference: { ...reference, path: lookup.content.path } }
          : lookup,
      );
    },
    [apiPort, workspaceId],
  );

  const open = useCallback(
    (
      resolution: Extract<
        WorkspaceFileReferenceResolution,
        { status: "resolved" }
      >,
    ) => {
      return onOpen(resolution.reference);
    },
    [onOpen],
  );

  const download = useCallback((target: WorkspaceFileDownloadTarget) =>
    getFileTransferHost().downloadWorkspaceFile(createWorkspaceFileDownloadRequest(
      apiPort, target.path, target.name, gatewayWorkspaceKey(target),
    )), [apiPort]);

  const downloadReference = useCallback(async (target: string) => {
    if (!workspaceId) throw new Error(t("workspace.fileReference.missingWorkspace"));
    const reference = parseWorkspaceFileReference(target);
    if (!reference) throw new Error(t("fileTree.menu.downloadFailed"));
    const { path } = reference;
    const segment = path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;
    const name = path.startsWith("boxteam://") ? decodeURIComponent(segment) : segment;
    // 下载使用精确目标，不读文本正文，也不进入预览的同名查找。
    await getFileTransferHost().downloadWorkspaceFile(createWorkspaceFileDownloadRequest(apiPort, path, name, workspaceId));
  }, [apiPort, workspaceId]);

  const requireTextFile = useCallback(async (target: string, exact?: boolean) => {
    const result = await resolve(target, exact);
    if (result.status === "error") throw new Error(result.message);
    if (result.status === "missing") throw new Error(t("chat.file.notFound", target));
    return result;
  }, [resolve]);
  const openInEditor = useCallback(async (target: string, exact?: boolean) => {
    if (!workspaceId) throw new Error(t("workspace.fileReference.missingWorkspace"));
    const reference = parseWorkspaceFileReference(target);
    if (!reference) throw new Error(t("chat.file.notFound", target));
    if (isWorkspaceTextFilePath(reference.path) && !exact) {
      const result = await requireTextFile(target, exact);
      await onOpen(result.reference);
      return;
    }
    const [path] = await resolveWorkspaceFileReferences(apiPort, [reference.path], workspaceId);
    await onOpen({ ...reference, path });
  }, [apiPort, onOpen, requireTextFile, workspaceId]);
  const copyReferenceUri = useCallback(async (target: string, exact = false) => {
    if (!workspaceId) throw new Error(t("workspace.fileReference.missingWorkspace"));
    const reference = parseWorkspaceFileReference(target);
    if (!reference) throw new Error(t("chat.file.notFound", target));
    // 非精确文本简写可能指向唯一同名文件，只检查响应头，不读取正文。
    const path = !exact && isWorkspaceTextFilePath(reference.path) && !isExplicitWorkspaceFileTarget(reference.path)
      ? await lookupReference(apiPort, workspaceId, reference.path, exact, async path => {
        await getWorkspaceRawFileMimeType(apiPort, path, workspaceId);
        return path;
      }) : reference.path;
    const [uri] = await resolveWorkspaceFileReferences(apiPort, [path], workspaceId);
    await onCopyUri(uri);
  }, [apiPort, onCopyUri, workspaceId]);
  const value = useMemo(() => ({
    apiPort, workspaceId, resolve, open, openInEditor, download, downloadReference, copyReferenceUri,
    openInFiles: onOpenInFiles ? async (target: string, exact?: boolean) => {
      const result = await requireTextFile(target, exact);
      onOpenInFiles(result.content, result.reference);
    } : undefined,
  }), [apiPort, workspaceId, resolve, open, openInEditor, download, downloadReference, copyReferenceUri, onOpenInFiles, requireTextFile]);
  return (
    <WorkspaceFileReferenceContext.Provider value={value}>
      {children}
    </WorkspaceFileReferenceContext.Provider>
  );
}

export function useWorkspaceFileReferenceContext() {
  return useContext(WorkspaceFileReferenceContext);
}
