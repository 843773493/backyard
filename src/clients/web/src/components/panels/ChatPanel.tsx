import type { DisclosureOverrides } from "../../state/timeline/transcriptNodes";
import { TranscriptLayoutContext, TranscriptViewContext, useTranscriptView } from "../chat/TranscriptViewContext";
import { InternalExecutionActivity } from "../chat/turn/TurnActivitySummary";
import { t } from "../../../../shared/core/i18n/index.js";
import type { LoadAroundTurn, LoadDirectionalTurnPage, TurnNavigationTarget } from "../../api/session/sessionTurnHistory";
import React from "react";
import { Virtuoso } from "react-virtuoso";
import type {
  Components as VirtuosoComponents,
  ComputeItemKey,
  ItemContent,
} from "react-virtuoso";
import type {
  AttachmentRef,
} from "../../types/backend";
import type { ConversationView, QuickForkDestination } from "../../types/frontend";
import { conversationTurnKey } from "../../state/session/turnIdentity";
import type { TurnProjectionState } from "../../state/session/turnTimeline";
import type { ExecutionItemReference, InternalExecutionRecord } from "../../state/session/internalExecutionHistory";
import { isLiveConversationView } from "../../state/trace/traceAggregation";
import ChatHistoryEmptyState from "../chat/ChatHistoryEmptyState";
import ChatHistoryPageHeader from "../chat/ChatHistoryPageHeader";
import ChatTurn from "../chat/turn/ChatTurn";
import ContextNotice from "../chat/ContextNotice";
import { ChatItemMenuContext, ChatItemOwnerContext, quickForkItemActions } from "../chat/itemContextMenu";
import { captureReadingAnchor, transcriptForkUpperBound } from "../chat/transcriptGeometry";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import ChatTurnErrorBoundary from "../chat/turn/ChatTurnErrorBoundary";
import { chatTranscriptItems, type ChatTranscriptItem } from "../chat/transcriptItems";
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from "../chat/useTranscriptNavigation";
import { useTranscriptVirtualScroller, type TranscriptViewportController } from "../chat/useTranscriptVirtualScroller";
import { useTurnBodyWindow } from "../chat/useTurnBodyWindow";
import { loadProcessOutline } from "../chat/transcriptHistoryReading";
import { errorDiagnostic } from "../../utils/errorMessage";
import type { ChatTurnHandlers } from "../chat/turn/types";
import type { LoadTurnDetails } from "../../api/session/sessionTurnHistory";
import { MessageSearchLocationContext } from "../chat/messageSearchLocation";

