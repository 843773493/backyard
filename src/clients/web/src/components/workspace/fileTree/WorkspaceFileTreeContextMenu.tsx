import { useLayoutEffect, useRef, useState } from "react";
import WarmActionDialog from "../../overlays/WarmActionDialog";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";
import { t } from "../../../../../shared/core/i18n/index.js";
import type { FileTreeShortcutControls } from "./WorkspaceFileTree";
import type { FileTreeShortcut } from "../../../types/backend";
import { topLevelFiles } from "./useFileBatch";
import { parentFileTreePath } from "./workspaceFileTreePaths";
import { canChangeEntry, type FileTreeContextMenuTarget, type WorkspaceFileTreeContextMenuApi } from "./useWorkspaceFileTreeContextMenu";

interface WorkspaceFileTreeContextMenuProps {
  active: boolean;
  compact?: boolean;
  toggleCompact?: () => void;
  menu: WorkspaceFileTreeContextMenuApi;
  shortcuts: readonly FileTreeShortcut[];
  shortcutControls?: FileTreeShortcutControls;
  showFileTreeMenu?: ShowFileTreeMenu;
}

export interface FileTreeMenuAction {
  id: string;
  label: string;
  run: () => void;
}

export interface FileTreeMenuRequest {
  sources?: FileTreeContextMenuTarget["sources"];
  check?: () => void;
  path: string;
  kind: FileTreeContextMenuTarget["kind"];
  anchor: HTMLElement | { x: number; y: number };
  source: HTMLElement;
  groups: readonly (readonly FileTreeMenuAction[])[];
  onHide: () => void;
}

/** 宿主负责展示和关闭菜单；工作区文件树提供目标和业务操作。 */
export type ShowFileTreeMenu = (request: FileTreeMenuRequest) => () => void;

