import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { t } from "../../../../../shared/core/i18n/index.js";
import { memo, useCallback, useContext, useLayoutEffect, useMemo, useRef } from "react";
import { Virtuoso } from "react-virtuoso";
import { chatTranscriptItems } from "../../chat/transcriptItems";
import { useTurnBodyWindow } from "../../chat/useTurnBodyWindow";
import type { ExecutionItemReference } from "../../../state/session/internalExecutionHistory";
import type { ChildThreadHistoryPage } from "../../../state/session/childThreadHistory";
import type { ChildThreadSummary, TurnDetail } from "../../../types/backend";
import type { useInlineThreadConversation } from "../../../hooks/session/useInlineThreadConversation";
import type { ConversationView, SessionForkSourceSelection } from "../../../types/frontend";
import { applyMessageStreamProjection } from "../../../state/conversations";
import type { MessageStreamState } from "../../../state/messageStream";
import { conversationRequestUsage } from "../../../state/tokenUsage";
import { conversationFromTurn } from "../../../state/conversations/turnProjection";
import { conversationGroups } from "../../../state/timeline/chatResponseGroups";
import UserMessageContent from "../../chat/turn/UserMessageContent";
import MessageSkillSnapshots from "../../chat/turn/MessageSkillSnapshots";
import { nodeAttributes, type ReadingAnchor } from "../../../state/timeline/transcriptNodes";
import { turnUserNode } from "../../chat/transcriptItems";
import { InternalExecutionActivity, TurnActivitySummary } from "../../chat/turn/TurnActivitySummary";
import { TranscriptProcessRetentionContext, TranscriptViewContext, TranscriptVisibilityContext, useTranscriptView } from "../../chat/TranscriptViewContext";
import { readProcessPage } from "../../chat/transcriptHistoryReading";
import { anchorContentPoint, captureReadingAnchor, findTranscriptNode } from "../../chat/transcriptGeometry";
import type { LoadTurnDetails } from "../../../api/session/sessionTurnHistory";
import PanelFeedback from "../../feedback/PanelFeedback";
import { ChatItemMenuContext, ChatItemOwnerContext, copyItemAction, forkItemActions, useChatItemMenu } from "../../chat/itemContextMenu";
import MessageSubmissionRecovery from "../../composer/MessageSubmissionRecovery";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import ContextNotice, { TurnLeadingContext } from "../../chat/ContextNotice";
import { ForkOriginActions } from "../../chat/ForkOriginActions";

import { executionStatusLabel } from "../../chat/turn/executionStatusLabel";

type Conversation = ReturnType<typeof useInlineThreadConversation>;
type ForkPoint = (point: SessionForkSourceSelection) => void;

function ChildUserMessage({ message, turn, conversation, onFork, media }: {
  message: NonNullable<TurnDetail["user_messages"]>[number]; turn: TurnDetail; conversation: ReturnType<typeof conversationFromTurn>; onFork?: ForkPoint; media: Conversation["media"];
}) {
  const userNode = turnUserNode(conversation);
  const messageId = typeof message.metadata?.last_item_message_id === "string"
    ? message.metadata.last_item_message_id : message.message_id;
  const target = { messageId };
  const menu = useChatItemMenu(() => [copyItemAction(message.content), ...forkItemActions(onFork
    ? quickDestination => onFork({ sourceViewId: turn.source_view_id, sourceViewRevision: turn.source_view_revision,
      turnId: turn.turn_id, ...(quickDestination ? { quickDestination } : {}) }) : undefined)], true, () => target);
  return <div className="child-thread-user chat-user-text" {...nodeAttributes(userNode)} {...menu}>
    <strong>{t("child.you")}</strong>
    <UserMessageContent content={message.content} attachments={message.attachments}
      apiPort={media.apiPort} workspaceId={media.workspaceId} sessionId={turn.session_id}
      skills={<MessageSkillSnapshots metadata={message.metadata} target={target} userNode={userNode} />} />
  </div>;
}

