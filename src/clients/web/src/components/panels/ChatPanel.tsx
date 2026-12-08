import { TranscriptInsertionContext, TranscriptViewContext, useTranscriptView } from "../chat/TranscriptViewContext";
import { InternalExecutionActivity } from "../chat/turn/TurnActivitySummary";
import { t } from "../../../../shared/core/i18n/index.js";
import type { LoadAroundTurn, LoadDirectionalTurnPage, TurnNavigationTarget } from "../../api/session/sessionTurnHistory";
import type { SessionViewState } from "../../state/sessionViewState";
import React from "react";
import { Virtuoso } from "react-virtuoso";
import type {
  Components as VirtuosoComponents,
  ComputeItemKey,
  ItemContent,
} from "react-virtuoso";
import type {
  AttachmentRef,
  SessionChangesSummary,
  InternalDisplayProvenance,
} from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import { conversationTurnKey } from "../../state/session/turnIdentity";
import type { TurnProjectionState } from "../../state/session/turnTimeline";
import type { ExecutionItemReference, InternalExecutionRecord } from "../../state/session/internalExecutionHistory";
import { isLiveConversationView } from "../../state/trace/traceAggregation";
import ChatHistoryEmptyState from "../chat/ChatHistoryEmptyState";
import ToolApprovalPanel from "./ToolApprovalPanel";
import ChatHistoryPageHeader from "../chat/ChatHistoryPageHeader";
import ChatTurn from "../chat/turn/ChatTurn";
import InternalExecutionTranscriptItem from "../chat/InternalExecutionTranscriptItem";
import ContextNotice from "../chat/ContextNotice";
import { ChatItemOwnerContext } from "../chat/itemContextMenu";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import ChatTurnErrorBoundary from "../chat/turn/ChatTurnErrorBoundary";
import { chatTranscriptItems, type ChatTranscriptItem } from "../chat/transcriptItems";
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from "../chat/useTranscriptNavigation";
import { useTranscriptVirtualScroller, type TranscriptViewportController } from "../chat/useTranscriptVirtualScroller";
import { useTurnBodyWindow } from "../chat/useTurnBodyWindow";
import { errorDiagnostic } from "../../utils/errorMessage";
import type { ChatTurnHandlers, LoadTurnDetails } from "../chat/turn/types";
import { MessageSearchLocationContext } from "../chat/messageSearchLocation";

interface ChatPanelRenderState extends ChatTurnHandlers {
  apiPort: number;
  workspaceId?: string | null;
  sessionId: string | null;
  threadId: string | null;
  onOpenChildReport?: (source: InternalDisplayProvenance) => void;
  expandDetails: boolean;
  lastTurnKey: string | null;
  sessionBusy: boolean;
  onLoadAgentStateMessageRawContent: (
    sessionId: string,
    messageId: string,
  ) => Promise<string>;
  internalExecutions: readonly import("../../state/session/internalExecutionHistory").InternalExecutionRecord[];
  onLoadTurnDetails: LoadTurnDetails;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
  loadingOlderMessages: boolean;
  bodyHeights: Map<string, number>;
}

interface ChatPanelVirtuosoContext {
  stateRef: React.MutableRefObject<ChatPanelRenderState | null>;
}

function currentChatPanelRenderState(
  context: ChatPanelVirtuosoContext,
): ChatPanelRenderState {
  const state = context.stateRef.current;
  if (!state) {
    throw new Error("ChatPanel Virtuoso 渲染上下文尚未初始化");
  }
  return state;
}

function ChatPanelHistoryHeader({
  context,
}: {
  context: ChatPanelVirtuosoContext;
}): React.ReactNode {
  return <ChatHistoryPageHeader loadingOlderMessages={currentChatPanelRenderState(context).loadingOlderMessages} />;
}

function ChatPanelFooter(): React.ReactNode {
  return <div className="chat-history-page-footer" />;
}

const CHAT_PANEL_VIRTUOSO_COMPONENTS: VirtuosoComponents<
  ChatTranscriptItem,
  ChatPanelVirtuosoContext
> = {
  Header: ChatPanelHistoryHeader,
  Footer: ChatPanelFooter,
};

const computeChatPanelItemKey: ComputeItemKey<
  ChatTranscriptItem,
  ChatPanelVirtuosoContext
> = (_, item) => item.key;

const renderChatPanelItem: ItemContent<
  ChatTranscriptItem,
  ChatPanelVirtuosoContext
