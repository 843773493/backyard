import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from '../../../../shared/core/i18n/index.js';
import type { RequestLogNavigation } from "../../hooks/runtime/useRequestLogNavigation";
import type { TraceNavigation } from "../../hooks/runtime/useTraceNavigation";
import type { DisclosureOverrides } from "../../state/timeline/transcriptNodes";
import {
  lazy,
  Suspense,
  useContext,
  useEffect,
  useState,
  type ComponentProps,
  type ReactNode,
} from "react";
import BootstrapState from "./BootstrapState";
import ChatPanel from "../panels/ChatPanel";
import { showsConversation } from "../../state/contentViews";
import { TranscriptVisibilityContext } from "../chat/TranscriptViewContext";
import type { TranscriptViewportPosition } from "../chat/useTranscriptNavigation";
import { FRONTEND_EVENT_QUEUE_LIMIT } from "../../state/traceEvents";
import type { SessionTurnTimeline } from "../../state/session/turnTimeline";
import type {
  LLMRequestLogSummaryDTO,
  Session,
} from "../../types/backend";
import type {
  ConversationContentView,
  ConversationView,
  FrontendReceivedEvent,
  SessionTraceHistoryState,
} from "../../types/frontend";

const AgentStatePanel = lazy(() => import("../panels/inspectionPanels/AgentStatePanel"));
const EventQueuePanel = lazy(() => import("../panels/inspectionPanels/EventQueuePanel"));
const RequestLogPanel = lazy(() => import("../panels/inspectionPanels/RequestLogPanel"));

/**
 * 主窗口会话区的四个内容视图槽：上下文状态、事件、请求与会话记录。
 *
 * 四个槽共用「保留外壳 + 隐藏」编排；检视面板首次打开时才挂载，之后隐藏保留，
 * 避免首屏初始化未访问的面板。启动失败与启动骨架也由本组件在应用外壳层处理。
 */

type ChatPanelProps = ComponentProps<typeof ChatPanel>;

interface ContentViewSlotsProps extends Pick<
  ChatPanelProps,
  | "onLoadOlderMessages"
  | "onLoadNewerMessages"
  | "onLoadLatestMessages"
  | "onLoadAroundTurn"
  | "onLoadTurnDetails"
  | "onRetainTurnBodies"
  | "onLoadAgentStateMessageRawContent"
  | "onReplayTurn"
  | "onOpenAttachment"
  | "onForkConversation"
  | "onViewStateChange"
  | "onViewStateRestoreStatus"
  | "onNavigationNoticeChange"
  | "messageNavigation"
  | "onCloseMessageNavigation"
  | "onViewportReady"
> {
  error: string | null;
  isBootstrapping: boolean;
  onRetryGatewayState: () => Promise<void>;
  contentView: ConversationContentView;
  apiPort: number;
  workspaceId: string | null;
  session: Session | null;
  sessionId: string | null;
  hasActiveSession: boolean;
  activeSessionCacheKey: string | null;
  expandedDetails: boolean;
  agentStateJsonl: string;
  agentStateToolDiagnostics?: import("@backyard/protocol/json/workspace/v2/public").ToolDiagnostics;
  agentStateMessageCount: number;
  agentStateLoadedAt: string | null;
  agentStateLoading: boolean;
  agentStateError: string | null;
  receivedEvents: FrontendReceivedEvent[];
  activeTraceHistory: SessionTraceHistoryState | null;
  onLoadOlderTraceHistory: () => Promise<number>;
  onRetryTraceHistory: () => Promise<void>;
  traceNavigation?: TraceNavigation;
  onCloseTraceNavigation?: () => void;
  requestLogNavigation?: RequestLogNavigation;
  onCloseRequestLogNavigation?: () => void;
  requestViewVisible: boolean;
  requestLogs: LLMRequestLogSummaryDTO[];
  requestLogsLoading: boolean;
  requestLogsError: string | null;
  requestLogsLoadedAt: string | null;
  onRetryRequestLogs: () => void;
  onLoadOlderRequestLogs?: () => void;
  conversations: ConversationView[];
  cachedConversation?: ReactNode;
  activeTurnTimeline: SessionTurnTimeline | null;
  historyWindowReady?: boolean;
  initialDisclosures?: DisclosureOverrides;
  initialProcessAnchors?: TranscriptViewportPosition["processAnchors"];
}