interface ChatPanelRenderState extends ChatTurnHandlers {
  apiPort: number;
  workspaceId?: string | null;
  sessionId: string | null;
  threadId: string | null;
  expandDetails: boolean;
  lastTurnKey: string | null;
  sessionBusy: boolean;
  onLoadAgentStateMessageRawContent?: (
    sessionId: string,
    messageId: string,
  ) => Promise<string>;
  internalExecutions: readonly import("../../state/session/internalExecutionHistory").InternalExecutionRecord[];
  onLoadTurnDetails?: LoadTurnDetails;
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
  if (item.kind === "execution_response" || item.kind === "execution_header" || item.kind === "execution_gap") {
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
      data-transcript-process={item.conversation.turnId ? JSON.stringify({ kind: "turn", id: item.conversation.turnId }) : undefined}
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
    (!conversation.pendingSubmissionId || Boolean(conversation.jobId))
      && (!conversation.pending || conversation.activeJobOverlay),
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
  onReplayTurn,
  onOpenAttachment,
  onForkConversation,
  initialDisclosures,
  initialProcessAnchors,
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
  onLoadTurnDetails?: LoadTurnDetails;
  onRetainTurnBodies?: (turnIds: string[], executionItems?: ExecutionItemReference[]) => void;
  onLoadAgentStateMessageRawContent?: (
    sessionId: string,
    messageId: string,
  ) => Promise<string>;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
  initialDisclosures?: DisclosureOverrides;
  initialProcessAnchors?: TranscriptViewportPosition["processAnchors"];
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
  const restoreProcessAnchor = React.useCallback((anchor: NonNullable<TranscriptViewportPosition["reading_anchor"]>) =>
    viewportRef.current?.navigate({ reading_anchor: anchor, follow_latest: false }, true), []);
  const {transcriptView, publishPosition} = useTranscriptView(ownerScope, initialDisclosures, onViewStateChange,
    capturePosition, initialProcessAnchors, restoreProcessAnchor);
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
  const lastItem = transcriptItems.at(-1);
  const latestTurn = lastItem?.kind === "turn" ? lastItem.conversation : undefined;
  const latestExecution = lastItem?.kind === "execution_response"
    ? internalExecutions.find(execution => execution.execution_id === lastItem.executionId) : undefined;
  const latestProcess = latestTurn ?? latestExecution;
  const latestParts = latestTurn?.responseItems ?? latestExecution?.response_items;
  const hasNewerProcessItems = Boolean(onLoadTurnDetails && latestProcess?.activityOutline?.afterCursor
    && latestProcess.sourceViewId && latestProcess.sourceViewRevision != null
    && !latestParts?.some(part => part.final || part.kind === "final_text"));
  const loadLatest = React.useCallback(() => {
    if (hasNewerMessages || !hasNewerProcessItems || !onLoadTurnDetails
      || !latestProcess?.sourceViewId || latestProcess.sourceViewRevision == null) return onLoadLatestMessages();
    return loadProcessOutline(onLoadTurnDetails, latestTurn?.turnId ?? undefined, {
      executionId: latestExecution?.execution_id,
      sourceViewId: latestProcess.sourceViewId,
      sourceViewRevision: latestProcess.sourceViewRevision,
    });
  }, [hasNewerMessages, hasNewerProcessItems, latestExecution, latestProcess, latestTurn, onLoadLatestMessages, onLoadTurnDetails]);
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
    captureTranscriptLayout,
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
    onLoadLatestMessages: loadLatest,
    onLoadOlderMessages,
    onLoadAroundTurn,
    hasNewerMessages: hasNewerMessages || hasNewerProcessItems,
    hasOlderMessages,
    loadingNewerMessages,
    loadingOlderMessages,
    historyLoading,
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
  const showMenu = React.useContext(ChatItemMenuContext);
  const openForkMenu = (event: React.MouseEvent<HTMLElement> | React.KeyboardEvent<HTMLElement>, pointer?: React.MouseEvent<HTMLElement>) => {
    if (!showMenu || !hasActiveSession || event.defaultPrevented || !(event.target instanceof Element)) return;
    const source = event.currentTarget;
    const scroller = source.querySelector<HTMLElement>(".chat-transcript") ?? source;
    if ((pointer && !scroller.contains(event.target)) || (!pointer && event.target !== source)) return;
    if (event.target.closest("[data-transcript-node], input, textarea, [contenteditable], .monaco-editor, a[href], button")) return;
    const viewport = scroller.getBoundingClientRect();
    const left = viewport.left + scroller.clientLeft;
    const top = viewport.top + scroller.clientTop;
    const bottom = top + scroller.clientHeight;
    if (pointer && (pointer.clientX < left || pointer.clientX >= left + scroller.clientWidth
      || pointer.clientY < top || pointer.clientY >= bottom)) return;
    const atLoadedTail = !hasNewerMessages && !loadingNewerMessages
      && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= 1;
    // 键盘菜单取当前可见位置。恢复和预览中的持久阅读位置可能还未对齐当前 DOM。
    const keyboardAnchor = pointer || atLoadedTail ? null : captureReadingAnchor(scroller);
    const y = pointer?.clientY ?? (atLoadedTail ? bottom - 1
      : keyboardAnchor ? Math.max(top, Math.min(bottom - 1, viewport.top + keyboardAnchor.viewport_offset_px)) : top);
    const bound = transcriptForkUpperBound(scroller, y, hasNewerMessages || loadingNewerMessages ? undefined : transcriptItems.length - 1);
    const owner = bound?.element.closest<HTMLElement>(".chat-turn[data-conversation-id], [data-execution-id]");
    const conversation = owner?.dataset.conversationId
      ? transcriptConversations.find(value => value.conversationId === owner.dataset.conversationId && value.displayMode === "history")
      : internalExecutions.find(value => value.execution_id === owner?.dataset.executionId);
    // 实时工具标题携带后端已发布的参数选点。卡内后到结果不能替换这份 view。
    const forkViewId = bound?.element.dataset.forkViewId;
    const sourceViewId = forkViewId ?? conversation?.sourceViewId;
    const sourceViewRevision = forkViewId ? Number(bound?.element.dataset.forkViewRevision) : conversation?.sourceViewRevision;
    // 补读期间，仍可用已渲染节点的冻结选点。选点是否失效由原预检入口判断。
    const run = bound && sourceViewId && sourceViewRevision !== undefined && workspaceId
      && sessionId && threadId && onForkConversation
      ? (quickDestination: QuickForkDestination) => onForkConversation({
        workspaceId, sessionId, threadId, sourceViewId, sourceViewRevision, ...bound.selection, quickDestination,
      }) : undefined;
    event.preventDefault();
    event.stopPropagation();
    showMenu({ source, anchor: pointer ? { x: pointer.clientX, y: pointer.clientY } : bound?.element ?? scroller,
      actions: quickForkItemActions(run) });
  };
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
      <section
        data-expand-details={String(expandDetails)}
        data-owner-session-id={sessionId ?? ""}
        data-owner-thread-id={threadId ?? ""}
        data-first-item-index={firstItemIndex}
        data-turn-count={transcriptConversations.length}
        data-transcript-item-count={transcriptItems.length}
        data-first-turn-id={transcriptConversations[0] ? conversationTurnKey(transcriptConversations[0]) : ""}
        className="chat-stream-virtual-shell"
        tabIndex={showMenu && onForkConversation && hasActiveSession ? 0 : undefined}
        aria-label={showMenu && onForkConversation && hasActiveSession ? t("quickAccess.category.messages") : undefined}
        onClickCapture={handleTranscriptClickCapture}
        onContextMenu={event => openForkMenu(event, event)}
        onKeyDown={event => {
          if (event.key === "ContextMenu" || event.key === "F10" && event.shiftKey) openForkMenu(event);
        }}
      >
      {transcriptItems.length === 0 ? (
        hasActiveSession ? !historyError && (
          <ChatHistoryEmptyState
            historyLoading={historyLoading}
            projectionState={projectionState}
          />
        ) : (
          <div className="chat-stream-blank" aria-hidden="true" />
        )
      ) : (
      <TranscriptLayoutContext.Provider value={captureTranscriptLayout}><Virtuoso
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
      /></TranscriptLayoutContext.Provider>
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
