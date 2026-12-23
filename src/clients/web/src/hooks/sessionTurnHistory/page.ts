import { useCallback, useLayoutEffect, useRef, useState, type MutableRefObject } from "react";
import { HttpRequestError, isTransientNetworkError } from "../../api/http";
import {
  loadSessionHistory,
  StaleTurnCursorHttpError,
  StaleTurnReferenceHttpError,
  type LoadAroundTurn,
  type LoadDirectionalTurnPage,
  type TurnHistoryLoadRequestPayload,
} from "../../api/session/sessionTurnHistory";
import {
  applyTurnHistoryPage,
  applyHistoryFragment,
  decideTurnProjectionEpoch,
  writeTurnTimelineCache,
  type SessionTurnTimeline,
} from "../../state/session/turnTimeline";
import type { SetAppState } from "../contentViewLoaderTypes";
import { errorMessage } from "../../utils/errorMessage";
import { t } from "../../../../shared/core/i18n/index.js";
import {
  preserveTimelineAfterTransientNetworkFailure,
  timelineForScope,
  type TurnScopeLoaderProps,
  waitForDelayAborted,
  writeTurnLoadFailure,
  writeTransientNetworkPreserved,
} from "./turnLoadSupport";

type TurnPageDirection = "before" | "after";
export type InitialHistoryAnchor = Pick<TurnHistoryLoadRequestPayload, "anchor_turn_id" | "anchor_item_id" | "anchor_context">;

const INITIAL_HISTORY_TURNS = 5;
const CURSOR_HISTORY_TURNS = 3;
const INITIAL_HISTORY_RETRY_DELAYS_MS = [100, 250, 500, 1000, 2000] as const;

function pageCursor(
  timeline: SessionTurnTimeline,
  direction: TurnPageDirection,
): string | null {
  return direction === "before"
    ? timeline.beforeCursor
    : timeline.afterCursor;
}

function pageHasMore(
  timeline: SessionTurnTimeline,
  direction: TurnPageDirection,
): boolean {
  return direction === "before" ? timeline.hasBefore : timeline.hasAfter;
}

function loadingPatch(
  direction: TurnPageDirection,
  loading: boolean,
): Partial<SessionTurnTimeline> {
  return direction === "before"
    ? { loadingBefore: loading }
    : { loadingAfter: loading };
}

function isLoading(
  timeline: SessionTurnTimeline,
  direction: TurnPageDirection,
): boolean {
  return direction === "before" ? timeline.loadingBefore : timeline.loadingAfter;
}

function isInitialHistoryRetryableError(error: unknown): boolean {
  if (error instanceof StaleTurnCursorHttpError) {
    return true;
  }
  if (error instanceof StaleTurnReferenceHttpError) return false;
  if (isTransientNetworkError(error)) return true;
  return error instanceof HttpRequestError
    && (error.status === 404 || error.status === 409);
}

