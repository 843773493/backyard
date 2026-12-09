import { useEffect, useState } from "react";
import {
  DEFAULT_BACKEND_PORT,
  addSessionFileTreeShortcut,
  applyFileTreeShortcutToWorkspace,
  getSessionFileTreeSettings,
  removeSessionFileTreeShortcut,
} from "../../../api";
import type { SessionFileTreeSettings } from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import { t } from "../../../../../shared/core/i18n/index.js";
import WorkspaceFileTree, { type WorkspaceFileTreeProps } from "./WorkspaceFileTree";

export async function runCurrentAndDefaultShortcutMutation(
  updateCurrentSession: () => Promise<SessionFileTreeSettings>,
  updateWorkspaceDefault: () => Promise<SessionFileTreeSettings>,
  recoverAuthoritativeState: () => Promise<void>,
): Promise<SessionFileTreeSettings> {
  try {
    await updateCurrentSession();
    return await updateWorkspaceDefault();
  } catch (mutationError) {
    try {
      await recoverAuthoritativeState();
    } catch (recoveryError) {
      throw new AggregateError([mutationError, recoveryError], t("fileTree.shortcut.mutationAndRecoveryFailed"));
    }
    throw mutationError;
  }
}

interface SessionWorkspaceFileTreeProps extends Omit<WorkspaceFileTreeProps, "shortcutControls"> {
  sessionId: string;
  settingsVersion?: number;
}

/** 会话宿主持有快捷路径的读取、写入及失败恢复；通用文件树只消费显示数据和动作。 */
export default function SessionWorkspaceFileTree({
  sessionId, settingsVersion = 0, ...tree
}: SessionWorkspaceFileTreeProps) {
  const { apiPort, workspaceId, onStatusChange } = tree;
  const port = apiPort ?? DEFAULT_BACKEND_PORT;
  const [settings, setSettings] = useState<SessionFileTreeSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setSettings(null);
    setError(null);
    const timer = window.setTimeout(() => {
      void getSessionFileTreeSettings(port, sessionId, workspaceId, controller.signal).then(result => {
        if (!controller.signal.aborted) setSettings(result);
      }).catch((failure: unknown) => {
        if (controller.signal.aborted) return;
        const message = errorMessage(failure);
        setError(message);
        onStatusChange(t("fileTree.status.shortcutLoadFailed", message));
      });
    }, 200);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [port, sessionId, workspaceId, settingsVersion, retry, onStatusChange]);

  const recover = async () => setSettings(await getSessionFileTreeSettings(port, sessionId, workspaceId));
  return <WorkspaceFileTree {...tree} shortcutControls={{
    entries: settings?.effective_shortcuts,
    defaults: settings?.default_shortcuts,
    error,
    retry: () => setRetry(value => value + 1),
    async add(path, label, withDefault) {
      const write = () => addSessionFileTreeShortcut(port, sessionId, { path, label }, workspaceId);
      setSettings(withDefault ? await runCurrentAndDefaultShortcutMutation(write,
        () => applyFileTreeShortcutToWorkspace(port, sessionId, path, label, workspaceId), recover) : await write());
      onStatusChange(t(withDefault ? "fileTree.shortcut.addedCurrentAndDefault" : "fileTree.shortcut.sessionAdded", label));
    },
    async remove(path, withDefault) {
      const write = () => removeSessionFileTreeShortcut(port, sessionId, path, "session", workspaceId);
      setSettings(withDefault ? await runCurrentAndDefaultShortcutMutation(write,
        () => removeSessionFileTreeShortcut(port, sessionId, path, "workspace", workspaceId), recover) : await write());
      onStatusChange(t(withDefault ? "fileTree.shortcut.removedCurrentAndDefault" : "fileTree.shortcut.sessionRemoved", path));
    },
  }} />;
}
