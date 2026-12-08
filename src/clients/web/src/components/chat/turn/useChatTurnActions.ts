import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import type {
  AttachmentRef,
  MessageReplayRequest,
} from "../../../types/backend";
import type { ConversationView } from "../../../types/frontend";
import { errorMessage } from "../../../utils/errorMessage";
import type { ChatTurnHandlers } from "./types";

export type ReplayConfirmation = "retry_failed" | "regenerate" | null;

function internalMessageLabel(
  metadata: Record<string, unknown> | undefined,
): string | null {
  switch (metadata?.internal_display_kind) {
    case "delegated_task": return t("chat.internal.delegation");
    case "generated_session_result": return t("chat.generatedSession");
    default: return null;
  }
}

export interface ChatTurnActions {
  canReplay: boolean;
  editing: boolean;
  confirmAction: ReplayConfirmation;
  actionRunning: boolean;
  actionError: string | null;
  internalLabel: string | null;
  isInternalDisplayMessage: boolean;
  startEditing: () => void;
  cancelEditing: () => void;
  setConfirmAction: (action: ReplayConfirmation) => void;
  executeReplay: (
    action: MessageReplayRequest["action"],
    edit?: { content: string; attachments: AttachmentRef[]; skillRefs?: string[] },
  ) => Promise<void>;
}

export function useChatTurnActions({
  conversation,
  sessionBusy,
  onReplayTurn,
}: Pick<ChatTurnHandlers, "onReplayTurn"> & {
  conversation: ConversationView;
  sessionBusy: boolean;
}): ChatTurnActions {
  const [editing, setEditing] = React.useState(false);
  const [confirmAction, setConfirmAction] = React.useState<ReplayConfirmation>(null);
  const [actionRunning, setActionRunning] = React.useState(false);
  const [actionError, setActionError] = React.useState<string | null>(null);
  const userMessage = conversation.userMessage;
  const summaryOnly = conversation.turnItemsView === "summary";
  const internalLabel = internalMessageLabel(userMessage?.metadata);
  const isInternalDisplayMessage = internalLabel !== null;

  const startEditing = React.useCallback(() => {
    if (
      !onReplayTurn
      || !userMessage
      || summaryOnly
      || isInternalDisplayMessage
      || sessionBusy
      || conversation.pending
    ) return;
    setActionError(null);
    setConfirmAction(null);
    setEditing(true);
  }, [
    conversation.pending,
    isInternalDisplayMessage,
    onReplayTurn,
    sessionBusy,
    summaryOnly,
    userMessage,
  ]);

  const executeReplay = React.useCallback(async (
    action: MessageReplayRequest["action"],
    edit?: { content: string; attachments: AttachmentRef[]; skillRefs?: string[] },
  ) => {
    if (
      !onReplayTurn
      || !userMessage
      || summaryOnly
      || actionRunning
      || (sessionBusy && action !== "retry_failed")
    ) return;
    setActionRunning(true);
    setActionError(null);
    try {
      await onReplayTurn(
        userMessage.message_id,
        action,
        userMessage.content,
        edit?.content,
        edit?.attachments ?? userMessage.attachments,
        edit?.skillRefs,
      );
      setEditing(false);
      setConfirmAction(null);
    } catch (error) {
      setActionError(errorMessage(error));
    } finally {
      setActionRunning(false);
    }
  }, [actionRunning, onReplayTurn, sessionBusy, summaryOnly, userMessage]);

  return {
    canReplay: Boolean(onReplayTurn),
    editing: Boolean(onReplayTurn) && editing,
    confirmAction: onReplayTurn ? confirmAction : null,
    actionRunning,
    actionError,
    internalLabel,
    isInternalDisplayMessage,
    startEditing,
    cancelEditing: React.useCallback(() => {
      setEditing(false);
      setActionError(null);
    }, []),
    setConfirmAction,
    executeReplay,
  };
}
