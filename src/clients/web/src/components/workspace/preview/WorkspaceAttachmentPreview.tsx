import PathLabel from '../../feedback/PathLabel.js';
import { ActionButton } from '../../feedback/ActionButton.js';
import ListFeedback from '../../feedback/ListFeedback.js';
import PanelFeedback from '../../feedback/PanelFeedback.js';
import React from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import {
  addSessionFileTreeShortcut,
  createWorkspaceFileDownloadRequest,
  getSessionAttachmentBlob,
  getSessionAttachmentTextPreview,
} from "../../../api";
import type { AttachmentRef } from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import { getFileTransferHost } from "../../../utils/fileTransferHost";

const MAX_TEXT_PREVIEW_CODE_UNITS = 200_000;

function attachmentName(attachment: AttachmentRef): string {
  return attachment.name || attachment.file_id || t("workspace.attachment.nameFallback");
}

function isTextContent(contentType: string): boolean {
  return contentType.startsWith("text/")
    || contentType === "application/json"
    || contentType === "application/xml";
}

export default function WorkspaceAttachmentPreview({
  attachment,
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  onDirectoryShortcutUpdated,
}: {
  attachment: AttachmentRef;
  apiPort: number;
  sessionId: string;
  threadId?: string;
  workspaceId?: string | null;
  onDirectoryShortcutUpdated?: () => void;
}): React.ReactNode {
  const [favoriteBusy, setFavoriteBusy] = React.useState(false);
  const [favoriteError, setFavoriteError] = React.useState<string | null>(null);
  const [downloadError, setDownloadError] = React.useState<string | null>(null);
  const [source, setSource] = React.useState<string | null>(null);
  const [text, setText] = React.useState<string | null>(null);
  const [truncated, setTruncated] = React.useState(false);
  const [attempt, retry] = React.useState(0);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const name = attachmentName(attachment);
  const contentType = attachment.content_type || "application/octet-stream";

  React.useEffect(() => {
    let active = true;
    const controller = new AbortController();
    let objectUrl: string | null = null;
    setSource(null);
    setText(null);
    setTruncated(false);
    setLoading(true);
    setError(null);
    setDownloadError(null);

    void (async () => {
      if (isTextContent(contentType)) {
        const preview = await getSessionAttachmentTextPreview(
          apiPort,
          sessionId,
          attachment.file_id,
          workspaceId,
          { maxCodeUnits: MAX_TEXT_PREVIEW_CODE_UNITS, signal: controller.signal },
        );
        if (!active) return;
        setText(preview.text);
        setTruncated(preview.truncated);
      } else {
        const blob = await getSessionAttachmentBlob(
          apiPort,
          sessionId,
          attachment.file_id,
          workspaceId,
          { variant: "original", signal: controller.signal },
        );
        if (!active) return;
        objectUrl = URL.createObjectURL(blob);
        setSource(objectUrl);
      }
    })().catch((reason: unknown) => {
      if (!active || (reason instanceof DOMException && reason.name === "AbortError")) {
        return;
      }
      setError(errorMessage(reason));
    }).finally(() => {
      if (active) setLoading(false);
    });

    return () => {
      active = false;
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [apiPort, attachment.file_id, contentType, sessionId, workspaceId, attempt]);

  async function downloadOriginal() {
    setDownloadError(null);
    try {
      await getFileTransferHost().downloadWorkspaceFile(createWorkspaceFileDownloadRequest(
        apiPort, attachment.file_id, name, workspaceId, { sessionId, threadId },
      ));
    } catch (reason) {
      setDownloadError(errorMessage(reason));
    }
  }

  const addDirectoryShortcut = async () => {
    if (!attachment.directory_uri) return;
    setFavoriteBusy(true);
    setFavoriteError(null);
    try {
      await addSessionFileTreeShortcut(apiPort, sessionId, {
        path: attachment.directory_uri, label: t("workspace.attachment.directoryShortcutLabel", name),
      }, workspaceId);
    } catch (reason: unknown) {
      setFavoriteError(errorMessage(reason));
    } finally {
      // 成功或响应丢失都重新读取原后端设置，不能仅在本地插入收藏。
      onDirectoryShortcutUpdated?.();
      setFavoriteBusy(false);
    }
  };

  return (
    <section className="workspace-attachment-preview panel-feedback-host" aria-busy={loading} aria-label={t("workspace.attachment.preview", name)}>
      <header className="workspace-attachment-preview-header">
        <div>
          <strong><PathLabel path={name} /></strong>
          <span>{contentType}</span>
        </div>
        {(favoriteError || downloadError) && <PanelFeedback message={[
          favoriteError && t("workspace.attachment.addDirectoryFailed", favoriteError),
          downloadError && t("fileTree.menu.downloadFailed") + " · " + downloadError,
        ].filter(Boolean).join("\n")} />}
        {attachment.directory_uri && onDirectoryShortcutUpdated ? (
          <ActionButton busy={favoriteBusy} onClick={() => void addDirectoryShortcut()}
            label={t("workspace.attachment.addDirectoryShortcut")} progress={t("workspace.attachment.addingDirectory")} />
        ) : null}
        <button type="button" className="workspace-attachment-download" onClick={() => void downloadOriginal()}>
          {t("workspace.attachment.downloadOriginal")}
        </button>
      </header>

      {error && <ListFeedback kind="error" message={t("workspace.attachment.readOriginalFailed", error)} retry={() => retry(value => value + 1)} />}
      {!loading && !error && text !== null ? (
        <div className="workspace-attachment-text-preview">
          <pre>{text}</pre>
          {truncated ? <div role="status">{t("workspace.attachment.textTruncated")}</div> : null}
        </div>
      ) : null}
      {!loading && !error && source && contentType.startsWith("image/") ? (
        <div className="workspace-attachment-media-preview">
          <img src={source} alt={name} />
        </div>
      ) : null}
      {!loading && !error && source && contentType === "application/pdf" ? (
        <iframe
          className="workspace-attachment-document-preview"
          src={source}
          title={t("workspace.attachment.pdfTitle", name)}
        />
      ) : null}
      {!loading && !error && source
        && !contentType.startsWith("image/")
        && contentType !== "application/pdf" ? (
        <div className="workspace-attachment-generic-preview">
          <span className="codicon codicon-file" aria-hidden="true" />
          <span>{t("workspace.attachment.unsupportedMime")}</span>
        </div>
      ) : null}
    </section>
  );
}
