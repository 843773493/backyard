import { FileTreeOptions } from "./fileTree/FileTreePreferences";
import { t } from "../../../../shared/core/i18n/index.js";
import { useState, type ReactNode } from "react";
import type { WorkspaceFileNode } from "../../types/backend";
import WorkspaceFileTreeWithFavorites from "./fileTree/WorkspaceFileTreeWithFavorites";
import type { WorkspaceFileTreeProps, WorkspaceFileTreeReveal } from "./fileTree/WorkspaceFileTree";

export type SessionResourceTab = "files" | "tasks" | "connections" | "threads" | "teams" | "debug";

interface SessionResourcePanelProps {
  visible: boolean;
  flexRatio: number;
  tab: SessionResourceTab;
  apiPort: number;
  workspaceId: string | null;
  workspaceFileTreeReady: boolean;
  workspaceName: string;
  sessionId: string;
  extensionWindow?: boolean;
  activeFilePath: string | null;
  fileTreeReveal?: WorkspaceFileTreeReveal;
  searchOpen: boolean;
  collapseVersion: number;
  settingsVersion?: number;
  expandedFileTreePaths: string[];
  onExpandedFileTreePathsChange: (paths: string[]) => void;
  resourcePanel: ReactNode;
  threadPanel: ReactNode;
  teamPanel: ReactNode;
  attachmentPreview: ReactNode;
  runtimePreview: ReactNode;
  debugPanel: ReactNode;
  taskPanel: ReactNode;
  onToggleSearch: () => void;
  onCollapseAll: () => void;
  onOpenFile: (node: WorkspaceFileNode) => void;
  showFileTreeMenu?: import("./fileTree/WorkspaceFileTreeContextMenu").ShowFileTreeMenu;
  registerFileDropTarget?: WorkspaceFileTreeProps["registerFileDropTarget"];
  onStatusChange: (message: string) => void;
}

export default function SessionResourcePanel({
  visible,
  flexRatio,
  tab,
  apiPort,
  workspaceId,
  workspaceFileTreeReady,
  workspaceName,
  sessionId,
  extensionWindow = false,
  activeFilePath,
  fileTreeReveal,
  searchOpen,
  collapseVersion,
  settingsVersion = 0,
  expandedFileTreePaths,
  onExpandedFileTreePathsChange,
  resourcePanel,
  threadPanel,
  teamPanel,
  attachmentPreview,
  runtimePreview,
  debugPanel,
  taskPanel,
  onToggleSearch,
  onCollapseAll,
  onOpenFile,
  showFileTreeMenu,
  registerFileDropTarget,
  onStatusChange,
}: SessionResourcePanelProps) {
  const [visitedTasks, setVisitedTasks] = useState(tab === "tasks");
  if (tab === "tasks" && !visitedTasks) setVisitedTasks(true);
  return (
    <aside
      className={`thread-resource-panel${visible ? "" : " preserve-mounted-hidden"}`}
      hidden={!visible}
      style={{ flexBasis: 0, flexGrow: flexRatio }}
      data-bkyd-surface="workspace"
    >
      <div
        className={`thread-resource-view-body thread-resource-files-body${
          tab === "files" ? "" : " preserve-mounted-hidden"
        }`}
        hidden={tab !== "files"}
        data-bkyd-surface="layout"
      >
          <div className="thread-resource-files-toolbar" aria-label={t("workspace.auxiliary.fileActions")}>
            <button
              type="button"
              className={`thread-resource-icon-button${searchOpen ? " active" : ""}`}
              title={t("workspace.auxiliary.searchFiles")}
              aria-label={t("workspace.auxiliary.searchFiles")}
              onClick={onToggleSearch}
            >
              <span className="thread-resource-action-icon search" aria-hidden="true" />
            </button>
            <button
              type="button"
              className="thread-resource-icon-button"
              title={t("workspace.auxiliary.collapseAll")}
              aria-label={t("workspace.auxiliary.collapseAll")}
              onClick={onCollapseAll}
            >
              <span className="codicon codicon-collapse-all thread-resource-action-icon" aria-hidden="true" />
            </button>
            <FileTreeOptions />
          </div>
          {attachmentPreview}
          <WorkspaceFileTreeWithFavorites
            key={JSON.stringify([workspaceId, sessionId])}
            active={workspaceFileTreeReady && visible && tab === "files"}
            apiPort={apiPort}
            workspaceId={workspaceId}
            workspaceName={workspaceName}
            sessionId={sessionId}
            activeFilePath={activeFilePath}
            reveal={fileTreeReveal}
            searchOpen={searchOpen}
            collapseVersion={collapseVersion}
            settingsVersion={settingsVersion}
            expandedPaths={expandedFileTreePaths}
            onExpandedPathsChange={onExpandedFileTreePathsChange}
            onCloseSearch={onToggleSearch}
            onOpenFile={onOpenFile}
            showFileTreeMenu={showFileTreeMenu}
            registerFileDropTarget={registerFileDropTarget}
            onStatusChange={onStatusChange}
          />
      </div>
      <div
        className={`thread-resource-view-body thread-resource-runtime-body${extensionWindow ? " extension-window-body" : ""}${runtimePreview ? " has-runtime-preview" : ""}${
          tab === "connections" ? "" : " preserve-mounted-hidden"
        }`}
        hidden={tab !== "connections"}
        data-extension-region={extensionWindow ? "workspace" : undefined}
        data-bkyd-surface="layout"
      >
        {runtimePreview}
        {resourcePanel}
      </div>
      <div
        className={`thread-resource-view-body thread-resource-threads-body${tab === "threads" ? "" : " preserve-mounted-hidden"}`}
        hidden={tab !== "threads"}
        data-bkyd-surface="layout"
        role="tabpanel"
        aria-label={t("workspace.editor.threads")}
      >
        {threadPanel}
      </div>
      {tab === "teams" && <div className="thread-resource-view-body thread-resource-teams-body" data-bkyd-surface="layout"
        role="tabpanel" aria-label={t("teams.title")}>
        {teamPanel}
      </div>}
      <div
        className={`thread-resource-view-body thread-resource-tasks-body${tab === "tasks" ? "" : " preserve-mounted-hidden"}`}
        hidden={tab !== "tasks"}
        data-bkyd-surface="layout"
        role="tabpanel"
        aria-label={t("workspace.auxiliary.tasks")}
      >
        {visitedTasks || tab === "tasks" ? taskPanel : null}
      </div>
      <div
        className={`thread-resource-view-body thread-resource-debug-body${tab === "debug" ? "" : " preserve-mounted-hidden"}`}
        hidden={tab !== "debug"}
        data-bkyd-surface="layout"
      >
        {debugPanel}
      </div>
    </aside>
  );
}