export function useInitialTurnLoader({
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  sessionCacheKey,
  generationRef,
  requestSignal,
  setState,
  onMissingTurn,
}: TurnScopeLoaderProps) {
  return useCallback(async (latestTurnId?: string, readingAnchor?: InitialHistoryAnchor) => {
    if (apiPort === null || !sessionId || !sessionCacheKey || requestSignal.aborted) return;
    const targetGeneration = generationRef.current;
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
            loadingBefore: true,
            error: null,
          },
        ),
      };
    });

    try {
      let page: Awaited<ReturnType<typeof loadSessionHistory>> | null = null;
      for (
        let attempt = 0;
        attempt <= INITIAL_HISTORY_RETRY_DELAYS_MS.length;
        attempt += 1
      ) {
        try {
          page = await loadSessionHistory(
            apiPort,
            sessionId,
            readingAnchor
              // 恢复范围须容纳尾部首读能展示的后续内容，避免锚点被短窗口的底部钳住。
              ? { direction: "around", ...readingAnchor, before_turns: CURSOR_HISTORY_TURNS, after_turns: INITIAL_HISTORY_TURNS }
              : { direction: "tail", turns: INITIAL_HISTORY_TURNS },
            workspaceId,
            requestSignal,
            threadId,
          );
          break;
        } catch (error) {
          if (
            !isInitialHistoryRetryableError(error)
            || attempt >= INITIAL_HISTORY_RETRY_DELAYS_MS.length
          ) {
            throw error;
          }
          const shouldContinue = await waitForDelayAborted(
            INITIAL_HISTORY_RETRY_DELAYS_MS[attempt],
            requestSignal,
          );
          if (!shouldContinue) return;
        }
      }
      if (page === null) {
        throw new Error("Turn 首次历史请求未返回结果");
      }
      if (requestSignal.aborted || generationRef.current !== targetGeneration) return;
      setState((previous) => {
        const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
        if (requestSignal.aborted || timeline.generation !== targetGeneration) return previous;
        const epochDecision = decideTurnProjectionEpoch(
          timeline.projectionEpoch,
          page.projection_epoch,
        );
        if (epochDecision === "discard_older") {
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, loadingBefore: false },
            ),
          };
        }
        if (epochDecision === "refresh_bootstrap") {
          return {
            ...previous,
            sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, loadingBefore: false },
            ),
            status: "Turn 投影已更新，正在重新加载",
          };
        }
        return {
          ...previous,
          turnTimelinesByThreadScope: writeTurnTimelineCache(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
            applyTurnHistoryPage(timeline, page, "around"),
          ),
        };
      });
    } catch (error) {
      if (requestSignal.aborted) {
        setState((previous) => {
          const timeline = timelineForScope(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
          );
          if (timeline.generation !== targetGeneration) return previous;
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, loadingBefore: false },
            ),
          };
        });
        return;
      }
      if (error instanceof StaleTurnCursorHttpError) {
        setState((previous) => {
          const timeline = timelineForScope(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
          );
          if (timeline.generation !== targetGeneration) return previous;
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              {
                ...timeline,
                loadingBefore: false,
                error: null,
              },
            ),
            status: "Turn 历史正在提交，已保留当前回合，稍后重试",
          };
        });
        return;
      }
      if (error instanceof StaleTurnReferenceHttpError) {
        // stale_turn_reference 表示旧缓存位置已失效，不是写锁。
        // bootstrap 会在发送/刷新后重建时间线，不能重复请求同一个旧位置。
        setState((previous) => {
          const timeline = timelineForScope(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
          );
          if (timeline.generation !== targetGeneration) return previous;
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              {
                ...timeline,
                loadingBefore: false,
                error: null,
              },
            ),
            status: "历史位置已失效，正在使用最新上下文重新加载",
          };
        });
        return;
      }
      if (error instanceof HttpRequestError && error.status === 409) {
        setState((previous) => {
          const timeline = timelineForScope(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
          );
          if (timeline.generation !== targetGeneration) return previous;
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              {
                ...timeline,
                loadingBefore: false,
                error: null,
              },
            ),
            status: "Turn 历史正在提交，已保留当前回合，稍后重试",
          };
        });
        return;
      }
      if (isTransientNetworkError(error)) {
        writeTransientNetworkPreserved(setState, sessionCacheKey, targetGeneration);
        return;
      }
      if (error instanceof HttpRequestError && error.status === 404 && latestTurnId) {
        onMissingTurn([latestTurnId]);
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
}

