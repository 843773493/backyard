import { workspaceRequestKey } from "../../api/workspaceIdentity";
import { setThreadArchived } from "../../api/session/sessions";
import { HttpRequestError } from "../../api/http";
import type { ThreadArchiveRequest } from "@backyard/protocol/json/workspace/v2/public";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { threadHistoryCache } from "../../state/threadHistoryCache";
import { writeTurnTimelineCache, type SessionTurnTimeline } from "../../state/session/turnTimeline";
import { measureProcessBodies, releaseProcessBodies, type ProcessEviction } from "../../state/session/turnBodyRetention";
import type { GatewayWorkspace, Session, WebUiSettings } from "../../types/backend";
import { showsConversation } from "../../state/contentViews";
import { AgentDirectory } from "../../api/workspaceDirectories";
import { INITIAL_APP_STATE } from "../app/appStateSeed";
import { cloneMaps } from "../../state/appStateMaps";
import { getConversationsForSession } from "../../state/conversations";
import { useSessionTurnHistory } from "../sessionTurnHistory/useSessionTurnHistory";
import type { InitialHistoryAnchor } from "../sessionTurnHistory/page";
import { useSessionEventStream } from "../sessionEventStream/useSessionEventStream";
import { useSessionMessageStream } from "./useSessionMessageStream";
import { useSessionJobTurnLoader, useSessionTurnTimeline } from "./useSessionTurnTimeline";
import { useThreadActionAvailability } from "./useThreadActionAvailability";
import { useSessionRunActions } from "./useSessionRunActions";
import { useSessionLifecycleActions } from "./useSessionLifecycleActions";
import { useSessionExecutionSnapshot } from "./useSessionExecutionSnapshot";
import { useSessionGoalController } from "./useSessionGoalController";
import { useContentViewLoader } from "../content/useContentViewLoader";
import { useContentViewEffects } from "../content/useContentViewEffects";
import { useSessionTraceHistory } from "../sessionTraceHistory/useSessionTraceHistory";
import { createSessionCatalogOutboxRuntime } from "./sessionCatalogOutboxRuntime";
import { useComposerStateProjection } from "../composer/useComposerStateProjection";
import { useUiSettingsController } from "../settings/useUiSettingsController";
import type { AppState, ConversationContentView } from "../../types/frontend";
import { mergeThreadSelection, replaceSessionMetadata } from "../../state/session/sessions";

export interface ThreadSessionOwner {
  gatewayId: string;
  workspaceKey: string;
  gatewayConnectionId?: string;
  workspaceId: string;
  sessionId: string;
  threadId: string;
}
export interface ThreadSessionSeed {
  history?: SessionTurnTimeline | null;
  browserViewScope: string;
  session: Session;
  workspaces: GatewayWorkspace[];
  settings: WebUiSettings;
}

