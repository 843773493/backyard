import { useLayoutEffect, useRef, useState } from "react";
import WarmActionDialog from "../../overlays/WarmActionDialog";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";
import { t } from "../../../../../shared/core/i18n/index.js";
import type { FileTreeShortcutControls } from "./WorkspaceFileTree";
import type { FileTreeShortcut } from "../../../types/backend";
import { parentFileTreePath } from "./workspaceFileTreePaths";
import type { FileTreeContextMenuTarget, WorkspaceFileTreeContextMenuApi } from "./useWorkspaceFileTreeContextMenu";

interface WorkspaceFileTreeContextMenuProps {
  active: boolean;
  menu: WorkspaceFileTreeContextMenuApi;
  shortcuts: readonly FileTreeShortcut[];
  defaultShortcutPaths: ReadonlySet<string>;
  shortcutControls?: FileTreeShortcutControls;
  showFileTreeMenu?: ShowFileTreeMenu;
}

export interface FileTreeMenuAction {
  id: string;
  label: string;
  run: () => void;
}

export interface FileTreeMenuRequest {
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
  const [change, setChange] = useState<{ kind: "delete" | "rename"; target: FileTreeContextMenuTarget } | null>(null);
  const current = useRef(props);
  useLayoutEffect(() => { current.current = props; });

  // 菜单只随右击目标的生命周期打开，后台目录更新不会打断它的键盘焦点。
  useLayoutEffect(() => {
    const { showFileTreeMenu, shortcuts, defaultShortcutPaths, shortcutControls, menu } = current.current;
    if (!active || !target || !showFileTreeMenu) return;

    const isRoot = parentFileTreePath(target.treePath) === target.treePath;
    const root = resourceFileRootUri(target.uri);
    const canChange = root?.includes("/resources/files/") && !isRoot
      && !target.shortcutSource && !target.createdByOperationId && (target.kind === "file" || target.kind === "directory")
      && !target.uri.slice(root.length).split("/").some(part => decodeURIComponent(part).toLowerCase() === ".boxteam");
    const perform = (id: string, label: string, failure: string, run: () => Promise<unknown>): FileTreeMenuAction => ({
      id, label, run: () => menu.runContextAction(failure, run),
    });
    const report = (id: string, label: string, failure: string, run: () => Promise<unknown>): FileTreeMenuAction => ({
      id, label, run: () => menu.runStatusAction(failure, run),
    });
    const shortcutsGroup: FileTreeMenuAction[] = [];
    if (shortcutControls && target.shortcutSource) {
      const isDefault = defaultShortcutPaths.has(target.uri);
      shortcutsGroup.push(
        perform("removeShortcut", t("fileTree.menu.removeCurrentShortcut"), t("fileTree.menu.removeShortcutFailed"),
          () => shortcutControls.remove(target.uri, false)),
        report("updateDefaultShortcut", t(isDefault ? "fileTree.shortcut.removeCurrentAndDefault" : "fileTree.shortcut.addCurrentAndDefault"),
          t("fileTree.shortcut.updateCurrentAndDefaultFailed"), async () => {
            const shortcut = shortcuts.find(item => item.path === target.uri);
            if (!shortcut) {
              menu.onStatusChange(t("fileTree.shortcut.invalid", target.uri));
              return;
            }
            if (isDefault) await shortcutControls.remove(shortcut.path, true);
            else await shortcutControls.add(shortcut.path, shortcut.label, true);
          }),
      );
    } else if (shortcutControls && target.kind === "directory") {
      shortcutsGroup.push(
        perform("addShortcut", t("fileTree.menu.addToCurrentShortcuts"), t("fileTree.menu.addShortcutFailed"),
          () => shortcutControls.add(target.uri, target.label, false)),
        perform("addDefaultShortcut", t("fileTree.shortcut.addCurrentAndDefault"), t("fileTree.shortcut.addCurrentAndDefaultFailed"),
          () => shortcutControls.add(target.uri, target.label, true)),
      );
    }

    return showFileTreeMenu({
      path: target.uri, kind: target.kind, anchor: target.anchor, source: target.source,
      onHide: () => menu.closeContextMenu(target),
      groups: [
        [
          perform("createFile", t("fileTree.menu.createFile"), t("fileTree.menu.createFileFailed"), () => menu.createEntry(target, "file")),
          perform("createFolder", t("fileTree.menu.createFolder"), t("fileTree.menu.createFolderFailed"), () => menu.createEntry(target, "directory")),
          { id: "upload", label: t("fileTree.menu.uploadLocal"), run: () => menu.requestUpload(target) },
        ],
        [
          ...(!isRoot ? [report("copy", t("fileTree.menu.copy"), t("fileTree.menu.copyFileFailed"), () => menu.copyEntryToClipboard(target))] : []),
          ...(canChange ? [perform("cut", t("fileTree.relocation.cut"), t("fileTree.menu.copyFileFailed"), () => menu.copyEntryToClipboard(target, true))] : []),
          perform("paste", t(menu.copiedEntry?.cut ? "fileTree.relocation.pasteMove" : "fileTree.menu.paste"),
            t("fileTree.menu.pasteFailed"), () => menu.pasteEntries(target, menu.copiedEntry?.uri)),
          ...(canChange ? (["rename", "delete"] as const).map(kind => ({
            id: kind, label: t(kind === "delete" ? "fileTree.relocation.delete" : "fileTree.relocation.rename"),
            run: () => setChange({ kind, target }),
          })) : []),
        ],
        shortcutsGroup,
        [
          report("copyPath", t("fileTree.menu.copyPath"), t("fileTree.menu.copyPathFailed"), () => menu.copyPathToClipboard(target)),
          ...(!isRoot ? [perform("download", t("fileTree.menu.download"), t("fileTree.menu.downloadFailed"), () => menu.downloadEntry(target))] : []),
          perform("reveal", t("fileTree.menu.reveal"), t("fileTree.menu.revealFailed"), () => menu.revealEntry(target)),
          perform("refresh", t("fileTree.menu.refreshRoot"), t("fileTree.menu.refreshDirectoryFailed"), () => menu.refreshTargetDirectory(target)),
        ],
      ],
    });
  }, [target, active]);

  return change && <WarmActionDialog
    open
    title={t(change.kind === "delete" ? "fileTree.relocation.delete" : "fileTree.relocation.rename")}
    description={change.kind === "delete" ? t(change.target.kind === "directory"
      ? "fileTree.relocation.confirmDeleteDirectory" : "fileTree.relocation.confirmDeleteFile", change.target.label) : undefined}
    inputLabel={change.kind === "rename" ? t("fileTree.relocation.newName") : undefined}
    initialValue={change.kind === "rename" ? change.target.label : ""}
    inputMaxLength={255}
    confirmText={t(change.kind === "delete" ? "fileTree.relocation.delete" : "fileTree.relocation.rename")}
    danger={change.kind === "delete"}
    onClose={() => setChange(null)}
    onConfirm={name => menu.changeEntry(change.target, change.kind === "rename" ? name : undefined)}
  />;
}