export function useDirectionalTurnLoader({
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  sessionCacheKey,
  getCurrentTimeline,
  generationRef,
  requestSignal,
  setState,
  direction,
}: {
  apiPort: number | null;
  sessionId: string | null;
  threadId?: string;
  workspaceId: string | null;
  sessionCacheKey: string | null;
  getCurrentTimeline: () => SessionTurnTimeline | null;
  generationRef: MutableRefObject<number>;
  requestSignal: AbortSignal;
  setState: SetAppState;
  direction: TurnPageDirection;
}): LoadDirectionalTurnPage {
  return useCallback<LoadDirectionalTurnPage>(async (beforeApply) => {
    if (apiPort === null || !sessionId || !sessionCacheKey) return;
    const targetGeneration = generationRef.current;
    const currentTimeline = getCurrentTimeline();
    const cursor = currentTimeline ? pageCursor(currentTimeline, direction) : null;
    if (
      !currentTimeline
      || currentTimeline.generation !== targetGeneration
      || isLoading(currentTimeline, direction)
      || !pageHasMore(currentTimeline, direction)
      || !cursor
    ) {
      return;
    }
    setState((previous) => {
      const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
      if (
        timeline.generation !== targetGeneration
        || isLoading(timeline, direction)
        || !pageHasMore(timeline, direction)
        || pageCursor(timeline, direction) !== cursor
      ) {
        return previous;
      }
      return {
        ...previous,
        turnTimelinesByThreadScope: writeTurnTimelineCache(
          previous.turnTimelinesByThreadScope,
          sessionCacheKey,
          { ...timeline, ...loadingPatch(direction, true), error: null },
        ),
      };
    });

    try {
      const page = await loadSessionHistory(
        apiPort,
        sessionId,
        { direction, cursor, turns: CURSOR_HISTORY_TURNS },
        workspaceId,
        requestSignal,
        threadId,
      );
      requestSignal.throwIfAborted();
      if (generationRef.current !== targetGeneration) return;
      const live = getCurrentTimeline();
      if (!live || live.generation !== targetGeneration || pageCursor(live, direction) !== cursor) return;
      // 读取等待期间仍可滚动或重新测量；采样提交前的实际视口，不在 state updater 内读 DOM。
      if (decideTurnProjectionEpoch(live.projectionEpoch, page.projection_epoch) === "apply") beforeApply?.();
      setState((previous) => {
        const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
        if (timeline.generation !== targetGeneration || pageCursor(timeline, direction) !== cursor) return previous;
        const epochDecision = decideTurnProjectionEpoch(
          timeline.projectionEpoch,
          page.projection_epoch,
        );
        if (epochDecision === "discard_older") {
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, ...loadingPatch(direction, false) },
            ),
          };
        }
        if (epochDecision === "refresh_bootstrap") {
          return {
            ...previous,
            sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, ...loadingPatch(direction, false) },
            ),
            status: "Turn 投影已更新，正在重新加载",
          };
        }
        return {
          ...previous,
          turnTimelinesByThreadScope: writeTurnTimelineCache(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
            applyTurnHistoryPage(timeline, page, direction),
          ),
        };
      });
    } catch (error) {
      if (requestSignal.aborted) {
        setState((previous) => {
          const timeline = timelineForScope(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
          );
          if (
            timeline.generation !== targetGeneration
            || !isLoading(timeline, direction)
          ) {
            return previous;
          }
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, ...loadingPatch(direction, false) },
            ),
          };
        });
        return;
      }
      if (error instanceof StaleTurnCursorHttpError) {
        setState((previous) => {
          const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
          if (timeline.generation !== targetGeneration) return previous;
          return {
            ...previous,
            sessionHistoryReloadNonce: previous.sessionHistoryReloadNonce + 1,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              { ...timeline, ...loadingPatch(direction, false) },
            ),
            status: "Turn 历史游标已失效，正在重新校准",
          };
        });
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
              preserveTimelineAfterTransientNetworkFailure(
                { ...timeline, ...loadingPatch(direction, false) },
                targetGeneration,
              ),
            ),
            status: "历史连接暂时变化，已保留当前内容，可继续重试",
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
    direction,
    generationRef,
    getCurrentTimeline,
    requestSignal,
    sessionCacheKey,
    sessionId,
    threadId,
    setState,
    workspaceId,
  ]);
}

export function useOlderTurnLoader(props: Omit<Parameters<typeof useDirectionalTurnLoader>[0], "direction">): LoadDirectionalTurnPage {
  return useDirectionalTurnLoader({ ...props, direction: "before" });
}

export function useNewerTurnLoader(props: Omit<Parameters<typeof useDirectionalTurnLoader>[0], "direction">): LoadDirectionalTurnPage {
  return useDirectionalTurnLoader({ ...props, direction: "after" });
}

