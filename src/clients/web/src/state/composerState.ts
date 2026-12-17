import type { Agent, GatewayWorkspace, Session, SessionGoal, ThreadSelectionDTO, WebUiSettings } from "../types/backend";
import type { AppState, ConversationContentView } from "../types/frontend";

export interface ComposerStateSnapshot {
  apiPort: number | null;
  activeGatewayWorkspaceId: string | null;
  gatewayWorkspaces: GatewayWorkspace[];
  browserViewScope: string | null;
  uiSettings: WebUiSettings;
  agents: Agent[];
  currentSession: Session | null;
  threadSelection: ThreadSelectionDTO | null;
  currentSessionWorkspaceId: string | null;
  contentView: ConversationContentView;
  currentGoal: SessionGoal | null;
  currentGoalSessionId: string | null;
  currentGoalControlRevision: number;
  goalLoading: boolean;
  goalError: string | null;
  sessionExecutionSyncError: string | null;
  compactLoading: boolean;
  currentActiveJobId: string | null;
  queuedPendingCount: number;
}

export function selectComposerState(
  state: AppState,
  sessionCacheKey: string | null,
): ComposerStateSnapshot {
  const pendingConversations = sessionCacheKey
    ? state.pendingConversations.get(sessionCacheKey) ?? []
    : [];
  return {
    apiPort: state.apiPort,
    activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    gatewayWorkspaces: state.gatewayWorkspaces,
    browserViewScope: state.browserViewScope ?? null,
    uiSettings: state.uiSettings,
    agents: state.agents,
    currentSession: state.currentSession,
    threadSelection: state.threadSelection,
    currentSessionWorkspaceId: state.currentSessionWorkspaceId,
    contentView: state.contentView,
    currentGoal: state.currentGoal,
    currentGoalSessionId: state.currentGoalSessionId,
    currentGoalControlRevision: state.currentGoalControlRevision,
    goalLoading: state.goalLoading,
    goalError: state.goalError,
    sessionExecutionSyncError: state.sessionExecutionSyncError,
    compactLoading: state.compactLoading,
    currentActiveJobId: sessionCacheKey
      ? state.activeJobIdsByThreadScope.get(sessionCacheKey) ?? null
      : null,
    queuedPendingCount: pendingConversations.filter(
      (conversation) => conversation.pending && conversation.status === "queued",
    ).length,
  };
}

export function reuseComposerStateSnapshot(
  previous: ComposerStateSnapshot | null,
  next: ComposerStateSnapshot,
): ComposerStateSnapshot {
  if (!previous) {
    return next;
  }
  const keys = Object.keys(next) as Array<keyof ComposerStateSnapshot>;
  return keys.every((key) => Object.is(previous[key], next[key]))
    ? previous
    : next;
}