export default function WorkspaceFileTreeContextMenu(props: WorkspaceFileTreeContextMenuProps) {
  const { active, menu } = props;
  const target = menu.contextMenu;
  const [change, setChange] = useState<{ kind: "delete" | "rename" | "file" | "directory"; target: FileTreeContextMenuTarget } | null>(null);
  const current = useRef(props);
  useLayoutEffect(() => { current.current = props; });

  // 菜单只随右击目标的生命周期打开，后台目录更新不会打断它的键盘焦点。
  useLayoutEffect(() => {
    const { showFileTreeMenu, shortcuts, shortcutControls, menu } = current.current;
    if (!active || !target || !showFileTreeMenu) return;

    const isRoot = parentFileTreePath(target.treePath) === target.treePath;
    const root = resourceFileRootUri(target.uri);
    const multiple = (target.sources?.length ?? 1) > 1;
    const canChange = canChangeEntry(target);
    const perform = (id: string, label: string, failure: string, run: () => Promise<unknown>): FileTreeMenuAction => ({
      id, label, run: () => menu.runContextAction(failure, run),
    });
    const shortcutsGroup: FileTreeMenuAction[] = [];
    if (!multiple && shortcutControls && target.kind === "directory" && shortcutControls.entries) {
      const isSession = shortcutControls.scope === "session";
      const isFavorite = target.shortcutSource || shortcuts.some(item => item.path === target.uri);
      shortcutsGroup.push(isFavorite
        ? perform("removeShortcut", t(isSession ? "fileTree.menu.removeCurrentShortcut" : "fileTree.menu.removeWorkspaceShortcut"),
          t("fileTree.menu.removeShortcutFailed"), () => shortcutControls.remove(target.uri))
        : perform("addShortcut", t(isSession ? "fileTree.menu.addToCurrentShortcuts" : "fileTree.menu.addWorkspaceShortcut"),
          t("fileTree.menu.addShortcutFailed"), () => shortcutControls.add(target.uri, target.label)));
    }

    return showFileTreeMenu({
      check: target.check, sources: target.sources, path: target.uri, kind: target.kind, anchor: target.anchor, source: target.source,
      onHide: () => menu.closeContextMenu(target),
      groups: [
        multiple ? [] : [
          { id: "createFile", label: t("fileTree.menu.createFile"), run: () => setChange({ kind: "file", target }) },
          { id: "createFolder", label: t("fileTree.menu.createFolder"), run: () => setChange({ kind: "directory", target }) },
          { id: "upload", label: t("fileTree.menu.uploadLocal"), run: () => menu.requestUpload(target) },
        ],
        [
          ...(!isRoot ? [perform("copy", t("fileTree.menu.copy"), t("fileTree.menu.copyFileFailed"), () => menu.copyEntryToClipboard(target))] : []),
          ...(canChange ? [perform("cut", t("fileTree.relocation.cut"), t("fileTree.menu.copyFileFailed"), () => menu.copyEntryToClipboard(target, true))] : []),
          ...(multiple ? [] : [perform("paste", t("fileTree.menu.paste"),
            t("fileTree.menu.pasteFailed"), () => menu.pasteEntries(target))]),
          ...(canChange ? (["rename", "delete"] as const).filter(kind => !multiple || kind === "delete").map(kind => ({
            id: kind, label: t(kind === "delete" ? "fileTree.relocation.delete" : "fileTree.relocation.rename"),
            run: () => setChange({ kind, target }),
          })) : []),
        ],
        [
          ...(current.current.toggleCompact && !multiple && target.kind === "directory" ? [{ id: "compactFolders",
            label: t(current.current.compact ? "tree.expanded" : "tree.compact"), run: current.current.toggleCompact }] : []),
          ...(target.toggle ? [{ id: "toggleSelection", label: t(target.selected ? "tree.remove" : "tree.add"), run: target.toggle }] : []),
          ...(menu.batch.canUndo ? [perform("undo", t("tree.undoFile"), t("tree.undoFile"), menu.batch.undo)] : []),
        ],
        shortcutsGroup,
        [
          perform("copyAbsolutePath", t("fileTree.menu.copyAbsolutePath"), t("fileTree.menu.copyPathFailed"), () => menu.copyPathToClipboard(target, "absolute")),
          ...(root?.startsWith("backyard://workspace/") && root.includes("/resources/files/root")
            ? [perform("copyRelativePath", t("fileTree.menu.copyRelativePath"), t("fileTree.menu.copyPathFailed"), () => menu.copyPathToClipboard(target, "relative"))] : []),
        ],
        multiple ? [] : [
          ...(!isRoot ? [perform("download", t("fileTree.menu.download"), t("fileTree.menu.downloadFailed"), () => menu.downloadEntry(target))] : []),
          perform("reveal", t("fileTree.menu.reveal"), t("fileTree.menu.revealFailed"), () => menu.revealEntry(target)),
          perform("refresh", t(target.kind === "directory" ? "fileTree.menu.refreshDirectory" : "fileTree.menu.refreshParentDirectory"), t("fileTree.menu.refreshDirectoryFailed"), () => menu.refreshTargetDirectory(target)),
        ],
      ],
    });
  }, [target, active]);

  if (!change) return null;
  const deletion = topLevelFiles(change.target.sources ?? [change.target]);
  const title = t(change.kind === "delete" ? "fileTree.relocation.delete" : change.kind === "rename"
    ? "fileTree.relocation.rename" : change.kind === "file" ? "fileTree.menu.createFile" : "fileTree.menu.createFolder");
  const inputLabel = change.kind === "delete" ? undefined : t(change.kind === "rename"
    ? "fileTree.relocation.newName" : change.kind === "file" ? "fileTree.create.fileName" : "fileTree.create.directoryName");
  return <WarmActionDialog
    open
    title={title}
    description={change.kind === "delete" ? deletion.length > 1 ? t("tree.deleteMany", deletion.length) : t(deletion[0].kind === "directory"
      ? "fileTree.relocation.confirmDeleteDirectory" : "fileTree.relocation.confirmDeleteFile", deletion[0].label) : undefined}
    inputLabel={inputLabel}
    initialValue={change.kind === "rename" ? change.target.label : ""}
    inputMaxLength={255}
    confirmText={title}
    danger={change.kind === "delete"}
    onClose={() => setChange(null)}
    onConfirm={name => change.kind === "file" || change.kind === "directory"
      ? menu.createEntry(change.target, change.kind, name)
      : menu.changeEntry(change.target, change.kind === "rename" ? name : undefined)}
  >{change.kind === "delete" && deletion.length > 1 && <ul className="tree-file-results workspace-dialog-wide">
    {deletion.map(item => <li key={item.uri}>{item.uri}</li>)}
  </ul>}</WarmActionDialog>;
}