export function useAroundTurnLoader({
  apiPort,
  sessionId,
  threadId,
  workspaceId,
  sessionCacheKey,
  getCurrentTimeline,
  generationRef,
  requestSignal,
  setState,
}: Omit<Parameters<typeof useDirectionalTurnLoader>[0], "direction">):
  LoadAroundTurn {
  const activeRequestRef = useRef<AbortController | null>(null);
  const [afterWindowCommit, setAfterWindowCommit] = useState<() => void>();
  useLayoutEffect(() => { afterWindowCommit?.(); }, [afterWindowCommit]);
  return useCallback<LoadAroundTurn>(async (anchorTurnId, navigationSignal, anchorMessage, toolResultId, item, executionId, context) => {
    if (apiPort === null || !sessionId || !sessionCacheKey || !anchorTurnId && !item && !executionId) {
      throw new Error("当前会话尚未就绪，无法定位轮次");
    }
    const targetGeneration = generationRef.current;
    const currentTimeline = getCurrentTimeline();
    if (!currentTimeline?.threadId || currentTimeline.generation !== targetGeneration) {
      throw new Error("当前线程历史尚未就绪，请稍后重试");
    }
    activeRequestRef.current?.abort();
    const controller = new AbortController();
    activeRequestRef.current = controller;
    const signal = AbortSignal.any([requestSignal, controller.signal, ...(navigationSignal ? [navigationSignal] : [])]);
    const isCurrentRequest = () => activeRequestRef.current === controller
      && generationRef.current === targetGeneration
      && getCurrentTimeline()?.threadId === currentTimeline.threadId;
    const releaseLoading = () => {
      setState((previous) => {
        const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
        // 离开 owner 后仍可清原 generation；同代后继请求的标志由它自己持有。
        if (activeRequestRef.current !== controller
          || timeline.generation !== targetGeneration
          || timeline.threadId !== currentTimeline.threadId) return previous;
        return {
          ...previous,
          turnTimelinesByThreadScope: writeTurnTimelineCache(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
            { ...timeline, loadingBefore: false, loadingAfter: false },
          ),
        };
      });
    };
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
            loadingBefore: true,
            loadingAfter: true,
          },
        ),
      };
    });
    try {
      for (let attempt = 0; attempt < 2; attempt++) {
        const page = await loadSessionHistory(
          apiPort,
          sessionId,
          {
            direction: executionId ? "tail" : "around",
            ...(executionId ? { execution_id: executionId } : item ? { anchor_item_id: item.item_id } : { anchor_turn_id: anchorTurnId }),
            ...(anchorMessage ? { anchor_message: anchorMessage } : {}),
            ...(toolResultId ? { anchor_tool_result: toolResultId } : {}),
            ...(context ? {anchor_context:context} : {}),
            ...(item ? { include: ["user", "metadata", "internal", "final_response"] as const } : {}),
            ...(!executionId ? { before_turns: CURSOR_HISTORY_TURNS, after_turns: CURSOR_HISTORY_TURNS } : { include: ["internal", "text", "final_response"] as const }),
          },
          workspaceId,
          signal,
          currentTimeline.threadId,
        );
        signal.throwIfAborted();
        if (!isCurrentRequest()) throw new Error("轮次定位请求的会话线程已切换");
        if (page.thread_id !== currentTimeline.threadId) throw new Error("指定轮次历史的 thread owner 与请求不一致");
        if (context && ![...page.items.flatMap(turn => turn.response_items ?? []),
          ...(page.internal_executions ?? []).flatMap(execution => execution.response_items)].some(part =>
          part.kind === "context_notice" && part.context_model_call_id === context.model_call_id && part.context_anchor === context.anchor)) {
          throw new Error(t("chat.process.positionLost"));
        }
        if (anchorMessage && !page.located_message) throw new Error("指定消息缺少后端核验的原文，无法定位");
        if (toolResultId && page.located_tool_result?.item_id !== toolResultId) throw new Error("指定工具结果缺少后端核验的原调用身份");
        if (!item && !executionId && ![...page.items, ...(page.summaries ?? [])].some((turn) => turn.turn_id === anchorTurnId)) {
          throw new Error("当前会话线程中未找到指定轮次：" + anchorTurnId);
        }
        const timeline = getCurrentTimeline();
        if (decideTurnProjectionEpoch(timeline?.projectionEpoch ?? null, page.projection_epoch) !== "apply") {
          throw new Error("轮次历史版本已变化，请刷新历史后重试指定轮次");
        }
        const isOutdated = (current: SessionTurnTimeline | null) =>
          (page.source_view_revision ?? -1) < (current?.historyViewRevision ?? -1);
        if (isOutdated(timeline)) continue;

        const targetItemId = item?.item_id ?? toolResultId ?? anchorMessage?.item_id;
        const targetTurnId = page.located_item?.turn_id ?? page.located_tool_result?.turn_id ?? page.located_message?.turn_id;
        const targetExecutionId = page.located_item?.execution_id;
        let body: Awaited<ReturnType<typeof loadSessionHistory>> | undefined;
        const hasBody = targetItemId && (page.items.some(turn => turn.response_items?.some(part =>
          part.source.item_id === targetItemId && part.projection === "detail"))
          || page.internal_executions?.some(execution =>
            execution.response_items.some(part => part.source.item_id === targetItemId && part.projection === "detail")));
        if (targetItemId && (targetTurnId || targetExecutionId) && !item?.heading && !hasBody
          && page.located_item?.semantic_kind !== "user_input" && page.located_message?.role !== "user") {
          try {
            body = await loadSessionHistory(apiPort, sessionId, {
              direction: "tail", item_ids: [targetItemId],
              ...(targetTurnId ? {turn_ids: [targetTurnId]} : {execution_id: targetExecutionId}),
              source_view_id: page.source_view_id, source_view_revision: page.source_view_revision,
              include: ["internal", "text", "reasoning_detail", "reasoning_summary", "encrypted_reasoning_meta", "tool_call", "tool_result", "final_response"],
            }, workspaceId, signal, currentTimeline.threadId);
          } catch (error) {
            // 补读绑定首段快照。历史推进时，从原锚点重新核验，不单独重发旧补读。
            if (error instanceof StaleTurnCursorHttpError && attempt === 0) continue;
            throw error;
          }
        }
        signal.throwIfAborted();
        if (!isCurrentRequest()) throw new Error("定位正文返回时线程已切换");
        // 与时间线同批提交。在 React 结算并发更新后，再确认定位窗口确实应用。
        await new Promise<void>(resolve => {
          const onAbort = () => resolve();
          signal.addEventListener("abort", onAbort, { once: true });
          setState(previous => {
            if (signal.aborted || activeRequestRef.current !== controller) return previous;
            const current = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
            if (current.generation !== targetGeneration || current.threadId !== currentTimeline.threadId || isOutdated(current)
              || decideTurnProjectionEpoch(current.projectionEpoch, page.projection_epoch) !== "apply") return previous;
            const window = applyTurnHistoryPage(current, page, "around");
            return {
              ...previous,
              turnTimelinesByThreadScope: writeTurnTimelineCache(
                previous.turnTimelinesByThreadScope, sessionCacheKey, body ? applyHistoryFragment(window, body) : window,
              ),
            };
          });
          setAfterWindowCommit(() => () => {
            signal.removeEventListener("abort", onAbort);
            resolve();
          });
        });
        signal.throwIfAborted();
        if (!isCurrentRequest()) throw new Error("定位窗口提交时线程已切换");
        const committed = getCurrentTimeline();
        if (isOutdated(committed) || committed?.projectionEpoch !== page.projection_epoch) continue;
        return page.located_item ?? page.located_message ?? page.located_tool_result ?? undefined;
      }
    } catch (error) {
      // 定位调用方负责展示失败，当前历史窗口及其错误状态仍归原历史加载流程。
      releaseLoading();
      throw error;
    }
    releaseLoading();
    throw new Error(t("chat.turnNavigation.historyChanged"));
  }, [
    apiPort,
    generationRef,
    getCurrentTimeline,
    requestSignal,
    sessionCacheKey,
    sessionId,
    threadId,
    setState,
    workspaceId,
  ]);
}
