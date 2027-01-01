// 前端内部类型
import type {
  Agent,
  GatewayWorkspace,
  LLMRequestLogSummaryDTO,
  Message,
  Session,
  ThreadSelectionDTO,
  SessionCompactResult,
  SessionGoal,
  SessionResource,
  TraceEvent,
  TurnResponseItem,
  TurnSummary,
  WebUiSettings,
  JobStatus,
} from "./backend";
import type { SessionTurnTimeline } from "../state/session/turnTimeline";
import type { MessageStreamState } from "../state/messageStream/index";

export type ConversationContentView =
  | "default"
  | "events"
  | "requests"
  | "resources"
  | "agent";

export type CreatableSessionConnectionKind = "terminal" | "browser";

export type QuickForkDestination = "child_thread" | "child_session";

export interface SessionForkSourceSelection {
  anchorMode?: "before" | "inclusive";
  threadId?: string; turnId?: string; itemId?: string; upperBoundItemId?: string; groupItemIds?: readonly string[];
  sourceViewId?: string; sourceViewRevision?: number;
  quickDestination?: QuickForkDestination;
}

export type FrontendEventSource =
  | "frontend"
  | "initial_load"
  | "recovery"
  | "sse";

interface FrontendReceivedEventBase {
  id: string;
  sessionId: string;
  receivedAt: string;
  source: FrontendEventSource;
}

export interface FrontendReceivedTraceEvent extends FrontendReceivedEventBase {
  kind: "trace";
  event: TraceEvent;
}

export interface FrontendReceivedLifecycleEvent
  extends FrontendReceivedEventBase {
  kind: "frontend";
  type:
    | "session_selected"
    | "session_created"
    | "session_context_forked"
    | "session_renamed"
    | "agent_switched"
    | "model_switched"
    | "context_compacted"
    | "session_load_started"
    | "session_load_completed"
    | "session_load_failed";
  title: string;
  detail?: string;
  payload?: Record<string, unknown>;
}

export type FrontendReceivedEvent =
  | FrontendReceivedTraceEvent
  | FrontendReceivedLifecycleEvent;

export type SupplementalConversationInput = (import("./protocol").TurnUserMessage | import("./protocol").TurnUserMessageSummary) & {
  supplement_item_id: string;
};

export interface ConversationView {
  conversationId: string;
  /**
   * history 只允许使用 Turn projection；live 只允许使用 pending/SSE 状态。
   * 活动 Turn 终止后必须先移除 live 视图，再由历史 projection 建立 history 视图。
   */
  displayMode: "history" | "live";
  /** 展示历史中的权威 Turn 身份；待处理消息和旧诊断路径没有该字段。 */
  turnId?: string;
  executionId?: string;
  turnStartedAt?: string;
  taskTrigger?: string;
  turnRevision?: number;
  /** 远处历史正文已释放，进入渲染范围时从权威历史补读。 */
  bodyEvicted?: true;
  /** 实际历史读取快照；不能用当前活动会话或时间线最新快照替代。 */
  sourceViewId?: string;
  sourceViewRevision?: number;
  turnOrdinal?: number;
  /** DTO/展示形状；full 不表示 include 过滤后的活动正文已经全部加载。 */
  turnItemsView?: "summary" | "full";
  rootLogicalItemOrdinal?: number;
  /** 后端 Turn 原始状态；status 是前端为展示折叠后的状态。 */
  turnStatus?: JobStatus | "truncated";
  /** 原终态提交的失败事实；不从 Item 或工具 attempt 推断。 */
  turnFailure?: TurnSummary["failure"];
  firstModelRequest?: TurnSummary["first_model_request"];
  lastModelRequest?: TurnSummary["last_model_request"];
  activityStats?: Pick<import("./backend").TurnActivityStats, "counts" | "groups"> & {
    awaitingOutline?: boolean;
    duration_ms: number | null;
    item_count: number;
    first_item_sequence?: number | null;
    last_item_sequence?: number | null;
  };
  activityOutline?: import("../state/session/turnBodyRetention").ActivityOutline;
  /** 原历史详情受预算限制；轮廓补读仍沿同一个 Item 游标。 */
  historyTruncated?: boolean;
  historyGaps?: TurnSummary["history_gaps"];
  rootInputItemId?: string;
  sessionId: string;
  /** pending-request 提供的精确 thread 归属，不从消息 DTO 或展示坐标推导。 */
  threadId?: string;
  userMessage: Message | null;
  /** 原 Turn 内的补充输入；沿历史正文窗口释放，不建立普通队列项。 */
  supplementalInputs?: SupplementalConversationInput[];
  /** 当历史 trace 不完整时，用持久化 Assistant 消息恢复最终正文。 */
  assistantMessages?: Message[];
  thinkingBlocks?: Array<{
    kind: "reasoning" | "summary" | "encrypted";
    text: string;
  }>;
  toolSummary?: Array<{
    tool_name: string;
    status: string;
    tool_call_id?: string | null;
  }>;
  activityItems?: import("../state/messageStream/types").LiveActivityItem[];
  responseItems?: TurnResponseItem[];
  messageStream?: {
    turnStreamId?: MessageStreamState["turnStreamId"];
    waitingToolCount?: number;
    agentLoopStatus?: MessageStreamState["agentLoopStatus"];
    connectionStatus: MessageStreamState["connectionStatus"];
    streamStatus: MessageStreamState["streamStatus"];
    terminalOutcome?: MessageStreamState["terminalOutcome"];
    lastEventSeq: number;
    failure: MessageStreamState["failure"];
    protocolError?: MessageStreamState["protocolError"];
    activeState?: MessageStreamState["activeState"];
    currentModelCallId?: MessageStreamState["currentModelCallId"];
    modelCalls?: MessageStreamState["modelCalls"];
    recovery?: MessageStreamState["recovery"];
    activities?: MessageStreamState["activities"];
    resumable: boolean;
  };
  events: TraceEvent[];
  status: "queued" | "running" | "done" | "error";
  jobId: string | null;
  pending: boolean;
  pendingSubmissionId?: string;
  activeJobOverlay?: boolean;
  queueOperationId?: string;
  /** 已接受的非用户普通输入，只供 Composer 队列展示。 */
  queueSourcePreview?: Pick<Message, "content" | "attachments">;
  pendingSteering?: boolean;
  steeringNotApplied?: boolean;
  enqueueSequence?: number;
  waitingReason?: string | null;
  modelWait?: { retryAt?: string };
  queueSnapshotVersion?: number;
  queueThreadRevision?: number;
  queueReorderable?: boolean;
  queueWithdrawable?: boolean;
  queueEditable?: boolean;
  queueSteerable?: boolean;
  queuePage?: { count: number; nextAfterCommit?: number };
  pendingPosition?: number;
  /** 后端 dispatch 快照直投的队列事实：排队 Job 数与含活动 Job 的待处理总数。 */
  queuedJobCount?: number;
  pendingJobCount?: number;
  /** 阻塞当前排队 Job 的活动 Job；由后端 dispatch 快照直投。 */
  blockedByJobId?: string | null;
  source: "turn" | "pending";
}

