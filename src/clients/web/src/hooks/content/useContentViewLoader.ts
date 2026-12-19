import { t } from "../../../../shared/core/i18n/index.js";
import { useCallback } from "react";
import type { Session } from "../../types/backend";
import type { ConversationContentView } from "../../types/frontend";
import { resetAgentStateFields, useAgentStateSnapshotLoader } from "../runtime/useAgentStateSnapshot";
import { useRequestLogLoader } from "../runtime/useRequestLogLoader";
import { useSessionResourceLoader } from "../session/useSessionResourceLoader";
import type { SetAppState } from "../contentViewLoaderTypes";

export function useContentViewLoader({
  apiPort,
  currentSession,
  currentSessionGatewayWorkspaceId,
  setState,
}: {
  apiPort: number;
  currentSession: Session | null;
  currentSessionGatewayWorkspaceId: string | null;
  setState: SetAppState;
}) {
  const {
    invalidateAgentState,
    loadAgentStateMessageRawContent,
    refreshAgentStateSnapshot,
  } = useAgentStateSnapshotLoader({
    apiPort,
    workspaceId: currentSessionGatewayWorkspaceId,
    setState,
  });
  const {
    invalidateLLMRequestLogs,
    refreshLLMRequestLogs,
  } = useRequestLogLoader({
    apiPort,
    workspaceId: currentSessionGatewayWorkspaceId,
    setState,
  });
  const {
    controlSessionResource,
    invalidateSessionResources,
    refreshSessionResources,
  } = useSessionResourceLoader({
    apiPort,
    currentSession,
    workspaceRequestKey: currentSessionGatewayWorkspaceId,
    setState,
  });

  const switchContentView = useCallback(
    async (view: ConversationContentView) => {
      if (view !== "requests") invalidateLLMRequestLogs();
      if (view === "default") {
        invalidateAgentState();
        invalidateSessionResources();
        setState((prev) => ({
          ...prev,
          contentView: "default",
          agentStateLoading: false,
          agentStateError: null,
          llmRequestLogsLoading: false,
          llmRequestLogsError: null,
          sessionResourcesLoading: false,
          sessionResourcesError: null,
          status: t("content.default"),
        }));
        return;
      }

      if (view === "events") {
        invalidateAgentState();
        invalidateSessionResources();
        setState((prev) => ({
          ...prev,
          contentView: "events",
          agentStateLoading: false,
          agentStateError: null,
          llmRequestLogsLoading: false,
          llmRequestLogsError: null,
          sessionResourcesLoading: false,
          sessionResourcesError: null,
          status: t("content.events"),
        }));
        return;
      }

      if (view === "requests") {
        invalidateAgentState();
        invalidateSessionResources();
        if (!currentSession) {
          setState((prev) => ({
            ...prev,
            contentView: "requests",
            llmRequestLogs: [],
            llmRequestLogsLoadedAt: new Date().toISOString(),
            llmRequestLogsNextCursor: null,
            llmRequestLogsLoading: false,
            llmRequestLogsError: t("content.noRequests"),
            status: t("content.noRequestsStatus"),
          }));
          return;
        }
        setState((prev) => ({
          ...prev,
          contentView: "requests",
          llmRequestLogsLoading: true,
          llmRequestLogsError: null,
          status: t("content.loadingRequests"),
        }));
        return;
      }

      if (view === "resources") {
        invalidateAgentState();
        if (!currentSession) {
          setState((prev) => ({
            ...prev,
            contentView: "resources",
            sessionResources: [],
            sessionResourcesLoadedAt: new Date().toISOString(),
            sessionResourcesLoading: false,
            sessionResourcesError: null,
            status: t("content.noResourcesStatus"),
          }));
          return;
        }
        setState((prev) => ({
          ...prev,
          contentView: "resources",
          sessionResourcesLoading: true,
          sessionResourcesError: null,
          status: t("content.loadingResources"),
        }));
        return;
      }

      if (!currentSession) {
        invalidateAgentState();
        setState((prev) => ({
          ...resetAgentStateFields(prev, {
            loadedAt: new Date().toISOString(),
            error: t("content.noContext"),
          }),
          contentView: "agent",
          status: t("content.noContextStatus"),
        }));
        return;
      }

      await refreshAgentStateSnapshot(currentSession.session_id);
    },
    [
      currentSession,
      invalidateAgentState,
      invalidateLLMRequestLogs,
      invalidateSessionResources,
      refreshAgentStateSnapshot,
      setState,
    ],
  );

  return {
    controlSessionResource,
    invalidateAgentState,
    loadAgentStateMessageRawContent,
    refreshAgentStateSnapshot,
    refreshLLMRequestLogs,
    refreshSessionResources,
    switchContentView,
  };
}
