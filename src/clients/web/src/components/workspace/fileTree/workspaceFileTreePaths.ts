import { t } from "../../../../../shared/core/i18n/index.js";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";

/** 仅供展示。工作区路径以名称标明来源，文件系统根标签由目标机器提供。 */
export function fileTreePathLabel(uri: string, rootLabel: string): string {
  const root = resourceFileRootUri(uri);
  if (!root || uri === root) return rootLabel;
  const path = decodeURIComponent(uri.slice(root.length + 1));
  if (rootLabel.endsWith("\\")) return rootLabel + path.replaceAll("/", "\\");
  if (rootLabel.endsWith("/")) return rootLabel + path;
  return rootLabel ? `${rootLabel} › ${path}` : path;
}

// 这里只操作后端已通过 grammar 的 URI；不解析原生目标机器路径。
export function parentFileTreePath(uri: string): string {
  const root = resourceFileRootUri(uri);
  if (root === null) return "";
  if (root === uri) return uri;
  return uri.slice(0, uri.lastIndexOf("/"));
}

/** 记住子目录的展开状态，书签可作为独立显示根。 */
export function isExpandedBranch(
  path: string,
  expanded: ReadonlySet<string>,
  shortcutRoots: ReadonlySet<string>,
): boolean {
  for (let child = path; child;) {
    if (!expanded.has(child)) return false;
    if (shortcutRoots.has(child)) return true;
    const parent = parentFileTreePath(child);
    if (parent === child) break;
    child = parent;
  }
  return true;
}

export function changedPathToTreePath(uri: string): string {
  if (!uri.startsWith("backyard://")) throw new Error(t("fileTree.errors.changeMissingUri"));
  return uri;
}

export function isTreePathInside(candidate: string, ancestor: string): boolean {
  return candidate === ancestor || Boolean(ancestor && candidate.startsWith(ancestor + "/"));
}

export function shortWorkspaceLabel(_workspaceRoot: string | null, workspaceName: string | null): string {
  return workspaceName || t("fileTree.workspaceFallback");
}

export function referenceForTreePath(uri: string): string {
  if (!uri.startsWith("backyard://")) throw new Error(t("fileTree.errors.resourceUriUnavailable"));
  return uri;
}

export function parseClipboardFilePaths(text: string): [string, ...string[]] {
  const parseFileUri = (raw: string): string => {
    let url: URL;
    try {
      url = new URL(raw);
    } catch (error) {
      throw new Error(t("fileTree.clipboard.fileUriUnparseable", raw), { cause: error });
    }
    let decodedPath: string;
    try {
      decodedPath = decodeURIComponent(url.pathname);
    } catch (error) {
      throw new Error(t("fileTree.clipboard.fileUriInvalidEscape", raw), { cause: error });
    }
    // 空字符会让下游后端路径解析与文件系统调用只看到截断后的前缀，必须在入口拒绝。
    if (decodedPath.includes("\0")) {
      throw new Error(t("fileTree.clipboard.pathContainsNull", raw));
    }
    if (url.hostname) {
      return `//${url.hostname}${decodedPath}`;
    }
    return /^\/[A-Za-z]:\//.test(decodedPath)
      ? decodedPath.slice(1)
      : decodedPath;
  };
  const paths = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => (
      line
      && line !== "copy"
      && line !== "cut"
      && !line.startsWith("#")
    ))
    .map((line) => {
      const unquoted = line.length >= 2 && line.startsWith('"') && line.endsWith('"')
        ? line.slice(1, -1)
        : line;
      if (/^file:\/\//i.test(unquoted)) {
        return parseFileUri(unquoted);
      }
      if (unquoted.startsWith("backyard://")) return unquoted;
      if (unquoted.startsWith("/") || /^[A-Za-z]:[\\/]/.test(unquoted)) {
        return unquoted;
      }
      throw new Error(t("fileTree.clipboard.notAbsolutePath", unquoted));
    });
  if (paths.length === 0) {
    throw new Error(t("fileTree.clipboard.noPaths"));
  }
  return [...new Set(paths)] as [string, ...string[]];
}
