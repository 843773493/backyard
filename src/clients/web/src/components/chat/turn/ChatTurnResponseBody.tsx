import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import { conversationModelUsage, conversationTokenUsage } from "../../../state/tokenUsage";
import { isLiveConversationView } from "../../../state/trace/traceAggregation";
import { buildRenderGroups, responseItemsForConversation } from "../../../state/timeline/chatResponseGroups";
import type { ConversationView, QuickForkDestination } from "../../../types/frontend";
import type { AttachmentRef } from "../../../types/backend";
import type { LoadTurnDetails } from "./types";
import { TurnActivitySummary } from "./TurnActivitySummary";
import type { ChatTurnHandlers } from "./types";

export default function ChatTurnResponseBody({
  apiPort,
  conversation,
  workspaceId,
  showRawDetails,
  onLoadTurnDetails,
  onOpenAttachment,
  onForkConversation,
}: {
  apiPort: number;
  conversation: ConversationView;
  workspaceId?: string | null;
  showRawDetails: boolean;
  onLoadTurnDetails?: LoadTurnDetails;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
  onForkConversation?: ChatTurnHandlers["onForkConversation"];
}): React.ReactNode {
  const running = isLiveConversationView(conversation)
    && (conversation.status === "running" || conversation.status === "queued");
  const summaryOnly = conversation.turnItemsView === "summary";
  // 权威历史可以先于首个流式正文返回派发标记；不等流开启，也不从 Trace 凑消息。
  const renderGroups = buildRenderGroups(responseItemsForConversation(conversation), conversation);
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
    </>
  );
}
