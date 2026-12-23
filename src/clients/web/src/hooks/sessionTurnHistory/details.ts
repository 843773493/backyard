import type { ExecutionItemReference, InternalExecutionRecord } from "../../state/session/internalExecutionHistory";
import type { ProcessDetailSelection } from "../../api/session/sessionTurnHistory";
import {
  startTransition,
  useCallback,
  useRef,
} from "react";
import { HttpRequestError, isTransientNetworkError } from "../../api/http";
import {
  loadSessionHistory,
  StaleTurnCursorHttpError,
  StaleTurnReferenceHttpError,
  type LoadTurnDetails,
  type TurnHistoryInclude,
  type TurnHistoryLoadRequestPayload,
} from "../../api/session/sessionTurnHistory";
import {
  applyTurnDetails,
  applyHistoryFragment,
  applyTurnInputHistory,
  decideTurnProjectionEpoch,
  markTurnsLoading,
  upsertTurns,
  writeTurnTimelineCache,
} from "../../state/session/turnTimeline";
import type { TurnDetailBatchRequest } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";
import {
  timelineForScope,
  type TurnScopeLoaderProps,
  waitForDelayAborted,
  writeTurnLoadFailure,
} from "./turnLoadSupport";

const TURN_DETAIL_COMMIT_RETRY_DELAYS_MS = [100, 250, 500, 1000] as const;

function isTurnProjectionCommitConflict(error: unknown): boolean {
  return error instanceof StaleTurnCursorHttpError
    || (error instanceof HttpRequestError && error.status === 409);
}

function detailRequestIds(turnIds: string[]): TurnDetailBatchRequest["turn_ids"] {
  const uniqueIds = [...new Set(turnIds.filter(Boolean))];
  if (uniqueIds.length < 1 || uniqueIds.length > 4) {
    throw new Error(`Turn 详情请求数量必须在 1 到 4 之间，实际为 ${uniqueIds.length}`);
  }
  return uniqueIds as TurnDetailBatchRequest["turn_ids"];
}

/** 编辑器与内嵌报告的过程详情都绑定同一冻结历史位置。 */
export function processDetailQuery(
  selection: ProcessDetailSelection, turnIds: string[], include: TurnHistoryInclude[] | undefined,
): TurnHistoryLoadRequestPayload & { direction: "tail" | "around" | "before" | "after" } {
  return {
    direction: selection.beforeCursor ? "before" : selection.afterCursor ? "after" : selection.anchorItemId ? "around" : "tail",
    ...(selection.executionId ? { execution_id: selection.executionId } : { turn_ids: turnIds }),
    item_ids: selection.itemIds, cursor: selection.beforeCursor ?? selection.afterCursor, anchor_item_id: selection.anchorItemId,
    ...(selection.committedItem ? { committed_item_revision: selection.sourceViewRevision }
      : { source_view_id: selection.sourceViewId, source_view_revision: selection.sourceViewRevision }),
    include,
  };
}

/** 可见的自动回补只取正文气泡。思考、工具详情由各自的展开控件读取。 */
export async function restoreExecutionItemBodies(
  executions: readonly InternalExecutionRecord[], requested: ExecutionItemReference[],
  visibleItemIds: () => readonly string[], signal: AbortSignal, loadDetails: LoadTurnDetails,
): Promise<void> {
  const byExecution = new Map<string, Set<string>>();
  for (const { executionId, itemId } of requested) {
    const execution = executions.find(item => item.execution_id === executionId);
    if (!execution?.response_items.some(part => part.source.item_id === itemId && part.bodyEvicted
      && (part.kind === "text" || part.kind === "content" || part.kind === "final_text"))) continue;
    const ids = byExecution.get(executionId) ?? new Set<string>();
    ids.add(itemId);
    byExecution.set(executionId, ids);
  }
  for (const [executionId, itemIds] of byExecution) {
    const execution = executions.find(item => item.execution_id === executionId);
    if (!execution?.sourceViewId || execution.sourceViewRevision === undefined) continue;
    const ids = [...itemIds];
    for (let offset = 0; offset < ids.length; offset += 4) {
      if (signal.aborted) return;
      const selection = ids.slice(offset, offset + 4).filter(id => visibleItemIds().includes(id));
      if (!selection.length) continue;
      await loadDetails([], null, false, ["internal", "assistant"],
        undefined, {
          executionId, itemIds: selection, sourceViewId: execution.sourceViewId, sourceViewRevision: execution.sourceViewRevision,
        });
    }
  }
}

