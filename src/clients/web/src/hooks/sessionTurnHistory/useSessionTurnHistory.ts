import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { SetAppState } from "../contentViewLoaderTypes";
import { retryThreadRecovery, loadSessionHistory, type LoadTurnDetails } from "../../api/session/sessionTurnHistory";
import type { SessionTurnBootstrap } from "../../types/backend";
import type { TranscriptHistoryVersion } from "../../api/stream/sessionMessageStream";
import {
  dropTurn,
  applyTurnHistoryPage,
  decideTurnProjectionEpoch,
  writeTurnTimelineCache,
  type SessionTurnTimeline,
} from "../../state/session/turnTimeline";
import type { ExecutionItemReference } from "../../state/session/internalExecutionHistory";
import { t } from "../../../../shared/core/i18n/index.js";
import { errorMessage } from "../../utils/errorMessage";
import { useTurnBootstrap } from "./bootstrap";
import { restoreExecutionItemBodies, useTurnDetailLoader } from "./details";
import { useContextNoticeLoader } from "./contextNotices";
import { writeTurnLoadFailure } from "./turnLoadSupport";
import {
  useAroundTurnLoader,
  useInitialTurnLoader,
  useNewerTurnLoader,
  useOlderTurnLoader,
  type InitialHistoryAnchor,
} from "./page";

