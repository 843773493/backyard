import type { ProcessDetailSelection } from "../../api/session/sessionTurnHistory";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { SetAppState } from "../contentViewLoaderTypes";
import type { TurnHistoryInclude } from "../../api/session/sessionTurnHistory";
import { loadSessionHistory } from "../../api/session/sessionTurnHistory";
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
import { errorMessage } from "../../utils/errorMessage";
import { useTurnBootstrap } from "./bootstrap";
import { useTurnDetailLoader } from "./details";
import { useContextNoticeLoader } from "./contextNotices";
import { writeTurnLoadFailure } from "./turnLoadSupport";
import {
  useAroundTurnLoader,
  useInitialTurnLoader,
  useNewerTurnLoader,
  useOlderTurnLoader,
} from "./page";

export function useSessionTurnHistory({
  initialBootstrap,
  resumeLoadedWindow,
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  sessionCacheKey,
  getCurrentTimeline,
  reloadNonce,
  reconcileOnReload,
  setState,
}: {
  initialBootstrap?: Promise<SessionTurnBootstrap>;
  resumeLoadedWindow?: boolean;
  apiPort: number | null;
  sessionId: string | null;
  threadId?: string;
  workspaceId: string | null;
  sessionCacheKey: string | null;
  getCurrentTimeline: () => SessionTurnTimeline | null;
  reloadNonce: number;
  reconcileOnReload?: boolean;
  setState: SetAppState;
}) {
  const generationRef = useRef(0);
  const invalidatedTurnIdsRef = useRef(new Set<string>());
  const [manualReloadNonce, setManualReloadNonce] = useState(0);
  const refreshTurnHistory = useCallback((missingTurnIds: string[] = []) => {
    if (missingTurnIds.length > 0 && sessionCacheKey) {
      for (const turnId of missingTurnIds) {
        invalidatedTurnIdsRef.current.add(turnId);
      }
      setState((previous) => {
        const current = previous.turnTimelinesBySession.get(sessionCacheKey);
        if (!current) return previous;
        let next = current;
        for (const turnId of missingTurnIds) {
          next = dropTurn(next, turnId);
        }
        return {
          ...previous,
          turnTimelinesBySession: writeTurnTimelineCache(
            previous.turnTimelinesBySession,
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
  const reconcileTranscriptHistory = useCallback(async (position: TranscriptHistoryVersion) => {
    const timeline = getCurrentTimeline();
    if (apiPort === null || !sessionId || !sessionCacheKey || !timeline || requestScopeController.signal.aborted) return;
    const epoch = decideTurnProjectionEpoch(timeline.projectionEpoch, position.projection_epoch);
    if (epoch === "discard_older") return;
    if (epoch === "refresh_bootstrap") {
      refreshTurnHistory();
      return;
    }
    if (position.history_view_revision <= (timeline.historyViewRevision ?? 0)) return;

    const anchorTurnId = timeline.hasAfter
      ? timeline.bodyWindowTurnIds?.at(-1) ?? timeline.orderedTurnIds.at(-1)
      : timeline.orderedTurnIds.at(-1);
    const page = await loadSessionHistory(apiPort, sessionId, anchorTurnId
      ? { direction: "around", anchor_turn_id: anchorTurnId, before_turns: 0, after_turns: timeline.hasAfter ? 0 : 5 }
      : { direction: "tail", turns: 5 },
    workspaceId, requestScopeController.signal, threadId);
    if (requestScopeController.signal.aborted) return;
    setState(previous => {
      const current = previous.turnTimelinesBySession.get(sessionCacheKey);
      if (!current || current.generation !== timeline.generation || requestScopeController.signal.aborted) return previous;
      const pageEpoch = decideTurnProjectionEpoch(current.projectionEpoch, page.projection_epoch);
      if (pageEpoch === "refresh_bootstrap") {
        return { ...previous, sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1 };
      }
      if (pageEpoch === "discard_older" || (page.source_view_revision ?? 0) < position.history_view_revision) return previous;
      return { ...previous, turnTimelinesBySession: writeTurnTimelineCache(previous.turnTimelinesBySession, sessionCacheKey,
        applyTurnHistoryPage(current, page, current.hasAfter ? "details" : anchorTurnId ? "after" : "around")) };
    });
  }, [apiPort, getCurrentTimeline, refreshTurnHistory, requestScopeController.signal, sessionCacheKey, sessionId,
    setState, threadId, workspaceId]);
  const refreshExecution = useCallback(async (executionId: string) => {
    if (apiPort === null || !sessionId || !sessionCacheKey || requestScopeController.signal.aborted) return;
    const generation = generationRef.current;
    const page = await loadSessionHistory(apiPort, sessionId, {
      execution_id: executionId,
      include: ["internal", "reasoning_summary", "tool_summary", "final_response"],
    }, workspaceId, requestScopeController.signal, threadId);
    setState(previous => {
      const current = previous.turnTimelinesBySession.get(sessionCacheKey);
      if (requestScopeController.signal.aborted || !current || current.generation !== generation) return previous;
      const epoch = decideTurnProjectionEpoch(current.projectionEpoch, page.projection_epoch);
      if (epoch === "refresh_bootstrap") {
        return {...previous, sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1};
      }
      if (epoch === "discard_older" || !page.internal_executions?.length
        || (page.source_view_revision ?? -1) < (current.historyViewRevision ?? 0)) return previous;
      return {...previous, turnTimelinesBySession: writeTurnTimelineCache(previous.turnTimelinesBySession,
        sessionCacheKey, applyTurnHistoryPage(current, page, "details"))};
    });
  }, [apiPort, sessionId, sessionCacheKey, requestScopeController, workspaceId, threadId, setState]);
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
    refreshExecution,
  });
  const loadTurnDetails = useCallback(async (
    turnIds: string[],
    requestIdentity: string | null = null,
    refreshAfterInFlight = false,
    include?: TurnHistoryInclude[],
    toolCallIds?: string[],
    selection?: ProcessDetailSelection,
  ): Promise<void> => {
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
    );
  }, [loadTurnDetailsRaw]);
  const executionBodyWindow = useRef<readonly string[]>([]);
  const retainTurnBodies = useCallback(async (turnIds: string[], executionItems: ExecutionItemReference[] = []) => {
    if (!sessionCacheKey) return;
    const timeline = getCurrentTimeline();
    const missing = turnIds.filter(id => timeline?.turnsById[id]?.bodyEvicted);
    const itemIds = executionItems.map(item => item.itemId);
    executionBodyWindow.current = itemIds;
    setState(previous => {
      const current = previous.turnTimelinesBySession.get(sessionCacheKey);
      if (!current) return previous;
      const retained = current.bodyWindowTurnIds;
      const retainedItems = current.bodyWindowExecutionItemIds;
      if (retained?.length === turnIds.length && retained.every((id, index) => id === turnIds[index])
        && retainedItems?.length === itemIds.length && retainedItems.every((id, index) => id === itemIds[index])) return previous;
      return { ...previous, turnTimelinesBySession: writeTurnTimelineCache(previous.turnTimelinesBySession,
        sessionCacheKey, { ...current, bodyWindowTurnIds: turnIds, bodyWindowExecutionItemIds: itemIds }) };
    });
    const generation = generationRef.current;
    try {
      // 沿唯一详情 reader 分批补读，不生成分页游标，也不重载整个时间线。
      for (let index = 0; index < missing.length; index += 4) {
        if (requestScopeController.signal.aborted) return;
        await loadTurnDetails(missing.slice(index, index + 4));
      }
      const byExecution = new Map<string, string[]>();
      for (const reference of executionItems) {
        const execution = timeline?.internalExecutions.find(item => item.execution_id === reference.executionId);
        if (!execution?.response_items.some(part => part.source.item_id === reference.itemId && part.bodyEvicted)) continue;
        const ids = byExecution.get(reference.executionId) ?? [];
        if (!ids.includes(reference.itemId)) ids.push(reference.itemId);
        byExecution.set(reference.executionId, ids);
      }
      for (const [executionId, ids] of byExecution) for (let index = 0; index < ids.length; index += 4) {
        if (requestScopeController.signal.aborted) return;
        const execution = timeline?.internalExecutions.find(entry => entry.execution_id === executionId);
        if (!execution?.sourceViewId || execution.sourceViewRevision === undefined) continue;
        const selected = ids.slice(index, index + 4).filter(id => executionBodyWindow.current.includes(id));
        if (!selected.length) continue;
        await loadTurnDetails([], null, false, ["internal", "assistant", "thinking", "tool_call", "tool_result"],
          undefined, {executionId, itemIds: selected,
            sourceViewId: execution.sourceViewId, sourceViewRevision: execution.sourceViewRevision});
      }
    } catch (error) {
      if (!requestScopeController.signal.aborted) {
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
    onMissingTurn: refreshTurnHistory,
  });
  useTurnBootstrap({
    initialBootstrap,
    resumeLoadedWindow,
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
