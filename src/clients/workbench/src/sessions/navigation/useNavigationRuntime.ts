import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, localDefaultWorkspaceKey, workspaceRequestKey, workspaceOwnerFromKey } from "../../../../web/src/api/workspaceIdentity.js";
import { browserGatewayId, getBrowserUiSettings } from "../../../../web/src/hooks/settings/browserUiSettings.js";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { onGatewayTokenInvalidated } from '../../../../web/src/api/http.js';
import { getSession } from '../../../../web/src/api.js';
import { listGatewayWorkspaces, watchGatewayWorkspaceDirectory } from '../../../../web/src/gatewayApi.js';
import { INITIAL_APP_STATE } from '../../../../web/src/hooks/app/appStateSeed.js';
import { cloneMaps } from '../../../../web/src/state/appStateMaps.js';
import { olderGatewayWorkspaceDirectory, withFreshGatewayWorkspaceList } from '../../../../web/src/state/gatewayWorkspaceState.js';
import { createSessionCatalogOutboxRuntime } from '../../../../web/src/hooks/session/sessionCatalogOutboxRuntime.js';
import type { SessionCatalogSnapshot } from '../../../../web/src/api/session/sessionCatalogOperations.js';
import { useSessionCreationActions } from '../../../../web/src/hooks/session/lifecycle/useSessionCreationActions.js';
import { useSessionCatalogActions } from '../../../../web/src/hooks/session/lifecycle/useSessionCatalogActions.js';
import { useGatewayWorkspaceActivation } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceActivation.js';
import { useGatewayWorkspaceHierarchy } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceHierarchy.js';
import { useGatewayWorkspaceMutations } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceMutations.js';
import { useGatewayWorkspaceRuntimeLifecycle } from '../../../../web/src/hooks/gatewayWorkspace/useGatewayWorkspaceRuntimeLifecycle.js';
import { useWorkspaceRefreshOrchestration } from '../../../../web/src/hooks/workspace/useWorkspaceRefreshOrchestration.js';
import { useUiSettingsController } from '../../../../web/src/hooks/settings/useUiSettingsController.js';
import { useWorkspaceSessionActivity } from '../../../../web/src/hooks/workspace/useWorkspaceSessionActivity.js';
import { refreshWorkspaceSessionList } from '../../../../web/src/hooks/sessionEventStream/sessionRefresh.js';
import { activeGatewayWorkspaceFields } from '../../../../web/src/hooks/gatewayWorkspace/activeGatewayWorkspaceFields.js';
import { requireGatewayWorkspaceRequestTarget, type GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { AppState } from '../../../../web/src/types/frontend.js';
import type { GatewayWorkspaceList, Session, WebUiSettings } from '../../../../web/src/types/backend.js';
import { gateway } from '../../workspace/agentApi.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { updateBridge } from '../../host/code-oss/installedUpdateBridge.js';

const runDirectoryTask = workspaceContext.runDirectoryTask;

/** 导航持有目录镜像；聊天与流式运行状态仍由各个 Editor 的显式 owner 管理。 */
export function useNavigationRuntime(
  onSessionCreated: (session: Session, workspaceKey: string | null) => Promise<void>,
  onError: (message: string) => void,
  refreshSessionOwner: (target: GatewayWorkspaceRequestTarget, signal: AbortSignal,
    update?: NonNullable<SessionCatalogSnapshot['node_update']>) => Promise<void>,
) {
  const [state, setState] = useState<AppState>(() => ({ ...cloneMaps(INITIAL_APP_STATE), apiPort: 0 }));
  const { browserViewScope, gatewayWorkspaces, gatewayWorkspaceDirectoryCursor, activeGatewayWorkspaceId, uiSettings, uiSettingsLoaded, workspaceSwitching } = state;
  const lastNavigation = useRef({ gatewayWorkspaces, activeGatewayWorkspaceId, uiSettings });
  useLayoutEffect(() => {
    workspaceContext.setNavigationSwitching(workspaceSwitching);
  }, [workspaceSwitching]);
  useLayoutEffect(() => () => workspaceContext.setNavigationSwitching(false), []);
  useLayoutEffect(() => {
    if (!browserViewScope) return;
    const snapshot = workspaceContext.getSnapshot(), previous = lastNavigation.current;
    lastNavigation.current = { gatewayWorkspaces, activeGatewayWorkspaceId, uiSettings };
    if (snapshot.gatewayId !== browserViewScope) return;
    workspaceContext.publish({ ...snapshot,
      ...(gatewayWorkspaces !== previous.gatewayWorkspaces && gatewayWorkspaces !== snapshot.workspaces
        && !olderGatewayWorkspaceDirectory(gatewayWorkspaceDirectoryCursor, snapshot.directoryCursor)
        ? { workspaces: gatewayWorkspaces, directoryCursor: gatewayWorkspaceDirectoryCursor, error: null } : {}),
      ...(activeGatewayWorkspaceId !== previous.activeGatewayWorkspaceId ? { activeId: activeGatewayWorkspaceId } : {}),
      ...(uiSettingsLoaded && uiSettings !== previous.uiSettings ? { settings: uiSettings } : {}),
    });
  }, [browserViewScope, gatewayWorkspaces, gatewayWorkspaceDirectoryCursor, activeGatewayWorkspaceId, uiSettings, uiSettingsLoaded]);
  const latestStateRef = useRef(state); latestStateRef.current = state;
  const readState = useCallback(() => latestStateRef.current, []);
  const setStatus = useCallback((status: string) => setState(previous => ({ ...previous, status })), []);
  const reportError = useCallback((message: string) => {
    setStatus(message);
    onError(message);
  }, [onError, setStatus]);
  const selectionIntentRef = useRef(0), gatewayListRequestRef = useRef(0);
  const [catalog] = useState(() => createSessionCatalogOutboxRuntime({ apiPort: 0, onError: reportError, refreshSessionOwner }));
  useLayoutEffect(() => {
    catalog.setObservableWorkspaces(new Set(state.gatewayWorkspaces
      .filter(workspace => workspace.status === 'ready').map(gatewayWorkspaceKey)));
  }, [catalog, state.gatewayWorkspaces]);
  useEffect(() => () => catalog.dispose(), [catalog]);
  const catalogSnapshot = useSyncExternalStore(catalog.subscribe, catalog.getSnapshot, catalog.getSnapshot);
  const sessionRefreshRef = useRef<AbortController | null>(null);
  const invalidateWorkspaceRefreshes = useCallback(() => {
    gatewayListRequestRef.current += 1;
    workspaceContext.invalidateSelection();
    sessionRefreshRef.current?.abort();
  }, []);
  useLayoutEffect(() => {
    const subscription = workspaceContext.onDidApplyDirectory(({ directory, applySelection }) => {
      const current = readState();
      const selectionIntent = selectionIntentRef.current;
      const active = activeGatewayWorkspaceFields(directory);
      const nextKey = workspaceContext.getSnapshot().activeId;
      const target = directory.items.find(item => gatewayWorkspaceKey(item) === nextKey);
      const previous = current.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === nextKey);
      setState(previous => {
        if (olderGatewayWorkspaceDirectory(directory.directory_cursor, previous.gatewayWorkspaceDirectoryCursor)) return previous;
        const next = withFreshGatewayWorkspaceList(previous, directory);
        if (!applySelection || previous.isBootstrapping || previous.workspaceSwitching || selectionIntent !== selectionIntentRef.current) return next;
        return { ...next, ...active, gatewayError: null,
          sessions: active.activeGatewayWorkspaceId === previous.activeGatewayWorkspaceId ? previous.sessions
            : previous.sessionsByWorkspace.get(active.activeGatewayWorkspaceId ?? '') ?? [] };
      });
      if (!current.isBootstrapping && target?.status === 'ready' &&
          (current.activeGatewayWorkspaceId !== nextKey || previous?.status !== target.status || previous?.backend_generation !== target.backend_generation)) {
        void refreshWorkspaceSessionList(0, target, setState)
          .catch(cause => reportError(t('navigation.initializationError', String(cause))));
      }
    });
    return () => subscription.dispose();
  }, [readState, reportError]);
  const refreshSessions = useCallback(async () => {
    const request = ++gatewayListRequestRef.current;
    sessionRefreshRef.current?.abort();
    const controller = new AbortController();
    sessionRefreshRef.current = controller;
    const { signal } = controller;
    const release = onGatewayTokenInvalidated(0, () => controller.abort());
    const isCurrent = () => !signal.aborted && request === gatewayListRequestRef.current;
    try {
      const loaded = await runDirectoryTask(async () => {
        if (!isCurrent()) return null;
        let directory: GatewayWorkspaceList, browserViewScope: string;
        try {
          [directory, browserViewScope] = await Promise.all([
            listGatewayWorkspaces(0, { signal }), browserGatewayId(0),
          ]);
        } catch (cause) {
          if (!isCurrent()) return null;
          workspaceContext.reportDirectoryFailure(cause);
          throw cause;
        }
        if (!isCurrent()) return null;
        const active = activeGatewayWorkspaceFields(directory);
        const snapshot = workspaceContext.getSnapshot();
        workspaceContext.publish({ ...snapshot, gatewayId: browserViewScope, workspaces: directory.items, directoryCursor: directory.directory_cursor,
          activeId: active.activeGatewayWorkspaceId, loading: false, error: null });
        setState(previous => ({
          ...withFreshGatewayWorkspaceList(previous, directory), ...active, browserViewScope,
          sessions: previous.sessionsByWorkspace.get(active.activeGatewayWorkspaceId ?? '') ?? [],
          isBootstrapping: false, gatewayError: null,
        }));
        return { browserViewScope, workspaceKey: active.activeGatewayWorkspaceId,
          workspace: directory.items.find(item => gatewayWorkspaceKey(item) === active.activeGatewayWorkspaceId) };
      });
      if (!loaded || !isCurrent()) return null;

      // 会话分页和浏览器展示偏好不是 Gateway 目录的一部分，不阻塞管理命令。
      const { workspaceKey, workspace, browserViewScope } = loaded;
      const stillSelected = () => {
        const snapshot = workspaceContext.getSnapshot();
        return isCurrent() && snapshot.gatewayId === browserViewScope && snapshot.activeId === workspaceKey;
      };
      const [sessions] = await Promise.all([
        workspaceKey && workspace?.status !== 'offline' ? gateway.sessions(workspaceKey, signal) : Promise.resolve([]),
        getBrowserUiSettings(0).then(settings => {
          if (isCurrent() && workspaceContext.getSnapshot().gatewayId === browserViewScope) {
            setState(previous => ({ ...previous, uiSettings: settings, uiSettingsLoaded: true }));
          }
        }),
      ]);
      if (!stillSelected()) return null;
      setState(previous => {
        if (!stillSelected() || previous.activeGatewayWorkspaceId !== workspaceKey) return previous;
        const current = workspaceContext.getSnapshot().workspaces.find(item => gatewayWorkspaceKey(item) === workspaceKey);
        if (workspace?.status !== current?.status || workspace?.backend_generation !== current?.backend_generation) return previous;
        return { ...previous, sessions, sessionsByWorkspace: workspaceKey
          ? new Map(previous.sessionsByWorkspace).set(workspaceKey, sessions) : previous.sessionsByWorkspace };
      });
      return workspaceKey;
    } catch (cause) {
      if (!isCurrent()) return null;
      throw cause;
    } finally {
      release();
      if (sessionRefreshRef.current === controller) sessionRefreshRef.current = null;
    }
  }, []);
  useEffect(() => {
    const load = () => void refreshSessions().catch(cause => reportError(t('navigation.initializationError', String(cause))));
    // 冷启动失败时目录订阅还未建立。只重新读取目录，不重载窗口或重发写操作。
    const release = updateBridge()?.observe((_, recovered) => { if (recovered) load(); });
    load();
    return () => { release?.(); invalidateWorkspaceRefreshes(); };
  }, [refreshSessions, invalidateWorkspaceRefreshes, reportError]);
  const gatewayReady = !state.isBootstrapping;
  useEffect(() => {
    if (!gatewayReady) return;
    const subscription = new AbortController();
    let pending: { directory: GatewayWorkspaceList; selection: number } | undefined;
    void watchGatewayWorkspaceDirectory(0, directory => {
      const queued = pending !== undefined;
      pending = { directory, selection: workspaceContext.selectionVersion() };
      if (queued) return;
      void runDirectoryTask(async () => {
        const update = pending;
        pending = undefined;
        if (!update || subscription.signal.aborted) return;
        const current = workspaceContext.getSnapshot();
        if (update.directory.directory_cursor && update.directory.directory_cursor === current.directoryCursor && !current.error) return;
        if (olderGatewayWorkspaceDirectory(update.directory.directory_cursor, readState().gatewayWorkspaceDirectoryCursor)) return;
        const stillListed = update.directory.items.some(item => gatewayWorkspaceKey(item) === current.activeId);
        workspaceContext.applyDirectory(update.directory, stillListed ? undefined : update.selection);
      }).catch(cause => { if (!subscription.signal.aborted) reportError(String(cause)); });
    }, subscription.signal).catch(cause => {
      if (!subscription.signal.aborted) reportError(String(cause));
    });
    return () => subscription.abort();
  }, [gatewayReady, readState, reportError]);
  const refreshGatewayWorkspaceStatuses = useCallback(async () => { await refreshSessions(); }, [refreshSessions]);
  const orchestration = useWorkspaceRefreshOrchestration({
    apiPort: 0, gatewayWorkspaces: state.gatewayWorkspaces, setState, refreshSessions,
    abortCurrentStream: invalidateWorkspaceRefreshes, selectionIntentRef,
  });
  const shared = { apiPort: 0, currentSessionId: state.currentSession?.session_id ?? null, setState,
    gatewayListRequestRef, runGatewayWorkspaceListTask: runDirectoryTask, selectionIntentRef };
  const activation = useGatewayWorkspaceActivation({ ...shared, latestStateRef, invalidateWorkspaceRefreshes,
    refreshGatewayWorkspaceStatuses, ...orchestration });
  const lifecycle = useGatewayWorkspaceRuntimeLifecycle({ ...shared, finishWorkspaceRefresh: orchestration.finishWorkspaceRefresh });
  const applySettings = useCallback(async (uiSettings: WebUiSettings) => {
    setState(previous => ({ ...previous, uiSettings, uiSettingsLoaded: true }));
  }, []);
  const updateUiSettings = useUiSettingsController({ apiPort: 0, setState,
    applySettings, onError: reportError });
  const mutations = useGatewayWorkspaceMutations({ ...shared, activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    abortCurrentStream: invalidateWorkspaceRefreshes, invalidateWorkspaceRefreshes, ...orchestration, updateUiSettings });
  const setWorkspaceParent = useGatewayWorkspaceHierarchy(0, setState, gatewayListRequestRef, runDirectoryTask, selectionIntentRef);
  const context = { apiPort: 0, currentSession: state.currentSession, activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    currentSessionGatewayWorkspaceId: state.currentSessionWorkspaceId,
    defaultGatewayWorkspaceId: localDefaultWorkspaceKey(state.gatewayWorkspaces),
    readState, setState, abortCurrentStream: invalidateWorkspaceRefreshes, invalidateAgentState: invalidateWorkspaceRefreshes,
    sessionCatalogOutboxRuntime: catalog,
    workspaceRequestTargets: state.gatewayWorkspaces, selectionIntentRef, onSessionCreated };
  const creation = useSessionCreationActions(context);
  const sessionActions = useSessionCatalogActions(context);
  const activeSessionRequest = useRef(0);
  const [sessionRoute, setSessionRoute] = useState<{ workspaceKey: string; sessionId: string; connectionId: string }>();
  const currentSessionConnectionId = sessionRoute?.sessionId === state.currentSession?.session_id
    && sessionRoute?.workspaceKey === state.currentSessionWorkspaceId ? sessionRoute?.connectionId : undefined;
  useEffect(() => () => { activeSessionRequest.current += 1; }, []);
  const clearActiveSession = useCallback(() => {
    activeSessionRequest.current += 1;
    setSessionRoute(undefined);
    setState(previous => ({ ...previous, currentSession: null, currentSessionWorkspaceId: null }));
  }, []);
  const setActiveSession = useCallback(async (workspaceKey: string, sessionId: string, gatewayConnectionId?: string) => {
    const request = ++activeSessionRequest.current;
    const target = gatewayConnectionId
      ? workspaceRequestKey({ ...workspaceOwnerFromKey(workspaceKey), gatewayConnectionId }) : workspaceKey;
    const session = await getSession(0, sessionId, target);
    if (request === activeSessionRequest.current) {
      setSessionRoute(gatewayConnectionId ? { workspaceKey, sessionId, connectionId: gatewayConnectionId } : undefined);
      setState(previous => ({ ...previous, currentSession: session, currentSessionWorkspaceId: workspaceKey }));
    }
    return session;
  }, []);
  const activityWorkspace = state.activeGatewayWorkspaceId
    ? requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, state.activeGatewayWorkspaceId) : null;
  useWorkspaceSessionActivity({ apiPort: 0, workspaceTarget: activityWorkspace?.status === 'ready' ? activityWorkspace : null,
    setState });
  return { state, setState, setStatus, reportError, setActiveSession, clearActiveSession, currentSessionConnectionId, catalog, catalogSnapshot, selectionIntentRef,
    updateUiSettings, setWorkspaceParent, ...activation, ...orchestration, ...lifecycle, ...mutations, ...creation, ...sessionActions };
}