function ContentViewSlot({
  visible,
  mountAfterFirstVisit = false,
  children,
}: {
  visible: boolean;
  mountAfterFirstVisit?: boolean;
  children: ReactNode;
}) {
  const editorVisible = useContext(TranscriptVisibilityContext);
  const [hasBeenVisible, setHasBeenVisible] = useState(visible);
  const shouldRenderChildren = !mountAfterFirstVisit || hasBeenVisible || visible;
  const slotChildren = mountAfterFirstVisit ? (
    <Suspense
      fallback={
        <div className="empty-state" role="status">
          {t('shell.bootstrap.panelLoading')}
        </div>
      }
    >
      {children}
    </Suspense>
  ) : children;

  useEffect(() => {
    if (mountAfterFirstVisit && visible && !hasBeenVisible) {
      setHasBeenVisible(true);
    }
  }, [hasBeenVisible, mountAfterFirstVisit, visible]);

  return (
    <div
      className={`content-view-slot${visible ? "" : " preserve-mounted-hidden"}`}
      hidden={!visible}
    >
      <TranscriptVisibilityContext.Provider value={editorVisible && visible}>
        {shouldRenderChildren ? slotChildren : null}
      </TranscriptVisibilityContext.Provider>
    </div>
  );
}

export default function ContentViewSlots({
  error,
  isBootstrapping,
  onRetryGatewayState,
  contentView,
  apiPort,
  workspaceId,
  session,
  sessionId,
  hasActiveSession,
  activeSessionCacheKey,
  expandedDetails,
  agentStateJsonl,
  agentStateToolDiagnostics,
  agentStateMessageCount,
  agentStateLoadedAt,
  agentStateLoading,
  agentStateError,
  receivedEvents,
  activeTraceHistory,
  onLoadOlderTraceHistory,
  onRetryTraceHistory,
  traceNavigation,
  onCloseTraceNavigation,
  requestLogNavigation,
  onCloseRequestLogNavigation,
  requestViewVisible,
  requestLogs,
  requestLogsLoading,
  requestLogsError,
  requestLogsLoadedAt,
  onRetryRequestLogs,
  onLoadOlderRequestLogs,
  conversations,
  cachedConversation,
  activeTurnTimeline,
  historyWindowReady = true,
  initialDisclosures,
  initialProcessAnchors,
  onLoadOlderMessages,
  onLoadNewerMessages,
  onLoadLatestMessages,
  onLoadAroundTurn,
  messageNavigation,
  onCloseMessageNavigation,
  onViewportReady,
  onLoadTurnDetails,
  onRetainTurnBodies,
  onLoadAgentStateMessageRawContent,
  onReplayTurn,
  onOpenAttachment,
  onForkConversation,
  onViewStateChange,
  onViewStateRestoreStatus,
  onNavigationNoticeChange,
}: ContentViewSlotsProps) {
  if (error) {
    return (
      <div className="empty-state error-state bkyd-error-notice" role="alert">
        <div className="error-title">{t('shell.bootstrap.failed')}</div>
        <div className="error-message failure-summary">{failureSummary(error)}</div>
        <button
          type="button"
          className="button-with-icon bkyd-error-action"
          onClick={() => void onRetryGatewayState().catch(() => undefined)}
        >
          {t('shell.bootstrap.reloadWorkspace')}
        </button>
      </div>
    );
  }

  if (isBootstrapping) {
    return <BootstrapState onRetry={onRetryGatewayState} />;
  }

  const conversationVisible = showsConversation(contentView);
  return (
    <>
      <ContentViewSlot visible={contentView === "agent"} mountAfterFirstVisit>
        <AgentStatePanel
          port={apiPort}
          workspaceId={workspaceId ?? ""}
          session={session}
          active={contentView === "agent"}
          jsonl={agentStateJsonl}
          diagnostics={agentStateToolDiagnostics}
          messageCount={agentStateMessageCount}
          loadedAt={agentStateLoadedAt}
          loading={agentStateLoading}
          error={agentStateError}
        />
      </ContentViewSlot>
      <ContentViewSlot visible={contentView === "events"} mountAfterFirstVisit>
        <EventQueuePanel
          navigation={traceNavigation} onCloseNavigation={onCloseTraceNavigation}
          items={receivedEvents}
          limit={FRONTEND_EVENT_QUEUE_LIMIT}
          sessionId={sessionId ?? ""}
          scopeKey={activeSessionCacheKey ?? ""}
          active={contentView === "events"}
          historyLoading={activeTraceHistory?.loading ?? false}
          historyLoadingOlder={activeTraceHistory?.loadingOlder ?? false}
          historyHasMore={activeTraceHistory?.hasMore ?? false}
          historyError={activeTraceHistory?.error ?? null}
          onLoadOlderHistory={onLoadOlderTraceHistory}
          onRetryHistory={() => void onRetryTraceHistory()}
        />
      </ContentViewSlot>
      <ContentViewSlot visible={contentView === "requests"} mountAfterFirstVisit>
        <RequestLogPanel
          key={activeSessionCacheKey}
          apiPort={apiPort} workspaceId={workspaceId}
          navigation={requestLogNavigation} onCloseNavigation={onCloseRequestLogNavigation}
          logs={requestLogs}
          loading={requestLogsLoading}
          error={requestLogsError}
          loadedAt={requestLogsLoadedAt}
          sessionId={sessionId ?? ""}
          scopeKey={activeSessionCacheKey ?? ""}
          active={requestViewVisible && contentView === "requests"}
          onRetryRequestLogs={onRetryRequestLogs}
          onLoadOlderRequestLogs={onLoadOlderRequestLogs}
        />
      </ContentViewSlot>
      <ContentViewSlot visible={conversationVisible}>
        {cachedConversation ?? <ChatPanel
          apiPort={apiPort}
          workspaceId={workspaceId}
          sessionId={sessionId}
          threadId={activeTurnTimeline?.threadId ?? null}
          conversations={conversations}
          internalExecutions={activeTurnTimeline?.internalExecutions ?? []}
          expandDetails={expandedDetails}
          hasActiveSession={hasActiveSession}
          hasOlderMessages={activeTurnTimeline?.hasBefore ?? false}
          loadingOlderMessages={activeTurnTimeline?.loadingBefore ?? false}
          hasNewerMessages={activeTurnTimeline?.hasAfter ?? false}
          loadingNewerMessages={activeTurnTimeline?.loadingAfter ?? false}
          // 缓存可以先画，但只有本次历史 reader 校验并接管后才能消费定位意图。
          historyLoading={hasActiveSession && (
            !historyWindowReady || !activeTurnTimeline || activeTurnTimeline.generation === 0 || activeTurnTimeline.phase === "bootstrapping"
          )}
          projectionState={activeTurnTimeline?.projectionState ?? "ready"}
          historyError={activeTurnTimeline?.error ?? null}
          onLoadOlderMessages={onLoadOlderMessages}
          onLoadNewerMessages={onLoadNewerMessages}
          onLoadLatestMessages={onLoadLatestMessages}
          onLoadAroundTurn={onLoadAroundTurn}
          messageNavigation={messageNavigation}
          onCloseMessageNavigation={onCloseMessageNavigation}
          onViewportReady={onViewportReady}
          onLoadTurnDetails={onLoadTurnDetails}
          onRetainTurnBodies={onRetainTurnBodies}
          onLoadAgentStateMessageRawContent={onLoadAgentStateMessageRawContent}
          onReplayTurn={onReplayTurn}
          onOpenAttachment={onOpenAttachment}
          onForkConversation={onForkConversation}
          initialDisclosures={initialDisclosures}
          initialProcessAnchors={initialProcessAnchors}
          onViewStateChange={onViewStateChange}
          onViewStateRestoreStatus={onViewStateRestoreStatus}
          onNavigationNoticeChange={onNavigationNoticeChange}
        />}
      </ContentViewSlot>
    </>
  );
}