> = (_index, item, context) => {
  const state = currentChatPanelRenderState(context);
  if (item.kind === "execution_response" || item.kind === "execution_header") {
    const execution = state.internalExecutions.find(execution => execution.execution_id === item.executionId);
    if (!execution) throw new Error("内部展示段缺少原 execution");
    return <ChatItemOwnerContext.Provider value={state.sessionId && state.threadId ? {sessionId:state.sessionId,threadId:state.threadId}:null}>
      <div className="chat-virtual-item" data-execution-id={item.executionId}>
        <InternalExecutionActivity execution={execution} item={item} showRawDetails={state.expandDetails} loadDetails={state.onLoadTurnDetails} />
      </div>
    </ChatItemOwnerContext.Provider>;
  }
  if (item.kind === "context_event") {
    return <ChatItemOwnerContext.Provider value={state.sessionId && state.threadId ? { sessionId: state.sessionId, threadId: state.threadId } : null}>
      <ContextNotice notices={item.notices} />
    </ChatItemOwnerContext.Provider>;
  }
  if (item.kind === "internal_execution") {
    if (item.displayPart.bodyEvicted) return <div className="chat-virtual-item"
      data-item-id={item.displayPart.item_id} style={{ height: state.bodyHeights.get(item.key) }} aria-busy="true">
      <div role="status">{t("chat.turn.loadingFull")}</div>
    </div>;
    return (
      <div className="chat-virtual-item">
        <InternalExecutionTranscriptItem displayPart={item.displayPart} sessionId={state.sessionId}
          threadId={state.threadId} onOpenReport={state.onOpenChildReport} />
      </div>
    );
  }
  if (item.conversation.bodyEvicted) {
    return <div className="chat-virtual-item" data-turn-id={item.conversation.turnId}
      style={{ height: state.bodyHeights.get(item.key) }} aria-busy="true">
      <div role="status">{t("chat.turn.loadingFull")}</div>
    </div>;
  }
  return (
    <div
      className="chat-virtual-item"
      data-turn-id={item.conversation.turnId}
      data-transcript-process={JSON.stringify({kind:"turn",id:item.conversation.turnId})}
    >
      <div>
        <ChatTurnErrorBoundary
          conversationId={item.conversation.conversationId}
        >
          <ChatTurn
            apiPort={state.apiPort}
            workspaceId={state.workspaceId}
            conversation={item.conversation}
            showRawDetails={state.expandDetails}
            isLastTurn={item.key === state.lastTurnKey}
            sessionBusy={state.sessionBusy}
            onLoadAgentStateMessageRawContent={state.onLoadAgentStateMessageRawContent}
            onLoadTurnDetails={state.onLoadTurnDetails}
            onReplayTurn={state.onReplayTurn}
            onOpenAttachment={state.onOpenAttachment}
            onForkConversation={state.onForkConversation}
          />
        </ChatTurnErrorBoundary>
      </div>
    </div>
  );
};

export function transcriptConversationsForDisplay(
  conversations: readonly ConversationView[],
): ConversationView[] {
  return conversations.filter((conversation) =>
    !conversation.pending || conversation.activeJobOverlay,
  );
}

