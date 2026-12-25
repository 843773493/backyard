import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, localDefaultWorkspaceKey, workspaceRequestKey, workspaceOwnerFromKey } from "../../../../web/src/api/workspaceIdentity.js";
import { getBrowserUiSettings } from "../../../../web/src/hooks/settings/browserUiSettings.js";
import type { FinishWorkspaceRefresh } from '../../../../web/src/hooks/contentViewLoaderTypes.js';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { onGatewayTokenInvalidated } from '../../../../web/src/api/http.js';
import { getSession } from '../../../../web/src/api.js';
import { awaitWithAbort } from '../../../../web/src/utils/abortable.js';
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
import type { Session, WebUiSettings } from '../../../../web/src/types/backend.js';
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
      if (!current.isBootstrapping && !current.workspaceSwitching && target?.status === 'ready' &&
          (current.activeGatewayWorkspaceId !== nextKey || previous?.status !== target.status || previous?.backend_generation !== target.backend_generation)) {
        void refreshWorkspaceSessionList(0, target, setState)
          .catch(cause => reportError(t('navigation.initializationError', String(cause))));
      }
    });
    return () => subscription.dispose();
  }, [readState, reportError]);
  const reloadSessions = useCallback(async (refreshDirectory: boolean, selectionIntent?: number) => {
    const request = ++gatewayListRequestRef.current;
    sessionRefreshRef.current?.abort();
    const controller = new AbortController();
    sessionRefreshRef.current = controller;
    const { signal } = controller;
    const release = onGatewayTokenInvalidated(0, () => controller.abort());
    const isCurrent = () => !signal.aborted && request === gatewayListRequestRef.current
      && (selectionIntent === undefined || selectionIntent === selectionIntentRef.current);
    try {
      if (refreshDirectory) {
        await awaitWithAbort(workspaceContext.refreshDirectory(selectionIntent === undefined ? undefined : isCurrent), signal);
      }
      const directory = await workspaceContext.readDirectory(signal);
      const browserViewScope = workspaceContext.getSnapshot().gatewayId;
      if (!isCurrent() || !browserViewScope) return null;
      const selection = activeGatewayWorkspaceFields(directory);
      const workspaceKey = selection.activeGatewayWorkspaceId;
      const workspace = directory.items.find(item => gatewayWorkspaceKey(item) === workspaceKey);
      setState(previous => ({
        ...withFreshGatewayWorkspaceList(previous, directory), ...selection, browserViewScope,
        sessions: previous.sessionsByWorkspace.get(workspaceKey ?? '') ?? [],
        isBootstrapping: false, gatewayError: null,
      }));

      const stillSelected = () => {
        const snapshot = workspaceContext.getSnapshot();
        return isCurrent() && snapshot.gatewayId === browserViewScope && snapshot.activeId === workspaceKey;
      };
      const [sessions] = await Promise.all([
        workspaceKey && workspace?.status === 'ready' ? gateway.sessions(workspaceKey, signal) : Promise.resolve([]),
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
  const refreshSessions = useCallback<FinishWorkspaceRefresh>(
    (_preferredSessionId, options) => reloadSessions(true, options?.selectionIntent), [reloadSessions],
  );
  useEffect(() => {
    const load = (force: boolean) => void reloadSessions(force).catch(cause => reportError(t('navigation.initializationError', String(cause))));
    // 冷启动失败时目录订阅还未建立。只重新读取目录，不重载窗口或重发写操作。
    const release = updateBridge()?.observe((_, recovered) => { if (recovered) load(true); });
    load(false);
    return () => { release?.(); invalidateWorkspaceRefreshes(); };
  }, [reloadSessions, invalidateWorkspaceRefreshes, reportError]);
  const refreshGatewayWorkspaceStatuses = useCallback(async () => { await reloadSessions(true); }, [reloadSessions]);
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
