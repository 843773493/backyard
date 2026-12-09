import { failureSummary } from "../../../../shared/core/failurePresentation";
import { useMemo, useRef } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import type {
  WorkspaceFileContent,
} from "../../types/backend";
import type { WorkspaceFileSelection } from "../../utils/workspaceFileReferences";
import { formatByteSize } from "../../utils/format";
import WorkspaceMarkdownPreview from "./preview/WorkspaceMarkdownPreview";
import WorkspaceCodePreview from "./preview/WorkspaceCodePreview";
import TooltipButton from "../overlays/TooltipButton";
import { useResourceAppearance } from "../../hooks/workspace/useResourceAppearance";
import { useTerminalFrameObservation } from "../../hooks/workspace/useTerminalFrameObservation";

export type WorkspacePreviewTab =
  | (WorkspaceFileContent & {
      previewType: "file";
      selection: WorkspaceFileSelection | null;
      fragment?: string;
    })
  | {
      previewType: "file-placeholder";
      path: string;
      name: string;
    }
  | {
      previewType: "terminal";
      path: string;
      name: string;
      scopeLabel?: string;
      terminalId: string;
      attachUrl: string;
    }
  | {
      previewType: "browser";
      path: string;
      name: string;
      scopeLabel?: string;
      browserId: string;
      attachUrl: string;
    }
;

interface WorkspaceFilePreviewAreaProps {
  visible: boolean;
  flexRatio: number;
  apiPort: number;
  workspaceId: string | null;
  workspaceName: string;
  sessionTitle: string;
  tabs: WorkspacePreviewTab[];
  activePath: string | null;
  loadingPath: string | null;
  error: string | null;
  editingPath: string | null;
  draftContent: string;
  savingPath: string | null;
  hasUnsavedEdit: boolean;
  markdownSourceVisible: boolean;
  onMarkdownSourceChange: (visible: boolean) => void;
  onBeginEdit: (path: string) => void;
  onDraftChange: (content: string) => void;
  onCancelEdit: () => void;
  onSaveEdit: () => Promise<void>;
  onOpenWorkspacePath: (path: string, fragment?: string) => Promise<void>;
  onOpenInEditor?: (path: string, selection: WorkspaceFileSelection | null) => void;
  onClose?: () => void;
}