/** 一个固定 owner 的会话实例；所有写入、历史与订阅均复用原 Web 链路。 */
export function useThreadSessionRuntime({ owner, seed, active, editorVisible = active, viewOverride, conversationCovered, readInitialAnchor, onSessionCreated, onError }: {
  owner: ThreadSessionOwner;
  seed: ThreadSessionSeed;
  active: boolean;
  editorVisible?: boolean;
  viewOverride?: ConversationContentView;
  conversationCovered: boolean;
  readInitialAnchor?: () => InitialHistoryAnchor | undefined;
  onSessionCreated: (session: Session, workspaceId: string | null) => Promise<void>;
  onError: (error: unknown) => void;
}) {
  const requestKey = workspaceRequestKey(owner);
  const scopeKey = JSON.stringify([owner.workspaceKey, owner.sessionId, owner.threadId]);
  const [state, setRuntimeState] = useState<AppState>(() => ({
    ...cloneMaps(INITIAL_APP_STATE), apiPort: 0, isBootstrapping: false,
    currentSession: seed.session, currentSessionWorkspaceId: requestKey,
    activeGatewayWorkspaceId: requestKey,
    browserViewScope: seed.browserViewScope, gatewayWorkspaces: seed.workspaces,
    uiSettings: seed.settings, uiSettingsLoaded: true,
    turnTimelinesByThreadScope: new Map(seed.history ? [[scopeKey, seed.history]] : []),
  }));
  const latestStateRef = useRef(state);
  const agentDirectory = useMemo(() => AgentDirectory.forWorkspace(0, requestKey), [requestKey]);
  const agentSnapshot = useSyncExternalStore(agentDirectory.subscribe, agentDirectory.getSnapshot);
  useEffect(() => {
    const agents = agentSnapshot.value ?? INITIAL_APP_STATE.agents;
    setRuntimeState(previous => previous.agents === agents ? previous : { ...previous, agents });
    if (agentSnapshot.error) onError(agentSnapshot.error);
  }, [agentSnapshot, onError]);
  const acceptSession = useCallback((session: Session) => {
    setRuntimeState(previous => replaceSessionMetadata(previous, session, requestKey));
  }, [requestKey]);
  latestStateRef.current = state;
  const readState = useCallback(() => latestStateRef.current, []);
  const setStatus = useCallback((status: string) => setRuntimeState(previous => ({ ...previous, status })), []);
  const applySelection = useCallback((selection: NonNullable<AppState["threadSelection"]>) => {
    setRuntimeState(previous => {
      const threadSelection = mergeThreadSelection(previous.threadSelection, selection);
      return threadSelection === previous.threadSelection ? previous : { ...previous, threadSelection };
    });
  }, []);
  const { currentTurnTimeline: timeline, getCurrentTurnTimeline } = useSessionTurnTimeline(state, latestStateRef, scopeKey);
  const availability = useThreadActionAvailability({ workspaceKey: requestKey, sessionId: owner.sessionId, threadId: owner.threadId, active,
    selection: state.threadSelection, cachedHistory: Boolean(timeline?.restoredFromCache), applySelection, onError });
  const readDenied = availability.accessDenied;
  const reading = useMemo(() => ({ valid: !readDenied }), [requestKey, scopeKey, readDenied]);
  useLayoutEffect(() => {
    reading.valid = !readDenied;
    return () => { reading.valid = false; };
  }, [reading, readDenied]);
  const setState = useCallback<React.Dispatch<React.SetStateAction<AppState>>>(update => {
    setRuntimeState(previous => reading.valid
      ? typeof update === "function" ? update(previous) : update
      : previous);
  }, [reading]);
  const archiveRequests = useRef(new Map<string, ThreadArchiveRequest>());
  const setArchived = async (threadId: string, archived: boolean) => {
    const selected = availability.requireAction("childArchive");
    const pending = archiveRequests.current.get(threadId);
    const request = pending?.archived === archived ? pending : {
      operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`,
      archived, expected_session_node_revision: selected.session_node_revision,
      expected_thread_catalog_revision: selected.thread_catalog_revision,
    };
    archiveRequests.current.set(threadId, request);
    const clearRequest = () => {
      if (archiveRequests.current.get(threadId) === request) archiveRequests.current.delete(threadId);
    };
    try {
      const result = await setThreadArchived(0, requestKey, owner.sessionId, threadId, request);
      clearRequest();
      if (threadId === owner.threadId) applySelection(result.selection);
      if (result.operation.state === "rejected") throw new Error(result.operation.error_detail ?? "Thread 归档失败");
    } catch (error) {
      if (error instanceof HttpRequestError && error.status >= 400 && error.status < 500) {
        clearRequest();
      }
      throw error;
    }
  };
  const selectionIntentRef = useRef(0);
  const [catalogRuntime] = useState(() => createSessionCatalogOutboxRuntime({ apiPort: 0, onError }));
  useEffect(() => {
    return () => catalogRuntime.dispose();
  }, [catalogRuntime]);
  const cacheOwner = useMemo(() => ({ gatewayId: owner.gatewayId, workspaceId: owner.workspaceId,
    sessionId: owner.sessionId, threadId: owner.threadId }), [owner.gatewayId, owner.workspaceId, owner.sessionId, owner.threadId]);
  useLayoutEffect(() => {
    if (!readDenied && timeline) threadHistoryCache.remember(cacheOwner, timeline, error => onError(`保存历史缓存失败：${String(error)}`));
  }, [cacheOwner, timeline, readDenied, onError]);
  useLayoutEffect(() => {
    if (!readDenied) return;
    void threadHistoryCache.remove(cacheOwner).catch(error => onError(`清除历史缓存失败：${String(error)}`));
    setRuntimeState(previous => ({
      ...cloneMaps(INITIAL_APP_STATE), apiPort: previous.apiPort, isBootstrapping: false,
      currentSession: previous.currentSession, threadSelection: previous.threadSelection,
      currentSessionWorkspaceId: requestKey, activeGatewayWorkspaceId: requestKey,
      browserViewScope: previous.browserViewScope, gatewayWorkspaces: previous.gatewayWorkspaces,
      uiSettings: previous.uiSettings, uiSettingsLoaded: previous.uiSettingsLoaded,
      agents: previous.agents,
    }));
  }, [cacheOwner, onError, readDenied, requestKey]);
  useEffect(() => {
    const flush = () => { void threadHistoryCache.flush(cacheOwner); };
    window.addEventListener("pagehide", flush);
    return () => { window.removeEventListener("pagehide", flush); flush(); };
  }, [cacheOwner]);
  const threadExists = !availability.deletion && !readDenied;
  const retainsTranscript = editorVisible && threadExists && !conversationCovered
    && showsConversation(viewOverride ?? state.contentView);
  const transcriptVisible = active && retainsTranscript;
  const bodyScope = JSON.stringify([requestKey, owner.sessionId, owner.threadId]);
  const retainProcess = useCallback((key: string, open: boolean, reading?: () => ReadonlySet<string>) => ({
    dispose: threadHistoryCache.watchProcess(bodyScope, key, open, reading),
    readingChanged: () => threadHistoryCache.readingChanged(bodyScope),
  }), [bodyScope]);
  const releaseProcesses = useCallback((keys?: ReadonlySet<string>, items?: ProcessEviction) => {
    setRuntimeState(previous => {
      const current = previous.turnTimelinesByThreadScope.get(scopeKey);
      if (!current) return previous;
      const next = releaseProcessBodies(current, keys, items);
      return next === current ? previous : { ...previous, turnTimelinesByThreadScope:
        writeTurnTimelineCache(previous.turnTimelinesByThreadScope, scopeKey, next) };
    });
  }, [scopeKey]);
  useLayoutEffect(() => {
    if (retainsTranscript) return threadHistoryCache.observeProcesses(bodyScope, releaseProcesses);
    releaseProcesses();
  }, [bodyScope, releaseProcesses, retainsTranscript]);
  useEffect(() => {
    if (!retainsTranscript || !timeline) return;
    const turns = new Set([...Object.values(timeline.turnsById), ...Object.values(timeline.summaryTurnsById), timeline.latestTurn]);
    threadHistoryCache.measureProcesses(bodyScope, releaseProcesses, measureProcessBodies(turns, timeline.internalExecutions));
  }, [bodyScope, releaseProcesses, timeline, retainsTranscript]);
  const history = useSessionTurnHistory({
    resumeLoadedWindow: true,
    retainsReadingWindow: retainsTranscript,
    readInitialAnchor,
    apiPort: transcriptVisible ? 0 : null, sessionId: owner.sessionId, threadId: owner.threadId,
    workspaceId: requestKey, sessionCacheKey: scopeKey, getCurrentTimeline: getCurrentTurnTimeline,
    reloadNonce: state.sessionHistoryReloadNonce,
    reconcileOnReload: state.sessionHistoryReconcileNonce === state.sessionHistoryReloadNonce, setState,
  });
  const [streamReloadNonce, setStreamReloadNonce] = useState(0);
  const loadTerminalJobTurn = useSessionJobTurnLoader({
    state, loadTurnDetails: history.loadTurnDetails, latestStateRef,
    sessionCacheKey: scopeKey, setState,
  });
  const goal = useSessionGoalController({
    active: active && threadExists,
    apiPort: 0, currentSessionId: owner.sessionId, currentMainThreadId: state.currentSession?.thread_id ?? null,
    currentWorkspaceId: requestKey, setState,
  });
  const refreshTurnInputs = useCallback((turnId: string) =>
    history.loadTurnDetails([turnId], null, true, ["user", "metadata"]), [history.loadTurnDetails]);
  const execution = useSessionExecutionSnapshot({ active: active && threadExists, apiPort: 0, currentSessionId: owner.sessionId,
    currentThreadId: owner.threadId, currentThreadScopeKey: scopeKey, currentWorkspaceId: requestKey, setState, readState, refreshTurnInputs });
  const refreshStatus = useCallback(() => {
    history.refreshTurnHistory();
    void execution.confirmExecutionSnapshot();
    setStreamReloadNonce(value => value + 1);
  }, [history.refreshTurnHistory, execution.confirmExecutionSnapshot]);
  const { abortCurrentStream } = useSessionEventStream({
    apiPort: transcriptVisible ? 0 : null, sessionId: owner.sessionId, threadId: owner.threadId,
    workspaceId: requestKey, observationWorkspaceId: owner.workspaceKey, workspaceRequestTarget: null, sessionCacheKey: scopeKey,
    timelineReady: history.windowReady && timeline?.phase === "ready" && timeline.projectionState === "ready",
    initialEventCursor: timeline?.eventCursor ?? null, refreshTurnHistory: history.refreshTurnHistory,
    loadTerminalJobTurn, setState,
  });
  const composerPredictionEvent = useSessionMessageStream({
    reloadNonce: streamReloadNonce,
    apiPort: transcriptVisible ? 0 : null, sessionId: owner.sessionId, threadId: owner.threadId,
    reconcileHistory: history.reconcileTranscriptHistory,
    historyReady: history.windowReady,
    historyTimeline: timeline,
    streams: state.messageStreamsByTurnStream,
    workspaceId: requestKey, observationWorkspaceId: owner.workspaceKey, sessionCacheKey: scopeKey, setState,
  });
  useLayoutEffect(() => {
    // 窗口后台时只暂停订阅，保留当前阅读中的活动正文和审批等待。
    if (retainsTranscript) return;
    setRuntimeState(previous => {
      if (!previous.messageStreamsByTurnStream?.size) return previous;
      return { ...previous, messageStreamsByTurnStream: new Map() };
    });
  }, [retainsTranscript]);
  const content = useContentViewLoader({ apiPort: 0, currentSession: threadExists ? state.currentSession : null,
    currentSessionGatewayWorkspaceId: requestKey, setState });
  useContentViewEffects({ contentView: threadExists ? state.contentView : "default", sessionId: owner.sessionId,
    refreshLLMRequestLogs: content.refreshLLMRequestLogs });
  const traceHistory = state.sessionTraceHistoryByThreadScope.get(scopeKey) ?? null;
  const traces = useSessionTraceHistory({ apiPort: 0, currentSession: state.currentSession,
    workspaceId: requestKey, threadId: owner.threadId, scopeKey,
    active: active && threadExists && state.contentView === "events", history: traceHistory, setState });
  const receivedEvents = useMemo(() => [
    ...(traceHistory?.items ?? []).map(event => ({ id: `initial_load:${event.event_id}`, kind: "trace" as const,
      sessionId: owner.sessionId, receivedAt: event.timestamp, source: "initial_load" as const, event })),
    ...(state.eventQueuesByThreadScope.get(scopeKey) ?? []),
  ], [traceHistory?.items, state.eventQueuesByThreadScope, scopeKey, owner.sessionId]);
  const lifecycle = useSessionLifecycleActions({
    apiPort: 0, currentSession: state.currentSession, threadSelection: state.threadSelection,
    activeGatewayWorkspaceId: requestKey, currentSessionGatewayWorkspaceId: requestKey,
    defaultGatewayWorkspaceId: requestKey, readState, setState, abortCurrentStream,
    invalidateAgentState: content.invalidateAgentState, sessionCatalogOutboxRuntime: catalogRuntime, workspaceRequestTargets: seed.workspaces,
    selectionIntentRef, onSessionCreated, requireThreadAction: availability.requireAction,
  });
  const actions = useSessionRunActions({
    active: active && threadExists,
    apiPort: 0, currentSession: state.currentSession, currentThreadId: owner.threadId, threadSelection: state.threadSelection,
    activeGatewayWorkspaceId: requestKey, currentSessionGatewayWorkspaceId: requestKey,
    currentThreadScopeKey: scopeKey, defaultGatewayWorkspaceId: requestKey,
    contentView: state.contentView, setState, refreshAgentStateSnapshot: content.refreshAgentStateSnapshot,
    createSession: lifecycle.createSession, requireThreadAction: availability.requireAction,
  });
  const applySettings = useCallback(async (uiSettings: WebUiSettings) => {
    setState(previous => ({ ...previous, uiSettings, uiSettingsLoaded: true }));
  }, []);
  const updateUiSettings = useUiSettingsController({
    apiPort: 0, setState, applySettings, onError,
  });
  const { composerValue } = useComposerStateProjection({
    state, currentThreadScopeKey: scopeKey, latestStateRef, setStatus,
    refreshTurnHistory: history.refreshTurnHistory,
    ...actions, ...goal, switchAgent: lifecycle.switchAgent, switchModelPlan: lifecycle.switchModelPlan,
    restoreAgentIdleTiming: lifecycle.restoreAgentIdleTiming,
    switchContentView: content.switchContentView, createSession: lifecycle.createSession, renameSession: lifecycle.renameSession, updateUiSettings,
  });
  const requireWrite = useCallback(() => { availability.requireAction("write"); }, [availability.requireAction]);
  const requireSubmit = useCallback(() => { availability.requireAction("submit"); }, [availability.requireAction]);
  const conversations = useMemo(() => getConversationsForSession(owner.sessionId, state, scopeKey), [owner.sessionId, state, scopeKey]);
  return { state, availability, setArchived, acceptSession, setStatus, timeline, conversations, transcriptVisible, retainsTranscript, retainProcess: retainsTranscript ? retainProcess : null, composerPredictionEvent,
    composerValue: { ...composerValue, threadWrite: { reason: availability.write, require: requireWrite, submitReason: availability.submit, requireSubmit } },
    history, actions, lifecycle, selectionIntentRef, content, traces, traceHistory, receivedEvents, scopeKey, refreshStatus,
    persistentTasks: goal.persistentTasks };
}
