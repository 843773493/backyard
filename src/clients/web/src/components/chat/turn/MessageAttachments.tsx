import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import type { AttachmentRef } from "../../../types/backend";
import TooltipButton from "../../overlays/TooltipButton";
import { TranscriptEditorContext, useChatItemMenu, type ChatItemMenuAction } from "../itemContextMenu";
import { TranscriptMediaViewer } from "../TranscriptMedia";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";
import { useMessageMediaSources } from "../../../hooks/media/useMessageMediaSources";
import {
  buildMessageMediaItems,
  type MessageMediaItem,
  type MessageMediaKind,
  type MessageAttachment,
} from "../../../utils/media/messageMedia";

function fallbackLabel(kind: MessageMediaKind): string {
  if (kind === "image") {
    return "IMG";
  }
  if (kind === "audio") {
    return "AUDIO";
  }
  if (kind === "video") {
    return "VIDEO";
  }
  return "FILE";
}

function AttachmentViewer({ item, kind, images, apiPort, sessionId, workspaceId, onMove, onClose }: {
  item: MessageMediaItem;
  kind: Exclude<MessageMediaKind, "file">;
  images: MessageMediaItem[];
  apiPort: number;
  sessionId: string;
  workspaceId?: string | null;
  onMove: (item: MessageMediaItem) => void;
  onClose: () => void;
}) {
  const selected = React.useMemo(() => [item], [item]);
  const { sources, errors } = useMessageMediaSources(selected, apiPort, sessionId, workspaceId, "original");
  const index = images.indexOf(item);
  return <TranscriptMediaViewer kind={kind} name={item.name} source={sources.get(item.id)}
    error={errors.get(item.id)} onClose={onClose} gallery={index >= 0 && images.length > 1 ? {
      index, count: images.length, move: step => onMove(images[(index + step + images.length) % images.length]),
    } : undefined} />;
}

function AttachmentCard({ item, source, error, reload, onPreview, onOpenAttachment }: {
  item: MessageMediaItem;
  source?: string;
  error?: string;
  reload: () => void;
  onPreview: (item: MessageMediaItem) => void;
  onOpenAttachment?: (attachment: AttachmentRef) => void;
}) {
  const editor = React.useContext(TranscriptEditorContext);
  const unavailable = item.attachment.availability === "unavailable";
  const media = item.kind !== "file";
  const thumbnail = item.kind === "image" && source;
  const preview = () => onPreview(item);
  const openInFiles = () => onOpenAttachment?.(item.attachment);
  const menu = useChatItemMenu(() => {
    const actions: ChatItemMenuAction[] = [];
    if (media) actions.push({ id: "previewMedia", label: t("chat.media.previewMenu"),
      tooltip: t("chat.media.preview", item.name), run: preview });
    if (editor && resourceFileRootUri(item.attachment.file_id)) actions.push({
      id: "openInEditor", label: t("chat.itemMenu.openInEditor"),
      tooltip: t("chat.itemMenu.openInEditorHint", item.name), run: () => editor.openAttachment(item.attachment),
    });
    if (onOpenAttachment) actions.push({
      id: "openInFiles", label: t("chat.itemMenu.openInFiles"),
      tooltip: t("chat.itemMenu.openInFilesHint", item.name), run: openInFiles,
    });
    return actions;
  }, !unavailable);
  const action = media ? preview : openInFiles;
  const label = media ? t("chat.media.preview", item.name) : t("chat.media.open", item.name);
  const disabled = unavailable || (!media && !onOpenAttachment);

  return <article className={`message-attachment is-${item.kind}`} data-availability={item.attachment.availability ?? undefined}>
    <TooltipButton type="button" className={thumbnail ? "message-attachment-preview-button" : "message-attachment-open-button"}
      {...menu} tooltip={label} aria-label={label} onClick={action} disabled={disabled}>
      {thumbnail ? <>
        <img src={source} alt={item.name} className="message-attachment-thumb" />
        <span className="message-attachment-open-hint" aria-hidden="true">
          <span className="codicon codicon-screen-full" />
        </span>
      </> : <span className="message-attachment-icon" aria-hidden="true">{fallbackLabel(item.kind)}</span>}
    </TooltipButton>
    <TooltipButton type="button" className="message-attachment-name-button" {...menu}
      onClick={action} disabled={disabled} tooltip={item.name}>
      <span className="message-attachment-name">{item.name}</span>
    </TooltipButton>
    {unavailable ? <span role="status">{t("chat.media.attachmentUnavailable")}</span> : null}
    {error && !unavailable ? <TooltipButton type="button" className="message-attachment-error"
      tooltip={failureSummary(error)} onClick={reload}>{t("chat.media.reload")}</TooltipButton> : null}
  </article>;
}

export default function MessageAttachments({ attachments, apiPort, sessionId, workspaceId, onOpenAttachment }: {
  attachments: MessageAttachment[];
  apiPort: number;
  sessionId: string;
  workspaceId?: string | null;
  onOpenAttachment?: (attachment: AttachmentRef) => void;
}): React.ReactNode {
  const items = React.useMemo(() => buildMessageMediaItems(attachments), [attachments]);
  const { sources, errors, reload } = useMessageMediaSources(items, apiPort, sessionId, workspaceId);
  const [viewerId, setViewerId] = React.useState<string>();
  const selected = items.find(item => item.id === viewerId && item.attachment.availability !== "unavailable");
  const openViewer = (item: MessageMediaItem) => setViewerId(item.id);
  if (items.length === 0) return null;

  return <div className="message-attachments" aria-label={t("chat.media.attachments")}>
    {items.map(item => <AttachmentCard key={item.id} item={item} source={sources.get(item.id)} error={errors.get(item.id)}
      reload={reload} onPreview={openViewer} onOpenAttachment={onOpenAttachment} />)}
    {selected && selected.kind !== "file" ? <AttachmentViewer item={selected} kind={selected.kind} apiPort={apiPort} sessionId={sessionId}
      workspaceId={workspaceId} images={items.filter(item => item.kind === "image" && item.attachment.availability !== "unavailable")}
      onMove={openViewer} onClose={() => setViewerId(undefined)} /> : null}
  </div>;
}
