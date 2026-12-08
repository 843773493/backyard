import type { AppState } from "../types/frontend";

export function cloneMaps(state: AppState): AppState {
  return {
    ...state,
    eventQueuesBySession: new Map(state.eventQueuesBySession),
    sessionTraceHistoryBySession: new Map(state.sessionTraceHistoryBySession),
    pendingConversations: new Map(state.pendingConversations),
    pendingQueueVersions: new Map(state.pendingQueueVersions),
    activeJobIdsBySession: new Map(state.activeJobIdsBySession),
    sessionViewStates: new Map(state.sessionViewStates),
    sessionAttachmentSummaries: new Map(state.sessionAttachmentSummaries),
    sessionsByWorkspace: new Map(state.sessionsByWorkspace),
    sessionGatewayWorkspaceById: new Map(state.sessionGatewayWorkspaceById),
    removingGatewayWorkspaceIds: new Set(state.removingGatewayWorkspaceIds),
    turnTimelinesBySession: new Map(state.turnTimelinesBySession ?? []),
    messageStreamsByTurnStream: new Map(state.messageStreamsByTurnStream ?? []),
  };
}
