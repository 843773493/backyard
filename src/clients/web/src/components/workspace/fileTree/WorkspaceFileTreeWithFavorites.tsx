import { useEffect, useRef, useState } from "react";
import { DEFAULT_BACKEND_PORT } from "../../../api";
import {
  addSessionFileTreeShortcut,
  addWorkspaceFileShortcut,
  getSessionFileTreeSettings,
  getWorkspaceFileShortcuts,
  removeSessionFileTreeShortcut,
  removeWorkspaceFileShortcut,
} from "../../../api/workspaceFilesystem";
import type { FileTreeShortcut } from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import { t } from "../../../../../shared/core/i18n/index.js";
import WorkspaceFileTree, { type WorkspaceFileTreeProps } from "./WorkspaceFileTree";

interface WorkspaceFileTreeWithFavoritesProps extends Omit<WorkspaceFileTreeProps, "shortcutControls"> {
  sessionId?: string;
  settingsVersion?: number;
}

/** 宿主按工作区／会话身份挂载，收藏只写入对应 owner。 */
export default function WorkspaceFileTreeWithFavorites({
  sessionId, settingsVersion = 0, ...tree
}: WorkspaceFileTreeWithFavoritesProps) {
  const { active, apiPort, workspaceId, onStatusChange } = tree;
  const port = apiPort ?? DEFAULT_BACKEND_PORT;
  const [entries, setEntries] = useState<readonly FileTreeShortcut[]>();
  const [error, setError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  const mutation = useRef(Promise.resolve());
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setError(null);
    const timer = window.setTimeout(() => {
      const pendingWrite = mutation.current;
      const request = pendingWrite.then(() => sessionId
        ? getSessionFileTreeSettings(port, sessionId, workspaceId, controller.signal).then(result => result.session_shortcuts)
        : getWorkspaceFileShortcuts(port, workspaceId, controller.signal));
      void request.then(result => {
        if (!controller.signal.aborted && pendingWrite === mutation.current) setEntries(result);
      }).catch((failure: unknown) => {
        if (controller.signal.aborted || pendingWrite !== mutation.current) return;
        const message = errorMessage(failure);
        setError(message);
        onStatusChange(t("fileTree.status.shortcutLoadFailed", message));
      });
    }, sessionId ? 200 : 0);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [active, port, sessionId, workspaceId, settingsVersion, retry, onStatusChange]);

  const update = (write: () => Promise<FileTreeShortcut[]>, message: string) => {
    const operation = mutation.current.then(async () => {
      setEntries(await write());
      onStatusChange(message);
    });
    mutation.current = operation.catch(() => { /* 失败由本次菜单操作展示，后续操作继续。 */ });
    return operation;
  };

  return <WorkspaceFileTree {...tree} shortcutControls={{
    scope: sessionId ? "session" : "workspace",
    entries,
    error,
    retry: () => setRetry(value => value + 1),
    add: (path, label) => update(() => sessionId
      ? addSessionFileTreeShortcut(port, sessionId, { path, label }, workspaceId).then(result => result.session_shortcuts)
      : addWorkspaceFileShortcut(port, { path, label }, workspaceId),
    t(sessionId ? "fileTree.shortcut.sessionAdded" : "fileTree.shortcut.workspaceAdded", label)),
    remove: path => update(() => sessionId
      ? removeSessionFileTreeShortcut(port, sessionId, path, workspaceId).then(result => result.session_shortcuts)
      : removeWorkspaceFileShortcut(port, path, workspaceId),
    t(sessionId ? "fileTree.shortcut.sessionRemoved" : "fileTree.shortcut.workspaceRemoved", path)),
  }} />;
}