export function useSessionTurnHistory({
  initialBootstrap,
  resumeLoadedWindow,
  retainsReadingWindow,
  readInitialAnchor,
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  sessionCacheKey,
  getCurrentTimeline,
  reloadNonce,
  reconcileOnReload,
  onAccessDenied,
  setState,
}: {
  initialBootstrap?: Promise<SessionTurnBootstrap>;
  resumeLoadedWindow?: boolean;
  retainsReadingWindow?: boolean;
  readInitialAnchor?: () => InitialHistoryAnchor | undefined;
  apiPort: number | null;
  sessionId: string | null;
  threadId?: string;
  workspaceId: string | null;
  sessionCacheKey: string | null;
  getCurrentTimeline: () => SessionTurnTimeline | null;
  reloadNonce: number;
  reconcileOnReload?: boolean;
  onAccessDenied?: (error: Error) => void;
  setState: SetAppState;
}) {
  const generationRef = useRef(0);
  const recoveryAttempt = useRef<number>();
  const invalidatedTurnIdsRef = useRef(new Set<string>());
  const [manualReloadNonce, setManualReloadNonce] = useState(0);
  const refreshTurnHistory = useCallback((missingTurnIds: string[] = []) => {
    if (missingTurnIds.length > 0 && sessionCacheKey) {
      for (const turnId of missingTurnIds) {
        invalidatedTurnIdsRef.current.add(turnId);
      }
      setState((previous) => {
        const current = previous.turnTimelinesByThreadScope.get(sessionCacheKey);
        if (!current) return previous;
        let next = current;
        for (const turnId of missingTurnIds) {
          next = dropTurn(next, turnId);
        }
        return {
          ...previous,
          turnTimelinesByThreadScope: writeTurnTimelineCache(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
            next,
          ),
          status: "历史已更新，已移除不属于当前上下文的旧 Turn",
        };
      });
    }
    setManualReloadNonce((nonce) => nonce + 1);
  }, [sessionCacheKey, setState]);
  const requestScopeController = useMemo(
    () => new AbortController(),
    [
      apiPort,
      manualReloadNonce,
      reloadNonce,
      sessionCacheKey,
      sessionId,
      threadId,
      workspaceId,
    ],
  );
  useEffect(
    () => () => requestScopeController.abort(),
    [requestScopeController],
  );
  const [confirmedWindow, confirmWindow] = useState<AbortSignal>();
  const windowReady = apiPort !== null && confirmedWindow === requestScopeController.signal;
  // 写入资格仅由本轮 bootstrap 的明确阻断给出。任何写后结果都只能触发一次只读核对。
  const retryRecovery = useCallback(async (generation: number, requireWrite: () => void) => {
    const current = getCurrentTimeline();
    if (apiPort === null || !sessionId || !threadId || !workspaceId || requestScopeController.signal.aborted
      || !current?.recoveryError || current.generation !== generation || generationRef.current !== generation) return;
    requireWrite();
    if (recoveryAttempt.current === generation) return;
    recoveryAttempt.current = generation;
    try {
      return await retryThreadRecovery(apiPort, sessionId, threadId, workspaceId);
    } catch (error) {
      throw new Error(t("thread.sync.recoveryUnknown", errorMessage(error)), { cause: error });
    } finally {
      if (!requestScopeController.signal.aborted && generationRef.current === generation) refreshTurnHistory();
    }
  }, [apiPort, sessionId, threadId, workspaceId, getCurrentTimeline, requestScopeController, refreshTurnHistory]);
  const refreshExecution = useCallback(async (executionId: string) => {
    if (apiPort === null || !sessionId || !sessionCacheKey || requestScopeController.signal.aborted) return;
    const generation = generationRef.current;
    const page = await loadSessionHistory(apiPort, sessionId, {
      execution_id: executionId,
      include: ["internal", "reasoning_summary", "tool_summary", "final_response"],
    }, workspaceId, requestScopeController.signal, threadId);
    setState(previous => {
      const current = previous.turnTimelinesByThreadScope.get(sessionCacheKey);
      if (requestScopeController.signal.aborted || !current || current.generation !== generation) return previous;
      const epoch = decideTurnProjectionEpoch(current.projectionEpoch, page.projection_epoch);
      if (epoch === "refresh_bootstrap") {
        return {...previous, sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1};
      }
      if (epoch === "discard_older" || !page.internal_executions?.length
        || (page.source_view_revision ?? -1) < (current.historyViewRevision ?? 0)) return previous;
      return {...previous, turnTimelinesByThreadScope: writeTurnTimelineCache(previous.turnTimelinesByThreadScope,
        sessionCacheKey, applyTurnHistoryPage(current, page, "details"))};
    });
  }, [apiPort, sessionId, sessionCacheKey, requestScopeController, workspaceId, threadId, setState]);
  const reconcileTranscriptHistory = useCallback(async (position: TranscriptHistoryVersion, initial: boolean) => {
    const timeline = getCurrentTimeline();
    if (apiPort === null || !sessionId || !sessionCacheKey || !timeline || requestScopeController.signal.aborted) return;
    const epoch = decideTurnProjectionEpoch(timeline.projectionEpoch, position.projection_epoch);
    if (epoch === "discard_older") return;
    if (epoch === "refresh_bootstrap") {
      refreshTurnHistory();
      return;
    }
    if (position.history_view_revision <= (timeline.historyViewRevision ?? 0)) return;

    if (position.internal_execution_id) {
      await refreshExecution(position.internal_execution_id);
      return;
    }
    // 活动帧交付已提交 Item 的精确身份，普通 revision 推进不触发整页读取。
    if (position.active_turn_stream_id && !initial) return;

    const anchorTurnId = timeline.hasAfter
      ? timeline.bodyWindowTurnIds?.at(-1) ?? timeline.orderedTurnIds.at(-1)
      : timeline.orderedTurnIds.at(-1);
    const page = await loadSessionHistory(apiPort, sessionId, anchorTurnId
      ? { direction: "around", anchor_turn_id: anchorTurnId, before_turns: 0, after_turns: timeline.hasAfter ? 0 : 5 }
      : { direction: "tail", turns: 5 },
    workspaceId, requestScopeController.signal, threadId);
    if (requestScopeController.signal.aborted) return;
    const latest = getCurrentTimeline();
    if (!latest || latest.generation !== timeline.generation) return;
    if (page.projection_epoch === position.projection_epoch && (page.source_view_revision ?? 0) < position.history_view_revision
      && (latest.historyViewRevision ?? 0) < position.history_view_revision) {
      throw new Error("历史读取尚未覆盖已确认的正文，请重新同步");
    }
    setState(previous => {
      const current = previous.turnTimelinesByThreadScope.get(sessionCacheKey);
      if (!current || current.generation !== timeline.generation || requestScopeController.signal.aborted) return previous;
      const pageEpoch = decideTurnProjectionEpoch(current.projectionEpoch, page.projection_epoch);
      if (pageEpoch === "refresh_bootstrap") {
        return { ...previous, sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1 };
      }
      if (pageEpoch === "discard_older" || (page.source_view_revision ?? 0) < position.history_view_revision) return previous;
      return { ...previous, turnTimelinesByThreadScope: writeTurnTimelineCache(previous.turnTimelinesByThreadScope, sessionCacheKey,
        applyTurnHistoryPage(current, page, current.hasAfter ? "details" : anchorTurnId ? "after" : "around")) };
    });
  }, [apiPort, getCurrentTimeline, refreshExecution, refreshTurnHistory, requestScopeController.signal, sessionCacheKey, sessionId,
    setState, threadId, workspaceId]);
  const loadTurnDetailsRaw = useTurnDetailLoader({
    apiPort,
    sessionId,
    threadId,
    workspaceId,
    sessionCacheKey,
    generationRef,
    requestSignal: requestScopeController.signal,
    setState,
    onMissingTurn: refreshTurnHistory,
    onAccessDenied,
  });
  const loadTurnDetails = useCallback<LoadTurnDetails>(async (
    turnIds, requestIdentity, refreshAfterInFlight, include, toolCallIds, selection, beforeApply,
  ) => {
    const loadableTurnIds = turnIds.filter(
      (turnId) => !invalidatedTurnIdsRef.current.has(turnId),
    );
    if (loadableTurnIds.length === 0 && !selection?.executionId) return;
    await loadTurnDetailsRaw(
      loadableTurnIds,
      requestIdentity,
      refreshAfterInFlight,
      include,
      toolCallIds,
      selection,
      beforeApply,
    );
  }, [loadTurnDetailsRaw]);
  const bodyWindow = useRef<readonly string[]>([]);
  const retainTurnBodies = useCallback(async (turnIds: string[], executionItems: ExecutionItemReference[] = []) => {
    if (!sessionCacheKey) return;
    const timeline = getCurrentTimeline();
    const missing = turnIds.filter(id => timeline?.turnsById[id]?.bodyEvicted);
    const itemIds = executionItems.map(item => item.itemId);
    bodyWindow.current = itemIds;
    setState(previous => {
      const current = previous.turnTimelinesByThreadScope.get(sessionCacheKey);
      if (!current) return previous;
      const retained = current.bodyWindowTurnIds;
      const retainedItems = current.bodyWindowExecutionItemIds;
      if (retained?.length === turnIds.length && retained.every((id, index) => id === turnIds[index])
        && retainedItems?.length === itemIds.length && retainedItems.every((id, index) => id === itemIds[index])) return previous;
      return { ...previous, turnTimelinesByThreadScope: writeTurnTimelineCache(previous.turnTimelinesByThreadScope,
        sessionCacheKey, { ...current, bodyWindowTurnIds: turnIds, bodyWindowExecutionItemIds: itemIds }) };
    });
    const generation = generationRef.current;
    const currentWindow = () => !requestScopeController.signal.aborted && bodyWindow.current === itemIds
      && generationRef.current === generation;
    try {
      // 快速滚动会改变驻留窗口。旧窗口不再发下一批，新窗口沿用已在途的详情读取。
      for (let index = 0; index < missing.length; index += 4) {
        if (!currentWindow()) return;
        const latest = getCurrentTimeline();
        const batch = missing.slice(index, index + 4).filter(id => latest?.turnsById[id]?.bodyEvicted);
        if (batch.length) await loadTurnDetails(batch);
      }
      await restoreExecutionItemBodies(timeline?.internalExecutions ?? [], executionItems,
        () => currentWindow() ? itemIds : [], requestScopeController.signal, loadTurnDetails);
    } catch (error) {
      if (currentWindow()) {
        writeTurnLoadFailure(setState, sessionCacheKey, generation, errorMessage(error));
      }
    }
  }, [getCurrentTimeline, loadTurnDetails, requestScopeController, sessionCacheKey, setState]);
  const loadInitialTurns = useInitialTurnLoader({
    apiPort,
    sessionId,
    threadId,
    workspaceId,
    sessionCacheKey,
    generationRef,
    requestSignal: requestScopeController.signal,
    setState,
  });
  useTurnBootstrap({
    initialBootstrap,
    resumeLoadedWindow,
    retainsReadingWindow,
    readInitialAnchor,
    requestSignal: requestScopeController.signal,
    confirmWindow,
    apiPort,
    sessionId,
    threadId,
    workspaceId,
    sessionCacheKey,
    reloadNonce,
    reconcileOnReload,
    manualReloadNonce,
    getCurrentTimeline,
    generationRef,
    invalidatedTurnIdsRef,
    setState,
    loadInitialTurns,
  });
  const loadOlderTurns = useOlderTurnLoader({
    apiPort,
    sessionId,
    threadId,
    workspaceId,
    sessionCacheKey,
    getCurrentTimeline,
    generationRef,
    requestSignal: requestScopeController.signal,
    setState,
  });
  const loadNewerTurns = useNewerTurnLoader({
    apiPort,
    sessionId,
    threadId,
    workspaceId,
    sessionCacheKey,
    getCurrentTimeline,
    generationRef,
    requestSignal: requestScopeController.signal,
    setState,
  });
  const loadAroundTurn = useAroundTurnLoader({
    apiPort,
    sessionId,
    threadId,
    workspaceId,
    sessionCacheKey,
    getCurrentTimeline,
    generationRef,
    requestSignal: requestScopeController.signal,
    setState,
  });
  const loadMoreContext = useContextNoticeLoader({ apiPort, sessionId, threadId, workspaceId, sessionCacheKey,
    getCurrentTimeline, generationRef, requestSignal: requestScopeController.signal, setState, refreshTurnHistory });
  return {
    windowReady, retryRecovery,
    reconcileTranscriptHistory,
    refreshExecution,
    retainTurnBodies,
    loadMoreContext,
    loadAroundTurn,
    loadNewerTurns,
    loadLatestTurns: loadInitialTurns,
    loadOlderTurns,
    loadTurnDetails,
    refreshTurnHistory,
  };
}
