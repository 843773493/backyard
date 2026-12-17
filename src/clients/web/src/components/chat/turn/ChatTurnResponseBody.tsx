import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import { conversationRequestUsage } from "../../../state/tokenUsage";
import { buildRenderGroups, responseItemsForConversation } from "../../../state/timeline/chatResponseGroups";
import type { ConversationView } from "../../../types/frontend";
import type { AttachmentRef } from "../../../types/backend";
import type { LoadTurnDetails } from "../../../api/session/sessionTurnHistory";
import { TurnActivitySummary } from "./TurnActivitySummary";
import type { ChatTurnHandlers } from "./types";
import type { ForkItem } from "../itemContextMenu";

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
  const summaryOnly = conversation.turnItemsView === "summary";
  // 权威历史可以先于首个流式正文返回派发标记；不等流开启，也不从 Trace 凑消息。
  const renderGroups = buildRenderGroups(responseItemsForConversation(conversation), conversation);
  const historyTurn = conversation.displayMode === "history" && Boolean(conversation.turnId);
  const onForkItem: ForkItem | undefined = onForkConversation
    ? (selection, quickDestination, point) => {
      const sourceViewId = point?.view_id ?? conversation.sourceViewId;
      const sourceViewRevision = point?.view_revision ?? conversation.sourceViewRevision;
      if (!workspaceId || !conversation.threadId || !sourceViewId || sourceViewRevision === undefined) {
        throw new Error("历史消息缺少实际读取的来源快照");
      }
      onForkConversation({
        workspaceId, sessionId: conversation.sessionId, threadId: conversation.threadId,
        sourceViewId, sourceViewRevision,
        ...(typeof selection === "string" ? { itemId: selection } : { groupItemIds: selection }),
        ...(quickDestination ? { quickDestination } : {}),
      });
    } : undefined;
  return (
    <>
      <TurnActivitySummary
          supplementalMedia={{ apiPort, workspaceId, onOpenAttachment }}
          conversation={conversation}
          groups={renderGroups}
          usage={conversationRequestUsage(conversation)}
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