export default function WorkspaceFilePreviewArea({
  visible,
  flexRatio,
  apiPort,
  workspaceId,
  workspaceName,
  sessionTitle,
  tabs,
  activePath,
  loadingPath,
  error,
  editingPath,
  draftContent,
  savingPath,
  hasUnsavedEdit,
  markdownSourceVisible,
  onMarkdownSourceChange,
  onBeginEdit,
  onDraftChange,
  onCancelEdit,
  onSaveEdit,
  onOpenWorkspacePath,
  onOpenInEditor,
  onClose,
}: WorkspaceFilePreviewAreaProps) {
  const activeTab = useMemo(
    () => tabs.find((tab) => tab.path === activePath) ?? tabs[0] ?? null,
    [activePath, tabs],
  );
  const runtimeFrame = useRef<HTMLIFrameElement>(null);
  const runtimeKind = activeTab?.previewType === "browser" ? "browser" : "terminal";
  const terminalUrl = visible && activeTab?.previewType === "terminal" ? activeTab.attachUrl : null;
  useResourceAppearance(runtimeFrame, visible && activeTab?.previewType === "browser" ? activeTab.attachUrl : terminalUrl, runtimeKind);
  useTerminalFrameObservation(runtimeFrame, terminalUrl);
  const showLoadingEmpty = loadingPath &&
    (!activeTab || activeTab.previewType === "file-placeholder");
  const editingActiveFile = activeTab?.previewType === "file" &&
    editingPath === activeTab.path;
  const editorBlocked = (editingActiveFile && hasUnsavedEdit) ||
    (savingPath !== null && savingPath === activeTab?.path);
  const activeEditorContent = activeTab?.previewType === "file"
    ? editingActiveFile ? draftContent : activeTab.content
    : "";
  const markdownActiveFile = activeTab?.previewType === "file" &&
    activeTab.language === "markdown";
  return (
    <section
      className={`workspace-preview-panel${visible ? "" : " preserve-mounted-hidden"}`}
      hidden={!visible}
      style={{ flexBasis: 0, flexGrow: flexRatio }}
      aria-label={t("workspace.preview.fileRegion")}
      data-bt-surface="workspace"
    >
      <div className="workspace-preview-content">
        {activeTab?.previewType === "file" ? (
          <div className="workspace-preview-toolbar workspace-file-preview-toolbar">
            <div className="workspace-preview-title-group">
              <span className="workspace-preview-title" title={activeTab.path}>
                {activeTab.name}
              </span>
              <span
                className="workspace-preview-scope"
                title={`${workspaceName || t("workspace.auxiliary.currentWorkspace")} · ${sessionTitle || t("workspace.auxiliary.currentSession")}`}
              >
                {workspaceName || t("workspace.auxiliary.currentWorkspace")} · {sessionTitle || t("workspace.auxiliary.currentSession")}
              </span>
            </div>
            <div className="workspace-preview-toolbar-actions" aria-label={t("workspace.preview.fileActions")}>
              {onClose ? <button type="button" className="auxiliary-icon-button" title={t("workspace.preview.closeFilePreview")} aria-label={t("workspace.preview.closeFilePreview")} onClick={onClose}>
                <span className="codicon codicon-close" aria-hidden="true" />
              </button> : null}
              <span className="workspace-preview-meta">
                {activeTab.language} · {formatByteSize(activeTab.size)}
              </span>
              {activeTab.language === "markdown" ? (
                <div className="workspace-preview-mode-switch" role="group" aria-label={t("workspace.preview.markdown.viewMode")}>
                  <button
                    type="button"
                    className={markdownSourceVisible ? "active" : ""}
                    aria-pressed={markdownSourceVisible}
                    onClick={() => onMarkdownSourceChange(true)}
                  >
                    {t("workspace.preview.markdown.source")}
                  </button>
                  <button
                    type="button"
                    className={!markdownSourceVisible ? "active" : ""}
                    aria-pressed={!markdownSourceVisible}
                    onClick={() => onMarkdownSourceChange(false)}
                  >
                    {t("workspace.preview.markdown.preview")}
                  </button>
                </div>
              ) : null}
              {!editingActiveFile ? (
                <button type="button" onClick={() => onBeginEdit(activeTab.path)}>
                  <span className="codicon codicon-edit" aria-hidden="true" />
                  {t("workspace.preview.editFile")}
                </button>
              ) : null}
              {editingActiveFile ? (
                <>
                  {hasUnsavedEdit ? (
                    <span className="workspace-preview-dirty-indicator">{t("workspace.preview.unsaved")}</span>
                  ) : null}
                  <button
                    type="button"
                    disabled={savingPath === activeTab.path}
                    onClick={onCancelEdit}
                  >
                    {t("workspace.preview.cancelEdit")}
                  </button>
                  <button
                    type="button"
                    className="workspace-preview-save-button"
                    disabled={!hasUnsavedEdit || savingPath === activeTab.path}
                    onClick={() => void onSaveEdit()}
                  >
                    <span
                      className={`codicon ${
                        savingPath === activeTab.path
                          ? "codicon-loading codicon-modifier-spin"
                          : "codicon-save"
                      }`}
                      aria-hidden="true"
                    />
                    {savingPath === activeTab.path ? t("workspace.preview.saving") : t("workspace.preview.save")}
                  </button>
                </>
              ) : null}
              {onOpenInEditor ? (
                <TooltipButton type="button"
                  aria-label={t("workspace.preview.openInEditor")}
                  aria-disabled={editorBlocked}
                  tooltip={t(editorBlocked ? "workspace.preview.finishEditBeforeOpening" : "workspace.preview.openInEditor")}
                  onClick={() => { if (!editorBlocked) onOpenInEditor(activeTab.path, activeTab.selection); }}
                >
                  <span className="codicon codicon-split-horizontal" aria-hidden="true" />
                </TooltipButton>
              ) : null}
            </div>
          </div>
        ) : null}
        {activeTab?.previewType === "file" ? (
          <>
            {markdownActiveFile && !markdownSourceVisible && !editingActiveFile ? (
              <WorkspaceMarkdownPreview
                apiPort={apiPort}
                workspaceId={workspaceId}
                path={activeTab.path}
                fragment={activeTab.fragment}
                content={activeEditorContent}
                onOpenWorkspacePath={onOpenWorkspacePath}
              />
            ) : <WorkspaceCodePreview
              path={activeTab.path}
              content={activeEditorContent}
              language={activeTab.language}
              readOnly={!editingActiveFile}
              selection={activeTab.selection}
              onChange={onDraftChange}
              onSave={() => {
                if (hasUnsavedEdit && savingPath !== activeTab.path) void onSaveEdit();
              }}
            />}

          </>
        ) : activeTab?.previewType === "terminal" ? (
          <iframe
            ref={runtimeFrame}
            className="workspace-preview-terminal-frame"
            src={activeTab.attachUrl}
            title={t("workspace.runtime.frameTitle", t("workspace.runtime.terminal"), activeTab.terminalId)}
          />
        ) : activeTab?.previewType === "browser" ? (
          <iframe
            ref={runtimeFrame}
            className="workspace-preview-terminal-frame workspace-preview-browser-frame"
            src={activeTab.attachUrl}
            title={t("workspace.runtime.frameTitle", t("workspace.runtime.browser"), activeTab.browserId)}
          />
        ) : (
          <div className="workspace-preview-empty">
            <span className="workspace-preview-empty-icon">▱</span>
            <span>{showLoadingEmpty ? t("workspace.preview.loadingFile") : t("workspace.preview.chooseFile")}</span>
          </div>
        )}

        {loadingPath ? (
          <div className="workspace-preview-status">{t("workspace.preview.readingFile", loadingPath)}</div>
        ) : null}
        {error ? (
          <div className="workspace-preview-error failure-summary bt-error-notice" role="alert">
            {failureSummary(error)}
          </div>
        ) : null}
      </div>
    </section>
  );
}