const ChildTurn = memo(function ChildTurn({ turn, conversation, threadId, onFork, loadDetails, media }: {
  turn: ChildThreadHistoryPage["items"][number]; threadId: string; onFork?: ForkPoint;
  conversation: ConversationView;
  loadDetails: LoadTurnDetails; media: Conversation["media"];
}) {
  const groups = conversationGroups(conversation);
  const sourceSnapshot = { sourceViewId: turn.source_view_id, sourceViewRevision: turn.source_view_revision };
  return (
    <ChatItemOwnerContext.Provider value={{ sessionId: turn.session_id, threadId }}><article className="child-thread-turn chat-turn" data-turn-id={turn.turn_id} data-conversation-id={turn.turn_id} data-root-logical-item-ordinal={turn.root_logical_item_ordinal}>
      <small>{t("child.turnStatus", executionStatusLabel(turn.status))}</small>
      <TurnLeadingContext parts={conversation.responseItems} taskTrigger={conversation.taskTrigger} />
      {(turn.user_messages ?? []).filter(message => message.message_id === conversation.userMessage?.message_id).map(message =>
        <ChildUserMessage key={message.message_id} message={message} turn={turn} conversation={conversation} onFork={onFork} media={media} />)}
      <div className="child-thread-assistant chat-assistant-content">
        <TurnActivitySummary conversation={conversation} groups={groups} showRawDetails={false}
          supplementalMedia={media}
          onLoadTurnDetails={loadDetails}
          usage={conversationRequestUsage(conversation)}
          onForkItem={onFork ? (selection, quickDestination, point) => onFork({
            sourceViewId: point?.view_id ?? sourceSnapshot.sourceViewId,
            sourceViewRevision: point?.view_revision ?? sourceSnapshot.sourceViewRevision,
            ...(typeof selection === "string" ? { itemId: selection } : { groupItemIds: selection }),
            ...(quickDestination ? { quickDestination } : {}),
          }) : undefined} />
      </div>
      {turn.detail_truncated ? <p>{t("child.historyBudget")}</p> : null}
    </article></ChatItemOwnerContext.Provider>
  );
});

