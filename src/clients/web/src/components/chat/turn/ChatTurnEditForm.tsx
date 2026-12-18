import React from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { ComposerContext } from "../../../hooks/app/appContext";
import { useAttachmentUpload } from "../../../hooks/composer/useAttachmentUpload";
import { useMessageMediaSources } from "../../../hooks/media/useMessageMediaSources";
import type { Message } from "../../../types/backend";
import type { SelectedAttachment } from "../../../utils/media/mediaAttachments";
import { buildMessageMediaItems } from "../../../utils/media/messageMedia";
import ComposerInput, { ComposerSendButton } from "../../composer/ComposerInput";
import { ComposerSkillChips, messageSkills, useComposerReferences } from "../../composer/ComposerReferences";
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
  const threadWrite = React.useContext(ComposerContext)?.threadWrite;
  // 历史校准期间可以暂停写入，但不能卸载表单丢掉用户的改稿。
  const backendBlocked = !actions.canReplay || threadWrite?.reason != null;
  const originalMedia = React.useMemo(() => buildMessageMediaItems(message.attachments ?? []), [message.attachments]);
  const retainedIds = React.useMemo(() => new Set(originalMedia.map(item => item.attachment.file_id)), [originalMedia]);
  const [content, setContent] = React.useState(message.content);
  const originalSkills = React.useMemo(() => messageSkills(message.metadata), [message.metadata]);
  const [skills, setSkills] = React.useState(originalSkills);
  const inputRef = React.useRef<HTMLTextAreaElement>(null);
  const references = useComposerReferences({ port: apiPort, workspace: workspaceId, scope: message.message_id,
    text: content, setText: setContent, skills, setSkills, anchorRef: inputRef, disabled: actions.actionRunning });
  const [attachments, setAttachments] = React.useState<SelectedAttachment[]>(() => originalMedia.map(item => ({
    ...item.attachment, mediaKind: item.kind === "audio" ? "file" : item.kind, previewUrl: "",
  })));
  const [error, setError] = React.useState("");
  const selection = useComposerSelection({
    workspaceId, sessionId: message.session_id, threadId: message.thread_id, setError,
  });
  const upload = useAttachmentUpload({
    apiPort, workspaceId, sessionId: message.session_id, threadId: message.thread_id,
    attachments, setAttachments, setError, retainedIds, requireWrite: threadWrite?.require,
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
    if (backendBlocked || selection.blocksSubmit() || actions.actionRunning) return;
    if (upload.blocksSubmit()) {
      setError(t("composer.attachments.waitForUpload"));
      return;
    }
    if (!content.trim() && attachments.length === 0) return;
    void actions.submitEdit({
      content: content.trim(),
      attachments: attachments.map(({ file_id, directory_uri, name, content_type }) =>
        ({ file_id, directory_uri, name, content_type })),
      skillRefs: skills.length !== originalSkills.length || skills.some((skill, index) => skill.id !== originalSkills[index]?.id)
        ? skills.map(skill => skill.id) : undefined,
    });
  }}>
    <ComposerInput
      inputRef={inputRef} backendBlocked={backendBlocked}
      input={{ value: content, "aria-label": t("chat.turn.edit"), autoFocus: true, disabled: actions.actionRunning,
        onChange: event => { setContent(event.target.value); references.capture(true); },
        onSelect: () => references.capture(),
        onKeyDown: event => {
          if (event.nativeEvent.isComposing || event.keyCode === 229 || references.keyDown(event)) return;
          if (event.key === "Escape" && !actions.actionRunning) {
            event.stopPropagation();
            cancel();
          }
        },
      }}
      beforeInput={references.menu}
      afterInput={<ComposerSkillChips skills={skills} disabled={actions.actionRunning}
        onRemove={id => setSkills(current => current.filter(skill => skill.id !== id))} />}
      attachments={{ attachments: items, progress: upload.progress, onRemove: upload.remove, onRetry: upload.retry }}
      onAttachFiles={files => void upload.addFiles(files)} selection={selection}
      actions={<>
        <TooltipButton type="button" className="button-with-icon composer-icon-button composer-edit-cancel"
          aria-label={cancelLabel} tooltip={cancelLabel} disabled={actions.actionRunning} onClick={cancel}>
          <span className="codicon codicon-close" aria-hidden="true" />
        </TooltipButton>
        <ComposerSendButton type="submit" label={submitLabel} aria-busy={actions.actionRunning}
          disabled={backendBlocked || actions.actionRunning || selection.blocked || upload.blocksSubmit()
            || (!content.trim() && attachments.length === 0)}>
          {actions.actionRunning ? <span className="codicon codicon-loading codicon-modifier-spin" aria-hidden="true" /> : null}
        </ComposerSendButton>
      </>} />
    {error ? <div className="chat-turn-edit-error" role="alert">{error}</div> : null}
    {actions.actionError ? <div className="chat-turn-edit-error" role="alert">{actions.actionError}</div> : null}
    <div className="chat-turn-action-warning">{t("chat.turn.rewindWarning")}</div>
  </form>;
}
