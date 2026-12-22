import { useEffect } from "react";
import type { SessionLifecycleContext } from "./lifecycle/sessionLifecycleContext";
import { useSessionAgentModelActions } from "./lifecycle/useSessionAgentModelActions";
import { useSessionCatalogActions } from "./lifecycle/useSessionCatalogActions";
import { useSessionCreationActions } from "./lifecycle/useSessionCreationActions";
import { useSessionSelectionActions } from "./lifecycle/useSessionSelectionActions";

export { refreshCurrentSessionCatalogOwner } from "./lifecycle/sessionCatalogOwnerRefresh";

export function useSessionLifecycleActions(context: SessionLifecycleContext) {
  // 仅在已提交的 owner 离开时作废旧请求；React 合并 A→B→A 时保留 A 的订阅。
  useEffect(() => () => context.invalidateAgentState(), [
    context.currentSession?.session_id,
    context.currentSessionGatewayWorkspaceId,
    context.invalidateAgentState,
  ]);

  const selectionActions = useSessionSelectionActions(context);
  const creationActions = useSessionCreationActions(context);
  const catalogActions = useSessionCatalogActions(context);
  const agentModelActions = useSessionAgentModelActions(context);

  return {
    createSession: creationActions.createSession,
    deleteSession: catalogActions.deleteSession,
    forkSessionContext: creationActions.forkSessionContext,
    renameSession: catalogActions.renameSession,
    setSessionArchived: catalogActions.setSessionArchived,
    setSessionParent: catalogActions.setSessionParent,
    selectSession: selectionActions.selectSession,
    selectWorkspaceSession: selectionActions.selectWorkspaceSession,
    switchAgent: agentModelActions.switchAgent,
    switchModelPlan: agentModelActions.switchModelPlan,
    restoreAgentIdleTiming: agentModelActions.restoreAgentIdleTiming,
  };
}