const ChildConversationTimeline = memo(function ChildConversationTimeline({
  page, threadId, loading, onFork, scopeKey, retainBodies, onError, loadDetails, report, media, streams,
}: {
  page: ChildThreadHistoryPage | null;
  threadId: string;
  loading: boolean;
  onFork?: ForkPoint;
  scopeKey: string;
  retainBodies: (turnIds: string[], items?: ExecutionItemReference[]) => Promise<void>;
  onError: (error: unknown) => void;
  loadDetails: LoadTurnDetails;
  report: boolean;
  media: Conversation["media"];
  streams?: Map<string, MessageStreamState>;
}) {
  const {transcriptView} = useTranscriptView(scopeKey);
  const history = useMemo(() => (page?.items ?? []).map(turn => conversationFromTurn(turn, threadId)), [page, threadId]);
  const items = useMemo(() => chatTranscriptItems(streams?.size
    ? applyMessageStreamProjection(history, streams, streams.values().next().value!.sessionCacheKey)
    : history, page?.internal_executions ?? [], true), [history, page, streams]);
  const rendered = useCallback(() => {}, []);
  const { itemsRendered } = useTurnBodyWindow({ items, scopeKey,
    retain: (turnIds, items) => { void retainBodies(turnIds, items).catch(onError); }, onRendered: rendered });
  const scroll = useRef({top: 0, intentUntil: 0});
  const pendingPosition = useRef<{scroller: HTMLElement; anchor: ReadingAnchor; scope: string}>();
  const pageAtEdge = (scroller: HTMLElement, direction: "before" | "after", distance = 0) => {
    if (readProcessPage(scroller, direction, distance, body => {
      if (!scroller.isConnected) return;
      const anchor = captureReadingAnchor(scroller, body) ?? captureReadingAnchor(scroller);
      if (anchor) pendingPosition.current = {scroller, anchor, scope: scopeKey};
      scroll.current.intentUntil = 0;
    })) scroll.current.intentUntil = 0;
  };
  useLayoutEffect(() => {
    const pending = pendingPosition.current;
    pendingPosition.current = undefined;
    if (!pending || pending.scope !== scopeKey) return;
    const {scroller, anchor} = pending;
    const node = findTranscriptNode(scroller, anchor.node_key);
    if (node && !node.ancestor) scroller.scrollTop += anchorContentPoint(node.element, anchor.content_position)
      - scroller.getBoundingClientRect().top - anchor.viewport_offset_px;
  }, [page, scopeKey]);
  if (items.length === 0) return <div className="child-thread-conversation-history">
    {page && !loading ? <p>{t("child.emptyHistory")}</p> : null}
  </div>;
  return <TranscriptViewContext.Provider value={transcriptView}><Virtuoso className="child-thread-conversation-history" style={{ height: 420 }}
    onWheel={event => {
      if (!event.deltaY) return;
      scroll.current.intentUntil = performance.now() + 250;
      pageAtEdge(event.currentTarget, event.deltaY < 0 ? "before" : "after");
    }}
    onKeyDown={event => {
      if (event.defaultPrevented) return;
      if (["ArrowUp", "PageUp", "Home"].includes(event.key)) {
        scroll.current.intentUntil = performance.now() + 250;
        pageAtEdge(event.currentTarget, "before");
      } else if (["ArrowDown", "PageDown", "End"].includes(event.key)) {
        scroll.current.intentUntil = performance.now() + 250;
        pageAtEdge(event.currentTarget, "after");
      }
    }}
    onTouchMove={() => { scroll.current.intentUntil = performance.now() + 250; }}
    onPointerMove={event => {
      if (event.target === event.currentTarget && event.buttons === 1) scroll.current.intentUntil = performance.now() + 250;
    }}
    onScroll={event => {
      const top = event.currentTarget.scrollTop;
      const distance = scroll.current.top - top;
      scroll.current.top = top;
      if (distance && performance.now() < scroll.current.intentUntil) {
        pageAtEdge(event.currentTarget, distance > 0 ? "before" : "after", Math.abs(distance));
      }
    }}
    data={items} initialItemCount={Math.min(items.length, 4)} computeItemKey={(_, item) => item.key} itemsRendered={itemsRendered}
    itemContent={(_, item) => {
      if (item.kind === "turn") {
        const turn = page?.items.find(turn => turn.turn_id === item.conversation.turnId);
        return turn ? <ChildTurn turn={turn} conversation={item.conversation} threadId={threadId} onFork={onFork} loadDetails={loadDetails} media={media} /> : null;
      }
      if (item.kind === "context_event") return <ContextNotice notices={item.notices} />;
      const execution = page?.internal_executions?.find(execution => execution.execution_id === item.executionId);
      if (!execution) throw new Error("子 Thread 展示段缺少 execution");
      return <InternalExecutionActivity execution={execution} item={item} loadDetails={loadDetails} showRawDetails={false} report={report} />;
    }} /></TranscriptViewContext.Provider>;
});

