import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import type { AttachmentRef } from "../../../types/backend";
import type { ConversationView } from "../../../types/frontend";
import { errorMessage } from "../../../utils/errorMessage";
import type { ChatTurnHandlers } from "./types";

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
  actionRunning: boolean;
  actionError: string | null;
  internalLabel: string | null;
  isInternalDisplayMessage: boolean;
  startEditing: () => void;
  cancelEditing: () => void;
  submitEdit: (edit: { content: string; attachments: AttachmentRef[]; skillRefs?: string[] }) => Promise<void>;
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
  const [actionRunning, setActionRunning] = React.useState(false);
  const [actionError, setActionError] = React.useState<string | null>(null);
  const { turnId } = conversation;
  const userMessage = conversation.userMessage;
  const summaryOnly = conversation.turnItemsView === "summary";
  const internalLabel = internalMessageLabel(userMessage?.metadata);
  const isInternalDisplayMessage = internalLabel !== null;

  const startEditing = React.useCallback(() => {
    if (
      !onReplayTurn
      || !turnId
      || !userMessage
      || summaryOnly
      || isInternalDisplayMessage
      || sessionBusy
      || conversation.pending
    ) return;
    setActionError(null);
    setEditing(true);
  }, [
    conversation.pending,
    isInternalDisplayMessage,
    onReplayTurn,
    sessionBusy,
    summaryOnly,
    turnId,
    userMessage,
  ]);

  const submitEdit = React.useCallback<ChatTurnActions["submitEdit"]>(async (
    { content, attachments, skillRefs },
  ) => {
    if (
      !onReplayTurn
      || !turnId
      || !userMessage
      || summaryOnly
      || actionRunning
      || sessionBusy
    ) return;
    setActionRunning(true);
    setActionError(null);
    try {
      await onReplayTurn(
        turnId,
        "edit_and_continue",
        content,
        attachments,
        skillRefs,
      );
      setEditing(false);
    } catch (error) {
      setActionError(errorMessage(error));
    } finally {
      setActionRunning(false);
    }
  }, [actionRunning, onReplayTurn, sessionBusy, summaryOnly, turnId, userMessage]);

  return {
    canReplay: Boolean(onReplayTurn && turnId),
    editing,
    actionRunning,
    actionError,
    internalLabel,
    isInternalDisplayMessage,
    startEditing,
    cancelEditing: React.useCallback(() => {
      setEditing(false);
      setActionError(null);
    }, []),
    submitEdit,
  };
}
