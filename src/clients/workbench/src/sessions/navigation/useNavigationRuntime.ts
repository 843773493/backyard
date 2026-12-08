import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, localDefaultWorkspaceKey, nullableGatewayWorkspaceKey } from "../../../../web/src/api/workspaceIdentity.js";
import { browserGatewayId, getBrowserUiSettings } from "../../../../web/src/hooks/settings/browserUiSettings.js";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { getSession } from '../../../../web/src/api.js';
import { listGatewayWorkspaces, watchGatewayManagementTargets } from '../../../../web/src/gatewayApi.js';
import { INITIAL_APP_STATE } from '../../../../web/src/hooks/app/appStateSeed.js';
import { cloneMaps } from '../../../../web/src/state/appStateMaps.js';
import { withFreshGatewayWorkspaceList } from '../../../../web/src/state/gatewayWorkspaceState.js';
import { createSerialTaskQueue } from '../../../../web/src/hooks/runtime/serialTaskQueue.js';
import { createSessionCatalogOutboxRuntime } from '../../../../web/src/hooks/session/sessionCatalogOutboxRuntime.js';
import { useSessionCreationActions } from '../../../../web/src/hooks/session/lifecycle/useSessionCreationActions.js';
import { useSessionCatalogActions } from '../../../../web/src/hooks/session/lifecycle/useSessionCatalogActions.js';
import { useGatewayWorkspaceActivation } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceActivation.js';
import { useGatewayWorkspaceHierarchy } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceHierarchy.js';
import { useGatewayWorkspaceMutations } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceMutations.js';
import { useGatewayWorkspaceRuntimeLifecycle } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceRuntimeLifecycle.js';
import { useWorkspaceRefreshOrchestration } from '../../../../web/src/hooks/workspace/useWorkspaceRefreshOrchestration.js';
import { useUiSettingsController } from '../../../../web/src/hooks/settings/useUiSettingsController.js';
import { useWorkspaceSessionActivity } from '../../../../web/src/hooks/workspace/useWorkspaceSessionActivity.js';
import { requireGatewayWorkspaceRequestTarget, type GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { AppState } from '../../../../web/src/types/frontend.js';
import type { Session, WebUiSettings } from '../../../../web/src/types/backend.js';
import { gateway } from '../../workspace/agentApi.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';

/** 导航持有目录镜像；聊天与流式运行状态仍由各个 Editor 的显式 owner 管理。 */
export function useNavigationRuntime(
  onSessionCreated: (session: Session, workspaceKey: string | null) => Promise<void>,
  onError: (message: string) => void,
  refreshSessionOwner: (target: GatewayWorkspaceRequestTarget, signal: AbortSignal) => Promise<void>,
) {
  const [state, setState] = useState<AppState>(() => ({ ...cloneMaps(INITIAL_APP_STATE), apiPort: 0 }));
  useEffect(() => {
    // 初始导航还没有身份，不能覆盖其它原生视图已经完成的 Gateway 初始化。
    if (state.isBootstrapping && !state.browserViewScope) return;
    workspaceContext.publish({ gatewayId: state.browserViewScope ?? null, workspaces: state.gatewayWorkspaces, activeId: state.activeGatewayWorkspaceId,
      settings: state.uiSettingsLoaded ? state.uiSettings : null, loading: state.isBootstrapping || state.workspaceSwitching,
      error: state.gatewayError });
  }, [state.browserViewScope, state.gatewayWorkspaces, state.activeGatewayWorkspaceId, state.uiSettings, state.uiSettingsLoaded,
    state.isBootstrapping, state.workspaceSwitching, state.gatewayError]);
  const latestStateRef = useRef(state); latestStateRef.current = state;
  const readState = useCallback(() => latestStateRef.current, []);
  const setStatus = useCallback((status: string) => setState(previous => ({ ...previous, status })), []);
  const reportError = useCallback((message: string) => {
    setStatus(message);
    onError(message);
  }, [onError, setStatus]);
  const selectionIntentRef = useRef(0), gatewayListRequestRef = useRef(0);
  const [queue] = useState(createSerialTaskQueue);
  const [catalog] = useState(() => createSessionCatalogOutboxRuntime({ apiPort: 0, onError: reportError, refreshSessionOwner }));
  useLayoutEffect(() => {
    catalog.setObservableWorkspaces(new Set(state.gatewayWorkspaces
      .filter(workspace => workspace.status === 'ready').map(gatewayWorkspaceKey)));
  }, [catalog, state.gatewayWorkspaces]);
  useEffect(() => () => catalog.dispose(), [catalog]);
  const catalogSnapshot = useSyncExternalStore(catalog.subscribe, catalog.getSnapshot, catalog.getSnapshot);
  const invalidateWorkspaceRefreshes = useCallback(() => { gatewayListRequestRef.current += 1; }, []);
  const refreshSessions = useCallback(async () => {
    const request = ++gatewayListRequestRef.current;
    const [workspaces, settings, browserViewScope] = await queue.enqueue(() => Promise.all([
      listGatewayWorkspaces(0), getBrowserUiSettings(0), browserGatewayId(0),
    ]));
    const workspaceKey = nullableGatewayWorkspaceKey(workspaces.active_workspace);
    const workspace = workspaces.items.find(item => gatewayWorkspaceKey(item) === workspaceKey);
    // 已离线的目标仍需进入工作区镜像，欢迎页和导航才能打开连接管理。
    const sessions = workspaceKey && workspace?.status !== 'offline' ? await gateway.sessions(workspaceKey) : [];
    if (request !== gatewayListRequestRef.current) return null;
    setState(previous => {
      const next = cloneMaps(withFreshGatewayWorkspaceList(previous, workspaces.items));
      if (workspaceKey) next.sessionsByWorkspace.set(workspaceKey, sessions);
      return { ...next, activeGatewayWorkspaceId: workspaceKey, sessions,
        workspaceName: workspace?.name ?? '', browserViewScope, uiSettings: settings, uiSettingsLoaded: true, isBootstrapping: false };
    });
    return workspaceKey;
  }, [queue]);
  useEffect(() => {
    void refreshSessions().catch(cause => reportError(t('navigation.initializationError', String(cause))));
    return invalidateWorkspaceRefreshes;
  }, [refreshSessions, invalidateWorkspaceRefreshes, reportError]);
  const gatewayReady = !state.isBootstrapping;
  useEffect(() => {
    if (!gatewayReady) return;
    const subscription = new AbortController();
    let revision: number | undefined;
    let refresh: Promise<void> | undefined;
    void watchGatewayManagementTargets(0, snapshot => {
      if (revision === snapshot.revision) return;
      revision = snapshot.revision;
      if (refresh) return;
      refresh = queue.enqueue(async () => {
        let observed: number | undefined;
        do {
          if (subscription.signal.aborted) return;
          observed = revision;
          const request = gatewayListRequestRef.current;
          const registry = await listGatewayWorkspaces(0, { signal: subscription.signal });
          if (!subscription.signal.aborted && request === gatewayListRequestRef.current && observed === revision) {
            setState(previous => {
              const next = withFreshGatewayWorkspaceList(previous, registry.items);
              if (registry.items.some(item => gatewayWorkspaceKey(item) === previous.activeGatewayWorkspaceId)) return next;
              return { ...next, activeGatewayWorkspaceId: nullableGatewayWorkspaceKey(registry.active_workspace) };
            });
          }
        } while (observed !== revision);
      }).catch(cause => {
        if (!subscription.signal.aborted) reportError(String(cause));
      }).finally(() => { refresh = undefined; });
    }, subscription.signal).catch(cause => {
      if (!subscription.signal.aborted) reportError(String(cause));
    });
    return () => subscription.abort();
  }, [gatewayReady, queue, reportError]);
  const refreshGatewayWorkspaceStatuses = useCallback(async () => { await refreshSessions(); }, [refreshSessions]);
  const orchestration = useWorkspaceRefreshOrchestration({
    apiPort: 0, gatewayWorkspaces: state.gatewayWorkspaces, setState, refreshSessions,
    abortCurrentStream: invalidateWorkspaceRefreshes, selectionIntentRef,
  });
  const shared = { apiPort: 0, currentSessionId: state.currentSession?.session_id ?? null, setState,
    gatewayListRequestRef, runGatewayWorkspaceListTask: queue.enqueue, selectionIntentRef };
  const activation = useGatewayWorkspaceActivation({ ...shared, latestStateRef, invalidateWorkspaceRefreshes,
    refreshGatewayWorkspaceStatuses, ...orchestration });
  const lifecycle = useGatewayWorkspaceRuntimeLifecycle({ ...shared, finishWorkspaceRefresh: orchestration.finishWorkspaceRefresh,
    refreshGatewayState: activation.refreshGatewayState });
  const applySettings = useCallback(async (uiSettings: WebUiSettings) => {
    setState(previous => ({ ...previous, uiSettings, uiSettingsLoaded: true }));
  }, []);
  const updateUiSettings = useUiSettingsController({ apiPort: 0, setState,
    applySettings, onError: reportError });
  const mutations = useGatewayWorkspaceMutations({ ...shared, activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    abortCurrentStream: invalidateWorkspaceRefreshes, invalidateWorkspaceRefreshes, ...orchestration, updateUiSettings });
  const setWorkspaceParent = useGatewayWorkspaceHierarchy(0, setState, gatewayListRequestRef, queue.enqueue, selectionIntentRef);
  const context = { apiPort: 0, currentSession: state.currentSession, activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    currentSessionGatewayWorkspaceId: state.currentSessionWorkspaceId,
    defaultGatewayWorkspaceId: localDefaultWorkspaceKey(state.gatewayWorkspaces),
    readState, setState, abortCurrentStream: invalidateWorkspaceRefreshes, invalidateAgentState: invalidateWorkspaceRefreshes,
    sessionCatalogOutboxRuntime: catalog,
    workspaceRequestTargets: state.gatewayWorkspaces, selectionIntentRef, onSessionCreated };
  const creation = useSessionCreationActions(context);
  const sessionActions = useSessionCatalogActions(context);
  const activeSessionRequest = useRef(0);
  useEffect(() => () => { activeSessionRequest.current += 1; }, []);
  const clearActiveSession = useCallback(() => {
    activeSessionRequest.current += 1;
    setState(previous => ({ ...previous, currentSession: null, currentSessionWorkspaceId: null }));
  }, []);
  const setActiveSession = useCallback(async (workspaceKey: string, sessionId: string) => {
    const request = ++activeSessionRequest.current;
    const session = await getSession(0, sessionId, workspaceKey);
    if (request === activeSessionRequest.current) setState(previous => ({ ...previous, currentSession: session, currentSessionWorkspaceId: workspaceKey }));
    return session;
  }, []);
  const activityWorkspace = state.activeGatewayWorkspaceId
    ? requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, state.activeGatewayWorkspaceId) : null;
  useWorkspaceSessionActivity({ apiPort: 0, workspaceTarget: activityWorkspace?.status === 'ready' ? activityWorkspace : null,
    setState });
  return { state, setState, setStatus, reportError, setActiveSession, clearActiveSession, catalog, catalogSnapshot, selectionIntentRef,
    updateUiSettings, setWorkspaceParent, ...activation, ...orchestration, ...lifecycle, ...mutations, ...creation, ...sessionActions };
}
