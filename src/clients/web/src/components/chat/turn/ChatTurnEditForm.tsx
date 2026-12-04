import React from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { useAttachmentUpload } from "../../../hooks/composer/useAttachmentUpload";
import { useMessageMediaSources } from "../../../hooks/media/useMessageMediaSources";
import type { Message } from "../../../types/backend";
import { MEDIA_ONLY_PROMPT, type SelectedAttachment } from "../../../utils/media/mediaAttachments";
import { buildMessageMediaItems } from "../../../utils/media/messageMedia";
import ComposerInput, { ComposerSendButton } from "../../composer/ComposerInput";
import { useComposerSelection } from "../../composer/ComposerSelectionControls";
import TooltipButton from "../../overlays/TooltipButton";
import type { ChatTurnActions } from "./useChatTurnActions";

export default function ChatTurnEditForm({
  apiPort, workspaceId, message, actions,
}: {
  apiPort: number;
  workspaceId?: string | null;
  message: Message;
  actions: ChatTurnActions;
}) {
  const originalMedia = React.useMemo(() => buildMessageMediaItems(message.attachments ?? []), [message.attachments]);
  const retainedIds = React.useMemo(() => new Set(originalMedia.map(item => item.attachment.file_id)), [originalMedia]);
  const [content, setContent] = React.useState(message.content);
  const [attachments, setAttachments] = React.useState<SelectedAttachment[]>(() => originalMedia.map(item => ({
    ...item.attachment, mediaKind: item.kind === "audio" ? "file" : item.kind, previewUrl: "",
  })));
  const [error, setError] = React.useState("");
  const selection = useComposerSelection({
    workspaceId, sessionId: message.session_id, threadId: message.thread_id, setError,
  });
  const upload = useAttachmentUpload({
    apiPort, workspaceId, sessionId: message.session_id, threadId: message.thread_id,
    attachments, setAttachments, setError, retainedIds,
  });
  const { sources } = useMessageMediaSources(originalMedia, apiPort, message.session_id, workspaceId);
  const originalPreviews = new Map(originalMedia.map(item => [item.attachment.file_id, sources.get(item.id)]));
  const items = attachments.map(attachment => {
    const previewUrl = originalPreviews.get(attachment.file_id);
    return previewUrl ? { ...attachment, previewUrl } : attachment;
  });

  function cancel() {
    upload.clear();
    actions.cancelEditing();
  }

  const cancelLabel = t("chat.cancel");
  const submitLabel = t(actions.actionRunning ? "chat.turn.saving" : "chat.turn.continue");
  return <form className="chat-request-edit-form" onSubmit={event => {
    event.preventDefault();
    if (selection.blocksSubmit() || actions.actionRunning) return;
    if (upload.blocksSubmit()) {
      setError(t("composer.attachments.waitForUpload"));
      return;
    }
    if (!content.trim() && attachments.length === 0) return;
    void actions.executeReplay("edit_and_continue", {
      content: content.trim() || MEDIA_ONLY_PROMPT,
      attachments: attachments.map(({ file_id, directory_uri, name, content_type }) =>
        ({ file_id, directory_uri, name, content_type })),
    });
  }}>
    <ComposerInput
      input={{ value: content, "aria-label": t("chat.turn.edit"), autoFocus: true, disabled: actions.actionRunning,
        onChange: event => setContent(event.target.value),
        onKeyDown: event => {
          if (event.key === "Escape" && !actions.actionRunning) {
            event.stopPropagation();
            cancel();
          }
        },
      }}
      attachments={{ attachments: items, error, progress: upload.progress, onRemove: upload.remove, onRetry: upload.retry }}
      onAttachFiles={files => void upload.addFiles(files)} selection={selection}
      actions={<>
        <TooltipButton type="button" className="button-with-icon composer-icon-button composer-edit-cancel"
          aria-label={cancelLabel} tooltip={cancelLabel} disabled={actions.actionRunning} onClick={cancel}>
          <span className="codicon codicon-close" aria-hidden="true" />
        </TooltipButton>
        <ComposerSendButton type="submit" label={submitLabel} aria-busy={actions.actionRunning}
          disabled={actions.actionRunning || selection.blocked || upload.blocksSubmit()
            || (!content.trim() && attachments.length === 0)}>
          {actions.actionRunning ? <span className="codicon codicon-loading codicon-modifier-spin" aria-hidden="true" /> : null}
        </ComposerSendButton>
      </>} />
    <div className="chat-turn-action-warning">{t("chat.turn.rewindWarning")}</div>
  </form>;
}