export function useTurnDetailLoader({
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  sessionCacheKey,
  generationRef,
  requestSignal,
  setState,
  onMissingTurn,
  refreshExecution,
}: TurnScopeLoaderProps & { refreshExecution: (executionId: string) => Promise<void> }): LoadTurnDetails {
  const inFlightByTurnId = useRef(new Map<string, {
    requestIdentity: string | null;
    request: Promise<void>;
  }>());
  const invalidationVersionByTurnId = useRef(new Map<string, number>());
  const fulfilledInvalidationByTurnId = useRef(new Map<string, number>());
  const invalidationLoopByTurnId = useRef(new Map<string, Promise<void>>());
  const selectedDetailsInFlight = useRef(new Map<string, Promise<void>>());
  const inFlightScopeSignal = useRef(requestSignal);
  if (inFlightScopeSignal.current !== requestSignal) {
    inFlightScopeSignal.current = requestSignal;
    inFlightByTurnId.current.clear();
    invalidationVersionByTurnId.current.clear();
    fulfilledInvalidationByTurnId.current.clear();
    invalidationLoopByTurnId.current.clear();
    selectedDetailsInFlight.current.clear();
  }
  const requestNewDetails = useCallback(async (
    requestIds: TurnDetailBatchRequest["turn_ids"],
    include?: TurnHistoryInclude[],
    toolCallIds?: string[],
  ) => {
    if (apiPort === null || !sessionId || !sessionCacheKey) return;
    const targetGeneration = generationRef.current;
    setState((previous) => {
      const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
      if (timeline.generation !== targetGeneration) return previous;
      return {
        ...previous,
        turnTimelinesByThreadScope: writeTurnTimelineCache(
          previous.turnTimelinesByThreadScope,
          sessionCacheKey,
          markTurnsLoading(timeline, requestIds),
        ),
      };
    });

    try {
      let page: Awaited<ReturnType<typeof loadSessionHistory>> | null = null;
      for (
        let attempt = 0;
        attempt <= TURN_DETAIL_COMMIT_RETRY_DELAYS_MS.length;
        attempt += 1
      ) {
        try {
          page = await loadSessionHistory(
            apiPort,
            sessionId,
            {
              direction: "around",
              turn_ids: requestIds,
              ...(include ? { include } : {}),
              ...(toolCallIds ? { tool_call_ids: toolCallIds } : {}),
            },
            workspaceId,
            requestSignal,
            threadId,
          );
          break;
        } catch (error) {
          // stale_turn_reference 表示请求携带的旧 Turn 已不属于当前上下文，
          // 不是投影写锁。继续重试同一个旧 ID 只会制造持续的 409 风暴。
          if (error instanceof StaleTurnReferenceHttpError) {
            throw error;
          }
          if (
            (!(error instanceof HttpRequestError) || error.status !== 404)
            && !isTurnProjectionCommitConflict(error)
          ) {
            throw error;
          }
          if (attempt >= TURN_DETAIL_COMMIT_RETRY_DELAYS_MS.length) {
            throw error;
          }
          const shouldContinue = await waitForDelayAborted(
            TURN_DETAIL_COMMIT_RETRY_DELAYS_MS[attempt],
            requestSignal,
          );
          if (!shouldContinue) return;
        }
      }
      if (page === null) {
        throw new Error("Turn 详情请求未返回结果");
      }
      startTransition(() => {
        setState((previous) => {
          if (requestSignal.aborted || generationRef.current !== targetGeneration) return previous;
          const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
          if (timeline.generation !== targetGeneration) return previous;
          const epochDecision = decideTurnProjectionEpoch(
            timeline.projectionEpoch,
            page.projection_epoch,
          );
          if (epochDecision === "discard_older") return previous;
          if (epochDecision === "refresh_bootstrap") {
            return {
              ...previous,
              sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1,
              status: "Turn 投影已更新，正在重新加载",
            };
          }
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              include?.includes("user") && include.every(field => field === "user" || field === "metadata")
                ? applyTurnInputHistory(timeline, page) : applyTurnDetails(
                upsertTurns(timeline, page.summaries ?? []),
                {
                  items: page.items,
                  projection_epoch: page.projection_epoch,
                },
              ),
            ),
          };
        });
      });
    } catch (error) {
      if (requestSignal.aborted) return;
      if (error instanceof StaleTurnReferenceHttpError) {
        // 旧 Turn 由 bootstrap 重新校准；必须登记为失效引用，避免
        // SSE/详情回放再次携带同一批旧 ID，持续制造 409 风暴。
        // refreshTurnHistory 只移除时间线中的旧 Turn，不会清空会话树或实时 pending conversation。
        onMissingTurn(requestIds);
        return;
      }
      if (isTurnProjectionCommitConflict(error)) {
        setState((previous) => ({
          ...previous,
          status: "Turn 历史正在提交，已保留当前回合，稍后重试",
        }));
        throw error;
      }
      if (error instanceof HttpRequestError && error.status === 404) {
        onMissingTurn(requestIds);
        return;
      }
      if (isTransientNetworkError(error)) {
        setState((previous) => {
          const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
          if (timeline.generation !== targetGeneration) return previous;
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              {
                ...timeline,
                loadingDetailIds: timeline.loadingDetailIds.filter(
                  (turnId) => !requestIds.includes(turnId),
                ),
                error: null,
              },
            ),
            status: "历史连接暂时变化，已保留当前回合，可继续重试",
          };
        });
        return;
      }
      const message = errorMessage(error);
      writeTurnLoadFailure(setState, sessionCacheKey, targetGeneration, message);
      throw error;
    }
  }, [
    apiPort,
    generationRef,
    onMissingTurn,
    requestSignal,
    sessionCacheKey,
    sessionId,
    threadId,
    setState,
    workspaceId,
  ]);
  return useCallback(async (
    turnIds: string[],
    requestIdentity: string | null = null,
    refreshAfterInFlight: boolean = false,
    include?: TurnHistoryInclude[],
    toolCallIds?: string[],
    selection?: ProcessDetailSelection,
    beforeApply?: () => void,
  ) => {
    if (apiPort === null || !sessionId || !sessionCacheKey) return;
    if (selection) {
      const targetGeneration = generationRef.current;
      const query = processDetailQuery(selection, turnIds, include);
      const key = JSON.stringify([targetGeneration, query]);
      const inFlight = selectedDetailsInFlight.current;
      const previousRequest = inFlight.get(key);
      if (previousRequest) return previousRequest;

      const request = (async () => {
        let page;
        try {
          page = await loadSessionHistory(apiPort, sessionId, query, workspaceId, requestSignal, threadId);
        } catch (error) {
          if (requestSignal.aborted || generationRef.current !== targetGeneration) return;
          if (!(error instanceof StaleTurnCursorHttpError)) throw error;
          // 旧续点只属于旧视图。重读同一过程取得新绑定，保留主分页和 Item 展开态。
          if (selection.executionId) await refreshExecution(selection.executionId);
          else await requestNewDetails(detailRequestIds(turnIds));
          return;
        }
        if (requestSignal.aborted || generationRef.current !== targetGeneration) return;
        beforeApply?.();
        setState(previous => {
          const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
          if (requestSignal.aborted || timeline.generation !== targetGeneration) return previous;
          return { ...previous, turnTimelinesByThreadScope: writeTurnTimelineCache(previous.turnTimelinesByThreadScope,
            sessionCacheKey, applyHistoryFragment(timeline, page, include?.includes("activity_outline") ? query.direction : undefined,
              selection.committedItem ? selection.sourceViewRevision : undefined)) };
        });
      })();
      inFlight.set(key, request);
      try { await request; }
      finally { if (inFlight.get(key) === request) inFlight.delete(key); }
      return;
    }
    if (turnIds.length === 0) return;
    const requestIds = detailRequestIds(turnIds);
    if (refreshAfterInFlight) {
      const refreshLoops = requestIds.map((turnId) => {
        invalidationVersionByTurnId.current.set(
          turnId,
          (invalidationVersionByTurnId.current.get(turnId) ?? 0) + 1,
        );
        const existingLoop = invalidationLoopByTurnId.current.get(turnId);
        if (existingLoop) return existingLoop;

        let refreshLoop: Promise<void>;
        refreshLoop = (async () => {
          const initialRequest = inFlightByTurnId.current.get(turnId)?.request;
          if (initialRequest) {
            await Promise.allSettled([initialRequest]);
          }
          while (!requestSignal.aborted) {
            const desiredVersion =
              invalidationVersionByTurnId.current.get(turnId) ?? 0;
            const fulfilledVersion =
              fulfilledInvalidationByTurnId.current.get(turnId) ?? 0;
            if (fulfilledVersion >= desiredVersion) return;

            const request = requestNewDetails(
              [turnId] as TurnDetailBatchRequest["turn_ids"],
              include,
            );
            inFlightByTurnId.current.set(turnId, {
              requestIdentity: null,
              request,
            });
            try {
              await request;
              // 旧 scope 的完成不能抵扣新 scope 中同一 Turn 的刷新版本。
              if (requestSignal.aborted) return;
              fulfilledInvalidationByTurnId.current.set(
                turnId,
                desiredVersion,
              );
            } finally {
              if (inFlightByTurnId.current.get(turnId)?.request === request) {
                inFlightByTurnId.current.delete(turnId);
              }
            }
          }
        })().finally(() => {
          if (invalidationLoopByTurnId.current.get(turnId) === refreshLoop) {
            invalidationLoopByTurnId.current.delete(turnId);
          }
        });
        invalidationLoopByTurnId.current.set(turnId, refreshLoop);
        return refreshLoop;
      });
      await Promise.all([...new Set(refreshLoops)]);
      return;
    }

    const pendingRequests: Promise<void>[] = [];
    const newIds: string[] = [];
    for (const turnId of requestIds) {
      const invalidationLoop = invalidationLoopByTurnId.current.get(turnId);
      if (invalidationLoop) {
        pendingRequests.push(invalidationLoop);
        continue;
      }
      const pending = inFlightByTurnId.current.get(turnId);
      if (!pending || (
        requestIdentity !== null
        && pending.requestIdentity !== requestIdentity
      )) {
        newIds.push(turnId);
      } else {
        pendingRequests.push(pending.request);
      }
    }
    if (newIds.length > 0) {
      let request: Promise<void>;
      request = requestNewDetails(
        newIds as TurnDetailBatchRequest["turn_ids"],
        include,
        toolCallIds,
      ).finally(() => {
        for (const turnId of newIds) {
          if (inFlightByTurnId.current.get(turnId)?.request === request) {
            inFlightByTurnId.current.delete(turnId);
          }
        }
      });
      for (const turnId of newIds) {
        inFlightByTurnId.current.set(turnId, {
          requestIdentity,
          request,
        });
      }
      pendingRequests.push(request);
    }
    await Promise.all([...new Set(pendingRequests)]);
  }, [
    apiPort,
    requestNewDetails,
    requestSignal,
    sessionCacheKey,
    sessionId,
    threadId, workspaceId, generationRef, setState, refreshExecution,
  ]);
}