export interface ConversationTokenUsage {
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
  cacheReadInputTokens: number | null;
  modelCalls: number;
  reportedModelCalls: number;
}

export interface ConversationModelUsage {
  finalModelId: string;
}

export interface SessionAttachmentSummary {
  count: number;
  names: string[];
  latestAt: string | null;
}

export interface AppState {
  apiPort: number | null;
  gatewayWorkspaces: GatewayWorkspace[];
  gatewayWorkspaceDirectoryCursor?: string | null;
  activeGatewayWorkspaceId: string | null;
  sessionsByWorkspace: Map<string, Session[]>;
  sessionGatewayWorkspaceById: Map<string, string>;
  removingGatewayWorkspaceIds: Set<string>;
  sessionHistoryReloadNonce: number;
  sessionHistoryReconcileNonce?: number;
  workspaceSwitching: boolean;
  gatewayError: string | null;
  /** 当前的 gatewayWorkspaces 是否已不可信：Gateway 刷新整体失败或部分工作区
   * 的会话列表读取失败时置真，UI 不得把这份数据当作当前权威结构展示。 */
  gatewayWorkspacesStale: boolean;
  browserViewScope?: string;

  uiSettings: WebUiSettings;
  uiSettingsLoaded: boolean;
  workspaceName: string | null;
  agents: Agent[];
  sessions: Session[];
  sessionAttachmentSummaries: Map<string, SessionAttachmentSummary>;
  currentSession: Session | null;
  threadSelection: ThreadSelectionDTO | null;
  currentSessionWorkspaceId: string | null;
  turnTimelinesByThreadScope: Map<string, SessionTurnTimeline>;
  messageStreamsByTurnStream?: Map<string, MessageStreamState>;
  llmRequestLogs: LLMRequestLogSummaryDTO[];
  llmRequestLogsLoadedAt: string | null;
  llmRequestLogsNextCursor: string | null;
  llmRequestLogsLoading: boolean;
  llmRequestLogsError: string | null;
  sessionResources: SessionResource[];
  sessionResourcesLoadedAt: string | null;
  sessionResourcesLoading: boolean;
  sessionResourcesError: string | null;
  eventQueuesByThreadScope: Map<string, FrontendReceivedEvent[]>;
  sessionTraceHistoryByThreadScope: Map<string, SessionTraceHistoryState>;
  pendingConversations: Map<string, ConversationView[]>;
  pendingQueueVersions: Map<string, Map<string, number>>;
  activeJobIdsByThreadScope: Map<string, string>;
  status: string;
  error: string | null;
  isBootstrapping: boolean;
  expandDetails: boolean;
  agentSessionsPanelOpen: boolean;
  contentView: ConversationContentView;
  agentStateJsonl: string;
  agentStateToolDiagnostics?: import("@backyard/protocol/json/workspace/v2/public").ToolDiagnostics;
  agentStateMessageCount: number;
  agentStateLoadedAt: string | null;
  agentStateLoading: boolean;
  agentStateError: string | null;
  compactLoading: boolean;
  lastCompactResult: SessionCompactResult | null;
  currentGoal: SessionGoal | null;
  currentGoalSessionId: string | null;
  currentGoalControlRevision: number;
  currentGoalSyncVersion: number;
  threadSyncIssues: import("../state/threadStatus").ThreadSyncIssues;
  goalLoading: boolean;
  goalError: string | null;
}

export interface SessionTraceHistoryState {
  scopeKey: string;
  generation: number;
  items: TraceEvent[];
  nextCursor: string | null;
  hasMore: boolean;
  loading: boolean;
  loadingOlder: boolean;
  error: string | null;
}
