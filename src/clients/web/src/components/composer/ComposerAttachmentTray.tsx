import { useEffect, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";
import type { SelectedAttachment } from "../../utils/media/mediaAttachments";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { copyItemAction, useChatItemMenu } from "../chat/itemContextMenu";
import TooltipButton, { TooltipText } from "../overlays/TooltipButton";

const attachmentFileIcons = new Map([
  ["pdf", "file-pdf"],
  ["txt", "file-text"], ["log", "file-text"], ["doc", "file-text"], ["docx", "file-text"],
  ["md", "markdown"], ["markdown", "markdown"],
  ["csv", "table"], ["tsv", "table"], ["xls", "table"], ["xlsx", "table"],
  ["zip", "file-zip"], ["tar", "file-zip"], ["gz", "file-zip"], ["7z", "file-zip"], ["rar", "file-zip"],
  ["json", "json"], ["xml", "file-code"], ["html", "file-code"], ["py", "file-code"], ["js", "file-code"], ["ts", "file-code"],
  ["mp3", "music"], ["wav", "music"], ["flac", "music"], ["m4a", "music"],
]);

function AttachmentPreview({ attachment, name, details }: { attachment: SelectedAttachment; name: string; details: string }) {
  const { mediaKind, previewBlob } = attachment;
  const [objectUrl, setObjectUrl] = useState("");
  useEffect(() => {
    if (!previewBlob) return;
    const url = URL.createObjectURL(previewBlob);
    setObjectUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [previewBlob]);
  const previewUrl = attachment.previewUrl || objectUrl;
  const extension = /\.([^.]+)$/.exec(name)?.[1].toLowerCase() ?? "";
  const fileIcon = attachmentFileIcons.get(extension) ?? (mediaKind === "file" ? "file" : "file-media");
  return <TooltipText className="composer-attachment-preview" tooltip={details} aria-label={name}>
    {mediaKind === "image" && previewUrl ? <img src={previewUrl} alt={name} className="composer-attachment-thumb" draggable={false} />
      : <span className="composer-attachment-file">
        <span className={`composer-attachment-file-icon codicon codicon-${fileIcon}`} aria-hidden="true" />
        <span className="composer-attachment-name">{name}</span>
      </span>}
  </TooltipText>;
}

export default function ComposerAttachmentTray({
  attachments,
  error,
  progress,
  disabled = false,
  onRemove,
  onRetry,
}: {
  attachments: SelectedAttachment[];
  error: string;
  progress: ReadonlyMap<string, number>;
  disabled?: boolean;
  onRemove: (fileId: string) => void;
  onRetry: (fileId: string) => void;
}): React.ReactNode {
  const menu = useChatItemMenu(() => error ? [copyItemAction(error)] : [], Boolean(error));
  return (
    <>
      {attachments.length > 0 && (
        <div className="composer-attachments" aria-label={t("composer.attachments.added")}>
          {attachments.map(attachment => {
            const name = attachment.name ?? t("composer.attachments.attachment");
            const details = attachment.content_type ? `${name}\n${attachment.content_type}` : name;
            const percent = progress.get(attachment.file_id) ?? 0;
            return <div key={attachment.file_id} className="composer-attachment">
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
                  onClick={() => onRetry(attachment.file_id)}><span className="codicon codicon-refresh" aria-hidden="true" />
                </TooltipButton>
                : <AttachmentPreview attachment={attachment} name={name} details={details} />}
              <TooltipButton type="button" disabled={disabled} className="composer-attachment-remove button-with-icon"
                onClick={() => onRemove(attachment.file_id)} tooltip={t("composer.attachments.remove")}
                aria-label={t("composer.attachments.removeNamed", name)}>
                <span className="codicon codicon-close" aria-hidden="true" />
              </TooltipButton>
            </div>;
          })}
        </div>
      )}
      {error && <div className="composer-attachment-error" role="alert" {...menu}>{failureSummary(error)}</div>}
    </>
  );
}