export default function ChatPanel({
  apiPort,
  workspaceId,
  sessionId,
  threadId,
  conversations,
  internalExecutions = [],
  expandDetails,
  hasActiveSession,
  hasNewerMessages,
  hasOlderMessages,
  loadingNewerMessages,
  loadingOlderMessages,
  historyLoading,
  projectionState,
  historyError,
  onLoadAroundTurn,
  onLoadNewerMessages,
  onLoadLatestMessages,
  onLoadOlderMessages,
  onLoadTurnDetails,
  onRetainTurnBodies,
  onLoadAgentStateMessageRawContent,
  sessionChangeSummary,
  sessionChangesLoading,
  onOpenChanges,
  onReplayTurn,
  onOpenAttachment,
  onForkConversation,
  onOpenChildReport,
  viewState,
  onViewStateChange,
  onViewStateRestoreStatus,
  messageNavigation,
  onCloseMessageNavigation,
  onNavigationNoticeChange,
  onViewportReady,
}: {
  apiPort: number;
  workspaceId?: string | null;
  sessionId: string | null;
  threadId: string | null;
  conversations: ConversationView[];
  internalExecutions?: InternalExecutionRecord[];
  expandDetails: boolean;
  hasActiveSession: boolean;
  hasNewerMessages: boolean;
  hasOlderMessages: boolean;
  loadingNewerMessages: boolean;
  loadingOlderMessages: boolean;
  historyLoading: boolean;
  projectionState: TurnProjectionState;
  historyError: string | null;
  onLoadAroundTurn: LoadAroundTurn;
  onLoadNewerMessages: LoadDirectionalTurnPage;
  onLoadLatestMessages: () => Promise<void>;
  onLoadOlderMessages: LoadDirectionalTurnPage;
  onLoadTurnDetails: LoadTurnDetails;
  onRetainTurnBodies?: (turnIds: string[], executionItems?: ExecutionItemReference[]) => void;
  onLoadAgentStateMessageRawContent: (
    sessionId: string,
    messageId: string,
  ) => Promise<string>;
  sessionChangeSummary?: SessionChangesSummary | null;
  sessionChangesLoading?: boolean;
  onOpenChanges?: () => void;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
  onOpenChildReport?: (source: InternalDisplayProvenance) => void;
  viewState?: SessionViewState | null;
  onViewStateChange?: (payload: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void;
  onViewStateRestoreStatus?: (message: string) => void;
  messageNavigation?: TurnNavigationTarget;
  onCloseMessageNavigation?: () => void;
  onNavigationNoticeChange?: (notice: ThreadSystemNotice | undefined) => void;
  onViewportReady?: (controller: TranscriptViewportController | undefined) => void;
} & ChatTurnHandlers): React.ReactNode {
  const ownerScope = JSON.stringify([workspaceId, sessionId, threadId]);
  const viewportRef = React.useRef<TranscriptViewportController>();
  const capturePosition = React.useCallback(() => viewportRef.current?.capture(), []);
  const {transcriptView, publishPosition} = useTranscriptView(ownerScope, viewState, onViewStateChange, capturePosition);
  const connectViewport = React.useCallback((controller: TranscriptViewportController | undefined) => {
    viewportRef.current = controller; onViewportReady?.(controller);
  }, [onViewportReady]);
  const transcriptConversations = React.useMemo(
    () => transcriptConversationsForDisplay(conversations),
    [conversations],
  );
  const transcriptItems = React.useMemo(
    () => chatTranscriptItems(transcriptConversations, internalExecutions, true),
    [transcriptConversations, internalExecutions],
  );
  const lastTurnKey = React.useMemo(() => {
    for (let index = transcriptItems.length - 1; index >= 0; index -= 1) {
      const item = transcriptItems[index];
      if (item.kind === "turn") return item.key;
    }
    return null;
  }, [transcriptItems]);
  const scopeKey = JSON.stringify([workspaceId ?? null, sessionId, threadId]);
  const {
    bindScroller,
    firstItemIndex,
    captureContextInsertion,
    handleTranscriptClickCapture,
    handleAtBottomChange,
    handleStartReached,
    navigation,
    handleListHeightChanged,
    scheduleAnchorAlignment,
    scrollToLatest,
    showJumpToLatest,
    streamRef,
    locatedMessage,
    locatedTool,
    locatedItem,
    cancelMessageNavigation,
    watchDetailFailure,
  } = useTranscriptVirtualScroller({
    items: transcriptItems,
    scopeKey,
    onLoadNewerMessages,
  onLoadLatestMessages,
    onLoadOlderMessages,
    onLoadAroundTurn,
    hasNewerMessages,
    hasOlderMessages,
    loadingNewerMessages,
    loadingOlderMessages,
    historyLoading,
    viewState,
    onViewStateChange: publishPosition,
    onViewStateRestoreStatus,
    messageNavigation,
    onViewportReady: connectViewport,
  });
  const closeNavigation = React.useCallback(() => {
    cancelMessageNavigation();
    onCloseMessageNavigation?.();
  }, [cancelMessageNavigation, onCloseMessageNavigation]);
  const failedNavigation = navigation?.phase === "error" || navigation?.phase === "unavailable" ? navigation : undefined;
  React.useEffect(() => {
    if (!onNavigationNoticeChange || !failedNavigation) return;
    onNavigationNoticeChange({ id: "transcript-navigation", kind: "navigation", message: failedNavigation.message,
      diagnostic: failedNavigation.cause === undefined ? undefined : errorDiagnostic(failedNavigation.cause), onDismiss: closeNavigation });
    return () => onNavigationNoticeChange(undefined);
  }, [failedNavigation, onNavigationNoticeChange, closeNavigation]);
  const sessionBusy = conversations.some(
    (conversation) => isLiveConversationView(conversation)
      && (conversation.status === "running" || conversation.status === "queued"),
  );
  const { heights: bodyHeights, itemsRendered } = useTurnBodyWindow({
    items: transcriptItems, scopeKey, retain: onRetainTurnBodies,
    onRendered: scheduleAnchorAlignment,
  });
  // 等待事件及其恢复快照是入口；普通会话不查询工具确认。
  const approvalWaits = conversations.flatMap((conversation) =>
    conversation.sessionId === sessionId && conversation.threadId === threadId
      && isLiveConversationView(conversation) && conversation.status === "running"
      ? (conversation.messageStream?.activities ?? [])
        .filter((activity) => activity.kind === "approval.wait"
          && (activity.status === "running" || activity.status === "waiting"))
        .map((activity) => [conversation.jobId, activity.activity_id])
      : [],
  );
  const renderStateRef = React.useRef<ChatPanelRenderState | null>(null);
  const virtuosoContext = React.useMemo<ChatPanelVirtuosoContext>(
    () => ({ stateRef: renderStateRef }),
    [
      expandDetails,
      transcriptItems.length,
      lastTurnKey,
      sessionBusy,
      projectionState,
      hasOlderMessages,
      loadingOlderMessages,
    ],
  );
  renderStateRef.current = {
    apiPort,
    workspaceId,
    sessionId,
    threadId,
    onOpenChildReport,
    expandDetails,
    lastTurnKey,
    sessionBusy,
    onLoadAgentStateMessageRawContent,
    internalExecutions,
    onLoadTurnDetails,
    onReplayTurn,
    onOpenAttachment,
    onForkConversation,
    loadingOlderMessages,
    bodyHeights,
  };

  return (
    <TranscriptViewContext.Provider value={transcriptView}><MessageSearchLocationContext.Provider value={{ message: locatedMessage, tool: locatedTool, item: locatedItem,
      close: closeNavigation, onMount: scheduleAnchorAlignment, watchDetailFailure }}><section className="chat-stream-shell" aria-busy={loadingOlderMessages || historyLoading}>
      {navigation && !failedNavigation ? <p className="visually-hidden" role="status">{navigation.message}</p> : null}
      {hasActiveSession && sessionId && threadId && approvalWaits.length > 0 ? <ToolApprovalPanel key={JSON.stringify([apiPort, workspaceId, sessionId, threadId, approvalWaits])}
        apiPort={apiPort} workspaceId={workspaceId} sessionId={sessionId} threadId={threadId} /> : null}
      <section
        data-expand-details={String(expandDetails)}
        data-owner-session-id={sessionId ?? ""}
        data-owner-thread-id={threadId ?? ""}
        data-first-item-index={firstItemIndex}
        data-turn-count={transcriptConversations.length}
        data-transcript-item-count={transcriptItems.length}
        data-first-turn-id={transcriptConversations[0] ? conversationTurnKey(transcriptConversations[0]) : ""}
        className="chat-stream-virtual-shell"
        onClickCapture={handleTranscriptClickCapture}
      >
      {transcriptItems.length === 0 ? (
        hasActiveSession ? !historyError && (
          <ChatHistoryEmptyState
            historyLoading={historyLoading}
            projectionState={projectionState}
            sessionChangeSummary={sessionChangeSummary}
            sessionChangesLoading={sessionChangesLoading}
            onOpenChanges={onOpenChanges}
          />
        ) : (
          <div className="chat-stream-blank" aria-hidden="true" />
        )
      ) : (
      <TranscriptInsertionContext.Provider value={captureContextInsertion}><Virtuoso
        key={scopeKey}
        ref={streamRef}
        scrollerRef={bindScroller}
        className="chat-stream chat-transcript chat-virtual-list"
        context={virtuosoContext}
        data={transcriptItems}
        firstItemIndex={firstItemIndex}
        initialTopMostItemIndex={transcriptItems.length - 1}
        computeItemKey={computeChatPanelItemKey}
        startReached={handleStartReached}
        atBottomStateChange={handleAtBottomChange}
        itemsRendered={itemsRendered}
        totalListHeightChanged={handleListHeightChanged}
        components={CHAT_PANEL_VIRTUOSO_COMPONENTS}
        itemContent={renderChatPanelItem}
      /></TranscriptInsertionContext.Provider>
      )}
      </section>
      {showJumpToLatest ? (
        <button
          type="button"
          className="chat-jump-to-latest"
          onClick={() => scrollToLatest("smooth")}
        >
          <span className="codicon codicon-arrow-down" aria-hidden="true" />

          {t("chat.latest")}
        </button>
      ) : null}
    </section></MessageSearchLocationContext.Provider></TranscriptViewContext.Provider>
  );
}