/** Thread 编辑器右侧资源区内嵌的精确 Thread 对话。 */
export default function ChildThreadConversation({ thread, conversation, onFork }: { thread: ChildThreadSummary; conversation: Conversation; onFork?: (threadId: string, point: SessionForkSourceSelection) => void }) {
  const fork = onFork ? (point: SessionForkSourceSelection) => onFork(thread.thread_id, point) : undefined;
  const { snapshot } = conversation;
  const visible = useContext(TranscriptVisibilityContext);
  const page = snapshot[snapshot.view];
  const showMenu = useContext(ChatItemMenuContext);
  const canReport = !!thread.report_turn_id && !!thread.report_status && thread.report_status !== "unknown";
  const secondary = [
    { id: "report", label: t("child.viewReport"), enabled: canReport, run: () => conversation.openReport() },
    ...(fork ? [{ id: "fork", label: t("child.fork"), enabled: true, run: () => fork({}) }] : []),
  ];
  const sendDisabled = conversation.submitBlocked !== null || snapshot.sending || !snapshot.draft.trim();
  return (
    <section className="child-thread-conversation" aria-busy={snapshot.loading} aria-label={t("child.conversationAria", thread.title ?? thread.thread_id)} data-thread-id={thread.thread_id}>
      <div className="child-thread-conversation-header">
        <strong><TooltipText tooltip={thread.title ?? t("child.conversation")}>{thread.title ?? t("child.conversation")}</TooltipText></strong>
        {conversation.streamFailure && <PanelFeedback summary={t("thread.sync.title", t("thread.sync.transcript"))}
          message={conversation.streamFailure.message} diagnostic={conversation.streamFailure.diagnostic}
          retry={conversation.streamFailure.retry} retrying={conversation.streamFailure.recovering} />}
        {snapshot.error && <PanelFeedback summary={failureSummary(snapshot.error)} message={snapshot.error}
          retry={snapshot.view === "report" ? conversation.openReport : conversation.refresh} />}
        <button type="button" onClick={conversation.close} aria-label={t("child.closeAria")}>{t("child.close")}</button>
      </div>
      <div className="child-thread-conversation-actions">
        <button type="button" onClick={() => void conversation.refresh()} disabled={snapshot.loading}><span className={`codicon codicon-refresh${snapshot.loading ? " codicon-modifier-spin" : ""}`} aria-hidden="true" />{t(snapshot.view === "report" ? "child.backToHistory" : "child.refreshConversation")}</button>
        {secondary.map(action => <button key={action.id} className={showMenu ? "child-thread-secondary" : undefined}
          type="button" disabled={snapshot.loading || !action.enabled} onClick={action.run}>{action.label}</button>)}
        {showMenu && <TooltipButton type="button" className="child-thread-more" aria-haspopup="menu" disabled={snapshot.loading}
          aria-label={t("child.moreActions")} tooltip={t("child.moreActions")} onClick={({ currentTarget }) =>
            showMenu({ source: currentTarget, anchor: currentTarget, actions: secondary.map(action => ({ ...action, tooltip: action.label })) })}>
          <span className="codicon codicon-ellipsis" aria-hidden="true" />
        </TooltipButton>}
        {conversation.owner && <ForkOriginActions key={thread.thread_id} workspaceId={conversation.media.workspaceId}
          sessionId={conversation.owner.sessionId} threadId={thread.thread_id} />}
        {page?.has_before ? <button type="button" onClick={() => void conversation.loadEarlier()} disabled={snapshot.loading}>{t("child.earlier")}</button> : null}
      </div>
      <ChatItemOwnerContext.Provider value={conversation.owner}>
        <TranscriptProcessRetentionContext.Provider value={visible ? conversation.retainProcess : null}>
          <ChildConversationTimeline page={page} threadId={thread.thread_id} loading={snapshot.loading} onFork={fork}
            media={conversation.media} streams={conversation.streams}
            report={snapshot.view === "report"}
            scopeKey={JSON.stringify([conversation.owner, snapshot.view])} retainBodies={conversation.retainExecutionBodies}
            loadDetails={conversation.loadProcessDetails}
            onError={conversation.reportHistoryError} />
        </TranscriptProcessRetentionContext.Provider>
      </ChatItemOwnerContext.Provider>
      {conversation.submissionRecovery && <MessageSubmissionRecovery {...conversation.submissionRecovery}
        onAccepted={() => { void conversation.refreshAfterSubmission(); }} />}
      <form onSubmit={(event) => { event.preventDefault(); if (!sendDisabled) void conversation.send(); }}>
        <label htmlFor={`child-thread-draft-${thread.thread_id}`}>{t("child.messageLabel")}</label>
        <textarea id={`child-thread-draft-${thread.thread_id}`} value={snapshot.draft} onChange={(event) => conversation.setDraft(event.target.value)} rows={3} disabled={snapshot.sending} />
        <TooltipButton type="submit" aria-disabled={sendDisabled}
          tooltip={conversation.submitBlocked ?? (snapshot.accepted ? t("child.accepted", snapshot.accepted.job_id) : undefined)}>
          {snapshot.sending ? t("child.sending") : t("child.send")}
        </TooltipButton>
      </form>
    </section>
  );
}
