import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import { conversationModelUsage, conversationTokenUsage } from "../../../state/tokenUsage";
import { isLiveConversationView } from "../../../state/trace/traceAggregation";
import { buildRenderGroups, responseItemsForConversation } from "../../../state/timeline/chatResponseGroups";
import type { ConversationView, QuickForkDestination } from "../../../types/frontend";
import type { AttachmentRef } from "../../../types/backend";
import type { ChatTurnActions } from "./useChatTurnActions";
import type { LoadTurnDetails } from "./types";
import { MessageStreamStatusPart, ExecutionLostRecoveryPart } from "./responseStatusParts";
import { TurnActivitySummary } from "./TurnActivitySummary";
import type { ChatTurnHandlers } from "./types";
import { ThreadSystemNoticeContext } from "../../composer/ThreadSystemNotices";
import { threadExecutionNotice } from "../../../state/threadStatus";

export default function ChatTurnResponseBody({
  apiPort,
  conversation,
  workspaceId,
  showRawDetails,
  actions,
  onLoadTurnDetails,
  onOpenAttachment,
  onForkConversation,
}: {
  apiPort: number;
  conversation: ConversationView;
  workspaceId?: string | null;
  showRawDetails: boolean;
  actions: ChatTurnActions;
  onLoadTurnDetails?: LoadTurnDetails;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
  onForkConversation?: ChatTurnHandlers["onForkConversation"];
}): React.ReactNode {
  const running = isLiveConversationView(conversation)
    && (conversation.status === "running" || conversation.status === "queued");
  const summaryOnly = conversation.turnItemsView === "summary";
  const hasPersistedResponse = (conversation.responseItems?.length ?? 0) > 0
    || (conversation.assistantMessages?.length ?? 0) > 0;
  const hasUnifiedParts = !running && hasPersistedResponse;
  // 实时回答只来自 message.v1；旧 Trace 仍可在事件/请求视图查看，
  // 但不能在聊天主线作为静默兼容回退，避免两套语义互相覆盖。
  const parts = hasUnifiedParts || Boolean(conversation.messageStream)
    ? responseItemsForConversation(conversation)
    : [];
  const hasSessionInterrupted = parts.some((item) =>
    item.kind === "trace" && item.eventType === "session_interrupted"
  );
  const usesSystemNotice = React.useContext(ThreadSystemNoticeContext) && threadExecutionNotice(conversation);
  const visibleParts = parts.filter((item) =>
    item.kind === "aggregated_text"
    || item.kind === "aggregated_tool"
    || item.kind === "context_event"
    || (item.kind === "trace"
      && (["job_cancelled", "session_interrupted"].includes(item.eventType)
        || (!usesSystemNotice && ["error", "job_failed"].includes(item.eventType)))
      && !(hasSessionInterrupted && item.eventType === "job_cancelled")),
  );
  const renderGroups = buildRenderGroups(visibleParts, conversation);
  const hasConnectionOperation = renderGroups.some((group) => group.kind === "work"
    && group.items.some((item) => item.kind === "aggregated_tool" && item.toolName === "connections.manage"));
  const historyTurn = conversation.displayMode === "history" && Boolean(conversation.turnId);
  const onForkItem = conversation.displayMode === "history" && onForkConversation
    ? (itemId: string, quickDestination?: QuickForkDestination) => {
      if (!workspaceId || !conversation.threadId || !conversation.sourceViewId || conversation.sourceViewRevision === undefined) {
        throw new Error("历史消息缺少实际读取的来源快照");
      }
      onForkConversation({
        workspaceId, sessionId: conversation.sessionId, threadId: conversation.threadId,
        sourceViewId: conversation.sourceViewId, sourceViewRevision: conversation.sourceViewRevision, itemId,
        ...(quickDestination ? { quickDestination } : {}),
      });
    } : undefined;
  const showUsage = !running && !conversation.pending;
  const tokenUsage = showUsage ? conversationTokenUsage(conversation) : null;
  const modelUsage = showUsage ? conversationModelUsage(conversation) : null;
  const usage = tokenUsage || modelUsage
    ? { tokenUsage, modelUsage } : undefined;
  return (
    <>
      {workspaceId && hasConnectionOperation ? <a target="_blank" rel="noopener noreferrer"
        href={`/?mcp_workspace=${encodeURIComponent(workspaceId)}`}>{t("chat.turn.mcpStatus")}</a> : null}
      <TurnActivitySummary
          supplementalMedia={{ apiPort, workspaceId, onOpenAttachment }}
          conversation={conversation}
          groups={renderGroups}
          usage={usage}
          showRawDetails={showRawDetails}
          onLoadTurnDetails={onLoadTurnDetails}
          onForkItem={onForkItem}
      />
      {summaryOnly && !historyTurn ? (
        <div className="chat-turn-detail-loading" role="status">
          <span className="codicon codicon-loading codicon-modifier-spin" aria-hidden="true" />
          <span>{t("chat.turn.loadingFull")}</span>
        </div>
      ) : null}
      <MessageStreamStatusPart conversation={conversation} />
      <ExecutionLostRecoveryPart
        conversation={conversation}
        actions={actions}
        running={running}
      />
      {actions.confirmAction ? (
        <div className="chat-turn-action-confirmation" role="group" aria-label={t("chat.turn.confirmAction")}>
          <div className="chat-turn-action-warning">
            {t("chat.turn.rewindWarning")}
          </div>
          <div className="chat-request-edit-actions">
            <button
              type="button"
              disabled={actions.actionRunning}
              onClick={() => actions.setConfirmAction(null)}
            >
              {t("chat.cancel")}
            </button>
            <button
              type="button"
              className="primary"
              disabled={actions.actionRunning}
              onClick={() => void actions.executeReplay(actions.confirmAction!)}
            >
              {actions.actionRunning
                ? t("chat.turn.executing")
                : actions.confirmAction === "regenerate"
                  ? t("chat.turn.regenerate")
                  : t("chat.turn.retry")}
            </button>
          </div>
        </div>
      ) : null}
      {actions.actionError ? (
        <div className="chat-inline-error bt-error-notice" role="alert">
          <span className="codicon codicon-error" aria-hidden="true" />
          <span>{actions.actionError}</span>
        </div>
      ) : null}
    </>
  );
}
