import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { nodeAttributes } from "../../../state/timeline/transcriptNodes";
import { turnUserNode } from "../transcriptItems";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import type { AttachmentRef } from "../../../types/backend";
import type { ConversationView } from "../../../types/frontend";
import { copyItemAction, forkItemActions, useChatHover, useChatItemMenu, type ChatHoverRow } from "../itemContextMenu";
import ChatTurnEditForm from "./ChatTurnEditForm";
import MessageAttachments from "./MessageAttachments";
import ProgressiveUserMessage from "./ProgressiveUserMessage";
import MessageSkillSnapshots from "./MessageSkillSnapshots";
import type { ChatTurnActions } from "./useChatTurnActions";
import type { ChatTurnHandlers } from "./types";
import { errorMessage } from "../../../utils/errorMessage";
import { formatDateTime } from "../../../utils/format";

export function ChatTurnUserSection({
  apiPort,
  workspaceId,
  conversation,
  sessionBusy,
  actions,
  onLoadAgentStateMessageRawContent,
  onOpenAttachment,
  onForkConversation,
}: Pick<ChatTurnHandlers, "onForkConversation"> & {
  apiPort: number;
  workspaceId?: string | null;
  conversation: ConversationView;
  sessionBusy: boolean;
  actions: ChatTurnActions;
  onLoadAgentStateMessageRawContent: (
    sessionId: string,
    messageId: string,
  ) => Promise<string>;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
}): React.ReactNode {
  const userMessage = conversation.userMessage;
  const userAttachments = userMessage?.attachments ?? [];
  const userMessageId = userMessage?.message_id ?? null;
  const messageItemId = typeof userMessage?.metadata?.last_item_message_id === "string"
    ? userMessage.metadata.last_item_message_id : userMessageId;
  const itemTarget = conversation.displayMode === "history" && !conversation.pending && messageItemId
    ? { messageId: messageItemId } : undefined;
  const [rawMessageContent, setRawMessageContent] = React.useState<string | null>(null);
  const [rawMessageLoading, setRawMessageLoading] = React.useState(false);
  const [rawMessageError, setRawMessageError] = React.useState<string | null>(null);

  React.useEffect(() => {
    setRawMessageContent(null);
    setRawMessageLoading(false);
    setRawMessageError(null);
  }, [userMessageId]);

  const summaryOnly = conversation.turnItemsView === "summary";
  const canInspectRawMessage = Boolean(
    userMessage
    && (userMessage.metadata?.internal === true || (!userMessage.content.trim() && userAttachments.length === 0)),
  );
  const canEditUserMessage = Boolean(
    actions.canReplay
    && userMessage
    && !summaryOnly
    && !conversation.pending
    && !actions.isInternalDisplayMessage,
  );
  const rawMessageAriaLabel = userMessage?.content.trim()
    ? t("chat.turn.internalHint")
    : t("chat.turn.emptyHint");
  const toggleRawMessageDetails = React.useCallback(async () => {
    if (!userMessage || !canInspectRawMessage || rawMessageLoading) return;
    if (rawMessageContent !== null) {
      setRawMessageContent(null);
      setRawMessageError(null);
      return;
    }
    setRawMessageLoading(true);
    setRawMessageError(null);
    try {
      const content = await onLoadAgentStateMessageRawContent(
        conversation.sessionId,
        userMessage.message_id,
      );
      setRawMessageContent(content);
    } catch (error) {
      setRawMessageError(errorMessage(error));
    } finally {
      setRawMessageLoading(false);
    }
  }, [
    canInspectRawMessage,
    conversation.sessionId,
    onLoadAgentStateMessageRawContent,
    rawMessageContent,
    rawMessageLoading,
    userMessage,
  ]);
  const itemMenu = useChatItemMenu(() => {
    if (!userMessage) return [];
    const canFork = conversation.displayMode === "history" && Boolean(conversation.turnId && onForkConversation);
    const menu = [copyItemAction(rawMessageContent ?? userMessage.content), ...forkItemActions(canFork
      ? quickDestination => {
        if (!workspaceId || !conversation.threadId || !conversation.sourceViewId || conversation.sourceViewRevision === undefined) {
          throw new Error("历史消息缺少实际读取的来源快照");
        }
        onForkConversation?.({
          workspaceId, sessionId: conversation.sessionId, threadId: conversation.threadId,
          sourceViewId: conversation.sourceViewId, sourceViewRevision: conversation.sourceViewRevision,
          turnId: conversation.turnId,
          ...(quickDestination ? { quickDestination } : {}),
        });
      } : undefined)];
    if (canEditUserMessage) menu.push({
      id: "editAndContinue", label: t("chat.turn.continue"),
      tooltip: t(sessionBusy ? "chat.itemMenu.editBusyHint" : "chat.itemMenu.editHint"),
      enabled: !sessionBusy, run: actions.startEditing,
    });
    if (canInspectRawMessage) menu.push({
      id: "rawContent", label: t(rawMessageContent !== null ? "chat.turn.hideRaw" : "chat.turn.showRaw"),
      tooltip: t("chat.itemMenu.rawHint"), enabled: !rawMessageLoading, run: toggleRawMessageDetails,
    });
    return menu;
  }, !actions.editing, () => itemTarget);

  const timing: ChatHoverRow[] = [];
  if (userMessage && !actions.editing && !actions.isInternalDisplayMessage) {
    const sent = userMessage.created_at;
    const started = conversation.turnStartedAt;
    if (sent) timing.push({ label: t("chat.turn.messageSentAt"), value: formatDateTime(sent) });
    if (started) timing.push({ label: t("chat.turn.executionStartedAt"), value: formatDateTime(started) });
    const waitMs = sent && started ? Date.parse(started) - Date.parse(sent) : 0;
    if (waitMs >= 1000) timing.push({
      label: t("chat.turn.waitBeforeExecution"),
      value: formatNumber(Math.round(waitMs / 1000), { style: "unit", unit: "second", unitDisplay: "short" }),
    });
  }
  const timingHover = useChatHover(timing);

  if (!userMessage) return null;
  const userNode = turnUserNode(conversation);

  return (
    <div className={`chat-user-row${actions.isInternalDisplayMessage ? " is-internal" : ""}`}>
      <div
        ref={timing.length ? timingHover : undefined}
        className={actions.editing ? "chat-user-editor"
          : `chat-user-bubble${actions.isInternalDisplayMessage ? " is-internal" : ""}${canInspectRawMessage ? " is-inspectable" : ""}`}
        {...nodeAttributes(userNode)}
        role="group"
        aria-label={canInspectRawMessage ? rawMessageAriaLabel : t("chat.itemMenu.user")}
        aria-busy={conversation.localTranscriptEcho}
        data-submission-echo={conversation.localTranscriptEcho ? conversation.pendingSubmissionId : undefined}
        aria-description={timing.length ? timing.map(({ label, value }) => `${label}: ${value}`).join("\n") : undefined}
        data-chat-item-id={messageItemId}
        {...itemMenu}
      >
        {conversation.localTranscriptEcho && <span className="chat-user-send-progress" role="status">
          <span className="codicon codicon-clock" aria-hidden="true" />
          <span className="visually-hidden">{t("composer.submission.waitingStatus")}</span>
        </span>}
        {actions.editing ? (
          <ChatTurnEditForm key={userMessage.message_id} apiPort={apiPort}
            workspaceId={workspaceId} message={userMessage} actions={actions} />
        ) : (
          <>
            {userMessage.content ? (
              <ProgressiveUserMessage
                content={userMessage.content}
                internalLabel={actions.internalLabel}
              />
            ) : null}
            {userAttachments.length > 0 ? (
              <MessageAttachments
                apiPort={apiPort}
                workspaceId={workspaceId}
                sessionId={conversation.sessionId}
                attachments={userAttachments}
                onOpenAttachment={onOpenAttachment
                  ? (attachment) => onOpenAttachment(conversation.sessionId, attachment)
                  : undefined}
              />
            ) : null}
            <MessageSkillSnapshots metadata={userMessage.metadata} target={itemTarget} userNode={userNode} />
          </>
        )}
        {canInspectRawMessage && rawMessageLoading ? (
          <div className="chat-user-raw-status" role="status">{t("chat.turn.loadingRaw")}</div>
        ) : null}
        {canInspectRawMessage && rawMessageError ? (
          <div className="chat-user-raw-error failure-summary bt-error-notice" role="alert">{failureSummary(rawMessageError)}</div>
        ) : null}
        {canInspectRawMessage && rawMessageContent !== null ? (
          <div className="chat-user-raw-details">
            <div className="chat-user-raw-details-title">{t("chat.turn.rawDetails")}</div>
            <pre className="chat-user-raw-content">
              {rawMessageContent || t("chat.turn.rawEmpty")}
            </pre>
          </div>
        ) : null}
      </div>
    </div>
  );
}
