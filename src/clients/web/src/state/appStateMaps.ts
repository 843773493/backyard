import type { AppState } from "../types/frontend";

export function cloneMaps(state: AppState): AppState {
  return {
    ...state,
    eventQueuesByThreadScope: new Map(state.eventQueuesByThreadScope),
    sessionTraceHistoryByThreadScope: new Map(state.sessionTraceHistoryByThreadScope),
    pendingConversations: new Map(state.pendingConversations),
    pendingQueueVersions: new Map(state.pendingQueueVersions),
    activeJobIdsByThreadScope: new Map(state.activeJobIdsByThreadScope),
    sessionAttachmentSummaries: new Map(state.sessionAttachmentSummaries),
    sessionsByWorkspace: new Map(state.sessionsByWorkspace),
    sessionGatewayWorkspaceById: new Map(state.sessionGatewayWorkspaceById),
    removingGatewayWorkspaceIds: new Set(state.removingGatewayWorkspaceIds),
    turnTimelinesByThreadScope: new Map(state.turnTimelinesByThreadScope ?? []),
    messageStreamsByTurnStream: new Map(state.messageStreamsByTurnStream ?? []),
  };
}
