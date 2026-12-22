import { useMemo } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";
import type { ComposerAttachment } from "../../state/composerDrafts/attachments";
import { useMessageMediaSources } from "../../hooks/media/useMessageMediaSources";
import TooltipButton, { TooltipText } from "../overlays/TooltipButton";
import AttachmentFileIcon from "../cards/AttachmentFileIcon";

function AttachmentPreview({ attachment, name, details, thumbnail }: {
  attachment: ComposerAttachment; name: string; details: string; thumbnail?: string;
}) {
  return <TooltipText className="composer-attachment-preview" tooltip={details} aria-label={name}>
    {thumbnail ? <img src={thumbnail} alt={name} className="composer-attachment-thumb" draggable={false} />
      : <span className="composer-attachment-file">
        <AttachmentFileIcon name={name} kind={attachment.mediaKind} />
        <span className="composer-attachment-name">{name}</span>
      </span>}
  </TooltipText>;
}

export default function ComposerAttachmentTray({
  attachments,
  apiPort,
  sessionId,
  workspaceId,
  progress,
  disabled = false,
  onRemove,
  onRetry,
}: {
  attachments: ComposerAttachment[];
  apiPort: number;
  sessionId: string | null;
  workspaceId?: string | null;
  progress: ReadonlyMap<string, number>;
  disabled?: boolean;
  onRemove: (slotId: string) => void;
  onRetry: (slotId: string) => void;
}): React.ReactNode {
  const images = useMemo(() => attachments.flatMap(attachment =>
    attachment.mediaKind === "image" && !attachment.uploadState
      ? [{ id: attachment.slotId, kind: attachment.mediaKind, attachment }] : []), [attachments]);
  const { sources, errors } = useMessageMediaSources(images, apiPort, sessionId, workspaceId);
  return (
    <>
      {attachments.length > 0 && (
        <div className="composer-attachments" aria-label={t("composer.attachments.added")}>
          {attachments.map(attachment => {
            const name = attachment.name ?? t("composer.attachments.attachment");
            const previewError = attachment.availability === "unavailable" ? t("chat.media.attachmentUnavailable")
              : sessionId ? errors.get(attachment.slotId) : undefined;
            const details = [name, attachment.content_type, previewError].filter(Boolean).join("\n");
            const percent = progress.get(attachment.file_id) ?? 0;
            return <div key={attachment.slotId} className="composer-attachment">
              {attachment.uploadState === "uploading" ? <TooltipText className="composer-attachment-preview" tooltip={details}>
                <span className="composer-attachment-progress" role="progressbar" aria-valuenow={percent}
                  aria-label={`${t("composer.attachments.uploading")} · ${name}`}
                  style={{ "--composer-upload-progress": `${percent}%` } as React.CSSProperties}>{percent}%</span>
              </TooltipText>
                : attachment.uploadState === "processing" ? <TooltipText className="composer-attachment-preview"
                  tooltip={`${t("fileTree.transfer.state.processing")}\n${details}`}>
                  <span className="codicon codicon-loading codicon-modifier-spin" role="status"
                    aria-label={t("fileTree.transfer.state.processing")} />
                </TooltipText>
                : (attachment.uploadState === "failed" || attachment.uploadState === "paused") ? <TooltipButton type="button"
                  className="composer-attachment-retry button-with-icon" disabled={disabled}
                  aria-label={t("composer.attachments.retry")} tooltip={`${t("composer.attachments.retry")}\n${details}`}
                  onClick={() => onRetry(attachment.slotId)}><span className="codicon codicon-refresh" aria-hidden="true" />
                </TooltipButton>
                : <AttachmentPreview attachment={attachment} name={name} details={details}
                  thumbnail={sessionId && attachment.availability !== "unavailable" ? sources.get(attachment.slotId) : undefined} />}
              <TooltipButton type="button" disabled={disabled} className="composer-attachment-remove button-with-icon"
                onClick={() => onRemove(attachment.slotId)} tooltip={t("composer.attachments.remove")}
                aria-label={t("composer.attachments.removeNamed", name)}>
                <span className="codicon codicon-close" aria-hidden="true" />
              </TooltipButton>
            </div>;
          })}
        </div>
      )}
    </>
  );
}
