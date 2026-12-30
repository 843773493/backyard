import { useEffect, useLayoutEffect, useRef, type MutableRefObject } from "react";
import { HttpRequestError, isTransientNetworkError } from "../../api/http";
import { getSessionTurnBootstrap } from "../../api/session/sessionTurnHistory";
import { listThreadPendingRequests } from "../../pendingRequestsApi";
import { cloneMaps } from "../../state/appStateMaps";
import { mergeThreadSelection, replaceSessionMetadata } from "../../state/session/sessions";
import {
  syncActiveJobConversation,
  writePendingList,
  writePendingSnapshot,
} from "../../state/conversations";
import {
  applyTurnBootstrap,
  beginTurnBootstrap,
  createSessionTurnTimeline,
  failTurnTimeline,
  writeTurnTimelineCache,
  type SessionTurnTimeline,
} from "../../state/session/turnTimeline";
import type { SetAppState } from "../contentViewLoaderTypes";
import type { SessionTurnBootstrap } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";
import { timelineForScope } from "./turnLoadSupport";
import type { InitialHistoryAnchor } from "./page";

const PARTIAL_BOOTSTRAP_POLL_BASE_DELAY_MS = 250;
const PARTIAL_BOOTSTRAP_POLL_MAX_DELAY_MS = 2_000;
const TRANSIENT_BOOTSTRAP_RETRY_LIMIT = 5;

function threadRecoveryFailure(error: unknown): string | null {
  if (!(error instanceof HttpRequestError) || !error.detail || typeof error.detail !== "object") return null;
  const detail = error.detail as Record<string, unknown>;
  if (detail.owner !== "thread_recovery" || detail.code !== "thread_recovery_failed" || typeof detail.message !== "string") return null;
  return detail.message;
}

export function partialBootstrapPollDelay(attempt: number): number {
  if (!Number.isInteger(attempt) || attempt < 0) {
    throw new Error(`Turn bootstrap 轮询次数必须是非负整数，实际为 ${attempt}`);
  }
  return Math.min(
    PARTIAL_BOOTSTRAP_POLL_BASE_DELAY_MS * (2 ** Math.min(attempt, 3)),
    PARTIAL_BOOTSTRAP_POLL_MAX_DELAY_MS,
  );
}

export function useTurnBootstrap({
  initialBootstrap,
  resumeLoadedWindow,
  retainsReadingWindow,
  readInitialAnchor,
  requestSignal,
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
}: {
  initialBootstrap?: Promise<SessionTurnBootstrap>;
  resumeLoadedWindow?: boolean;
  retainsReadingWindow?: boolean;
  readInitialAnchor?: () => InitialHistoryAnchor | undefined;
  requestSignal: AbortSignal;
  confirmWindow: (signal: AbortSignal) => void;
  apiPort: number | null;
  sessionId: string | null;
  threadId?: string;
  workspaceId: string | null;
  sessionCacheKey: string | null;
  reloadNonce: number;
  reconcileOnReload?: boolean;
  manualReloadNonce: number;
  getCurrentTimeline: () => SessionTurnTimeline | null;
  generationRef: MutableRefObject<number>;
  invalidatedTurnIdsRef: MutableRefObject<Set<string>>;
  setState: SetAppState;
  loadInitialTurns: (latestTurnId?: string, readingAnchor?: InitialHistoryAnchor) => Promise<void>;
}): void {
  const bootstrapAbortRef = useRef<AbortController | null>(null);
  const lastProjectionEpochRef = useRef<number | null>(null);
  const lastScopeKeyRef = useRef<string | null>(null);
  const suspendedRef = useRef(false);
  const mountedWindowScopeRef = useRef<string | null>(null);
  const visitedScopeKeysRef = useRef(new Set<string>());
  const lastReloadNonceByScopeRef = useRef(new Map<string, number>());
  const lastManualReloadNonceByScopeRef = useRef(new Map<string, number>());
  const readers = useRef({ readInitialAnchor, getCurrentTimeline, setState, loadInitialTurns });
  readers.current = { readInitialAnchor, getCurrentTimeline, setState, loadInitialTurns };

  useLayoutEffect(() => {
    if (!retainsReadingWindow || mountedWindowScopeRef.current !== sessionCacheKey) {
      mountedWindowScopeRef.current = null;
    }
  }, [retainsReadingWindow, sessionCacheKey]);

  useEffect(() => {
    if (apiPort === null || !sessionId || !sessionCacheKey) {
      bootstrapAbortRef.current?.abort();
      suspendedRef.current = true;
      return;
    }
    bootstrapAbortRef.current?.abort();
    const controller = new AbortController();
    bootstrapAbortRef.current = controller;
    const { readInitialAnchor, getCurrentTimeline, setState, loadInitialTurns } = readers.current;
    const isNewScope = lastScopeKeyRef.current !== sessionCacheKey;
    const hasVisitedScope = visitedScopeKeysRef.current.has(sessionCacheKey);
    const previousReloadNonce = lastReloadNonceByScopeRef.current.get(sessionCacheKey);
    const previousManualReloadNonce = lastManualReloadNonceByScopeRef.current.get(
      sessionCacheKey,
    );
    const isInitialScope = lastScopeKeyRef.current === null;
    const resumed = suspendedRef.current;
    const resumingMountedWindow = resumed && mountedWindowScopeRef.current === sessionCacheKey;
    suspendedRef.current = false;
    const readingAnchor = isInitialScope || resumed ? readInitialAnchor?.() : undefined;
    const cachedTimeline = getCurrentTimeline();
    const hasReadyCachedTimeline = cachedTimeline?.scopeKey === sessionCacheKey
      && !cachedTimeline.restoredFromCache
      && (cachedTimeline.phase === "ready" || (resumingMountedWindow && cachedTimeline.phase === "bootstrapping"))
      && cachedTimeline.projectionState === "ready";
    const automaticReload = previousReloadNonce !== undefined && previousReloadNonce !== reloadNonce;
    const reloadRequested = automaticReload || (
      previousManualReloadNonce !== undefined
      && previousManualReloadNonce !== manualReloadNonce
    );
    const shouldLoadInitialHistory = !hasReadyCachedTimeline || reloadRequested;
    const reconcilingWindow = (isInitialScope || resumed) && resumeLoadedWindow && hasReadyCachedTimeline;
    const checkingCurrentWindow = reconcileOnReload && automaticReload && !isNewScope && hasReadyCachedTimeline;
    const canReuseCachedTimeline = isNewScope
      && !isInitialScope
      && !reconcilingWindow
      && hasReadyCachedTimeline
      && !reloadRequested;
    lastReloadNonceByScopeRef.current.set(sessionCacheKey, reloadNonce);
    lastManualReloadNonceByScopeRef.current.set(sessionCacheKey, manualReloadNonce);
    if (isNewScope) {
      invalidatedTurnIdsRef.current.clear();
      lastProjectionEpochRef.current = canReuseCachedTimeline
        ? cachedTimeline?.projectionEpoch ?? null
        : null;
      lastScopeKeyRef.current = sessionCacheKey;
    }
    visitedScopeKeysRef.current.add(sessionCacheKey);
    const targetGeneration = generationRef.current + 1;
    generationRef.current = targetGeneration;
    let pollTimer: ReturnType<typeof globalThis.setTimeout> | null = null;
    let initialHistoryIdentity: string | null = null;
    let initialHistoryLoad: Promise<void> | undefined;
    let pendingSnapshotIdentity: string | null = null;

    setState((previous) => {
      // 显式刷新/重载必须丢弃旧的上下文窗口。旧窗口中的 Turn 可能已经
      // 不属于当前 context view，继续拿它们请求详情会被后端正确拒绝为 409。
      // 已成功加载过的会话切换时直接复用完整 timeline；事件流会从缓存
      // 的 event cursor 增量追赶，bootstrap 只用于首次进入和需要校准的场景。
      if (canReuseCachedTimeline) {
        const timeline = timelineForScope(
          previous.turnTimelinesByThreadScope,
          sessionCacheKey,
        );
        return {
          ...previous,
          turnTimelinesByThreadScope: writeTurnTimelineCache(
            previous.turnTimelinesByThreadScope,
            sessionCacheKey,
            {
              ...timeline,
              generation: targetGeneration,
              loadingBefore: false,
              loadingAfter: false,
              loadingDetailIds: [],
              error: null,
            },
          ),
          status: "已从本地缓存恢复会话",
        };
      }
      const previousTimeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
      const timeline = shouldLoadInitialHistory && !cachedTimeline?.restoredFromCache && !checkingCurrentWindow
        // 清空历史窗口时保留已确认的 owner 与 epoch，供 bootstrap 识别真实回退。
        ? { ...createSessionTurnTimeline(sessionCacheKey),
            threadId: previousTimeline.threadId, projectionEpoch: previousTimeline.projectionEpoch }
        : isNewScope && !hasVisitedScope && !reconcilingWindow && !cachedTimeline?.restoredFromCache
          ? createSessionTurnTimeline(sessionCacheKey)
          : previousTimeline;
      return {
        ...previous,
        turnTimelinesByThreadScope: writeTurnTimelineCache(
          previous.turnTimelinesByThreadScope,
          sessionCacheKey,
          beginTurnBootstrap(timeline, targetGeneration, threadId),
        ),
        status: timeline.orderedTurnIds.length > 0 || timeline.internalExecutions.length > 0
          ? "已显示 Turn 缓存，正在校准最新状态"
          : "正在加载最新 Turn",
      };
    });

    const requestBootstrap = async (pollAttempt: number, suppliedBootstrap?: Promise<SessionTurnBootstrap>): Promise<void> => {
      try {
        const bootstrap = await (suppliedBootstrap ?? getSessionTurnBootstrap(
          apiPort,
          sessionId,
          workspaceId,
          controller.signal,
          threadId,
        ));
        if (controller.signal.aborted || generationRef.current !== targetGeneration) return;
        if (bootstrap.session.session_id !== sessionId || (threadId !== undefined && bootstrap.thread_id !== threadId)) {
          throw new Error("Turn bootstrap 的 Session／Thread 归属与请求不一致");
        }
        const projectionState = bootstrap.projection_state ?? "ready";
        const reuseWindow = (reconcilingWindow || checkingCurrentWindow)
          && projectionState === "ready"
          && (!readingAnchor || resumingMountedWindow || Boolean(readingAnchor.anchor_turn_id && !readingAnchor.anchor_context
            && cachedTimeline.turnsById[readingAnchor.anchor_turn_id]
            && !cachedTimeline.turnsById[readingAnchor.anchor_turn_id].bodyEvicted))
          && cachedTimeline.projectionEpoch === bootstrap.projection_epoch
          && (bootstrap.latest_turn
            ? cachedTimeline.historyViewRevision === bootstrap.latest_turn.source_view_revision
            : cachedTimeline.historyViewRevision === null && cachedTimeline.eventCursor === (bootstrap.event_cursor ?? null));
        if (!reuseWindow && mountedWindowScopeRef.current === sessionCacheKey) mountedWindowScopeRef.current = null;
        if (
          lastProjectionEpochRef.current !== null
          && lastProjectionEpochRef.current !== bootstrap.projection_epoch
        ) {
          invalidatedTurnIdsRef.current.clear();
        }
        lastProjectionEpochRef.current = bootstrap.projection_epoch;
        const activeJobCount = bootstrap.active_job_count
          ?? bootstrap.active_jobs?.length
          ?? 0;
        const activeJobId = bootstrap.active_job_id ?? null;
        setState((previous) => {
          if (
            controller.signal.aborted || previous.currentSession?.session_id !== sessionId
            || (workspaceId && previous.currentSessionWorkspaceId !== workspaceId)
          ) {
            return previous;
          }
          const sessionState = replaceSessionMetadata(previous, bootstrap.session, workspaceId);
          let next = cloneMaps(sessionState);
          const selection = bootstrap.thread_selection;
          if (selection?.session_id === sessionId && selection.thread_id === bootstrap.thread_id) {
            next.threadSelection = mergeThreadSelection(next.threadSelection, selection);
          }
          const currentTimeline = timelineForScope(next.turnTimelinesByThreadScope, sessionCacheKey);
          const timeline = checkingCurrentWindow && !reuseWindow
            ? { ...createSessionTurnTimeline(sessionCacheKey, targetGeneration),
                threadId: currentTimeline.threadId, projectionEpoch: currentTimeline.projectionEpoch }
            : currentTimeline;
          if (timeline.projectionEpoch !== null && bootstrap.projection_epoch > timeline.projectionEpoch) {
            // 当前 view 变更后，旧终态不能再从实时覆盖层补进时间线。
            // 当前最新 Turn 与仍待处理的消息继续由各自的权威快照接管。
            const pending = next.pendingConversations.get(sessionCacheKey) ?? [];
            writePendingList(next.pendingConversations, sessionId, pending.filter(conversation =>
              conversation.threadId !== bootstrap.thread_id || conversation.pending || !conversation.jobId
              || conversation.jobId === bootstrap.latest_turn?.job_id
            ), sessionCacheKey);
          }
          next.turnTimelinesByThreadScope = writeTurnTimelineCache(
            next.turnTimelinesByThreadScope,
            sessionCacheKey,
            // 版本相同的历史窗口可能停在较早的位置，不把最新摘要插入窗口中间。
            applyTurnBootstrap(timeline, targetGeneration, bootstrap, reuseWindow || Boolean(reconcilingWindow && cachedTimeline.hasAfter)),
          );
          if (activeJobId) {
            next.activeJobIdsByThreadScope.set(sessionCacheKey, activeJobId);
            syncActiveJobConversation(
              next.pendingConversations,
              sessionId,
              activeJobId,
              sessionCacheKey,
              Object.values(timelineForScope(next.turnTimelinesByThreadScope, sessionCacheKey).turnsById)
                .find((turn) => turn.job_id === activeJobId) ?? null,
              bootstrap.thread_id,
            );
          } else {
            next.activeJobIdsByThreadScope.delete(sessionCacheKey);
            // bootstrap 不带队列水位；空队列必须由后续权威 pending 读取确认。
            if (activeJobCount > 0) {
              syncActiveJobConversation(
                next.pendingConversations,
                sessionId,
                null,
                sessionCacheKey,
                null,
                bootstrap.thread_id,
              );
            }
          }
          next.status = projectionState === "partial"
            ? "最新 Turn 已加载，旧历史正在迁移"
            : "最新 Turn 已加载";
          return next;
        });
        const nextPendingIdentity = [
          bootstrap.active_job_id ?? "none",
          activeJobCount,
          ...(bootstrap.active_jobs ?? []).map(
            (job) => `${job.job_id}:${job.updated_at}`,
          ),
        ].join(":");
        if (nextPendingIdentity !== pendingSnapshotIdentity) {
          pendingSnapshotIdentity = nextPendingIdentity;
          void listThreadPendingRequests(
            apiPort,
            sessionId,
            workspaceId,
            controller.signal,
            threadId,
          ).then((snapshot) => {
            if (
              controller.signal.aborted
              || generationRef.current !== targetGeneration
            ) {
              return;
            }
            setState((previous) => {
              if (
                previous.currentSession?.session_id !== sessionId
                || (
                  workspaceId
                  && previous.currentSessionWorkspaceId !== workspaceId
                )
              ) {
                return previous;
              }
              const next = cloneMaps(previous);
              writePendingSnapshot(
                next.pendingConversations,
                next.activeJobIdsByThreadScope,
                snapshot,
                sessionCacheKey,
                next.pendingQueueVersions,
              );
              return next;
            });
          }).catch((error: unknown) => {
            if (controller.signal.aborted) return;
            const message = isTransientNetworkError(error)
              ? "本地服务连接暂时变化，已保留当前队列并自动重试"
              : errorMessage(error);
            setState((previous) => ({
              ...previous,
              status: `加载待处理消息失败: ${message}`,
            }));
          });
        }
        if (
          (shouldLoadInitialHistory || reconcilingWindow) && !reuseWindow
          && (
            !bootstrap.latest_turn
            || !invalidatedTurnIdsRef.current.has(bootstrap.latest_turn.turn_id)
          )
        ) {
          const initialHistoryRequestIdentity = bootstrap.latest_turn
            ? [
                bootstrap.projection_epoch,
                "turn",
                bootstrap.latest_turn.turn_id,
                bootstrap.latest_turn.revision,
              ].join(":")
            : [bootstrap.projection_epoch, "tail"].join(":");
          if (initialHistoryRequestIdentity !== initialHistoryIdentity) {
            initialHistoryIdentity = initialHistoryRequestIdentity;
            const cachedAnchor = reconcilingWindow && cachedTimeline.hasAfter
              ? cachedTimeline.bodyWindowTurnIds?.[0] ?? cachedTimeline.orderedTurnIds[0] : undefined;
            initialHistoryLoad = loadInitialTurns(bootstrap.latest_turn?.turn_id,
              readingAnchor ?? (cachedAnchor ? { anchor_turn_id: cachedAnchor } : undefined),
            ).catch((error: unknown) => {
              if (controller.signal.aborted || generationRef.current !== targetGeneration) {
                return;
              }
              const message = isTransientNetworkError(error)
                ? "本地服务连接暂时变化，历史内容已保留并自动重试"
                : errorMessage(error);
              setState((previous) => ({
                ...previous,
                status: `加载 Turn 历史失败: ${message}`,
              }));
            });
          }
        }
        if (projectionState === "ready") {
          await initialHistoryLoad;
          if (!controller.signal.aborted && generationRef.current === targetGeneration) {
            if (retainsReadingWindow) mountedWindowScopeRef.current = sessionCacheKey;
            confirmWindow(requestSignal);
          }
        }
        if (projectionState === "partial") {
          pollTimer = globalThis.setTimeout(() => {
            pollTimer = null;
            void requestBootstrap(pollAttempt + 1);
          }, partialBootstrapPollDelay(pollAttempt));
        }
      } catch (error: unknown) {
        if (controller.signal.aborted || generationRef.current !== targetGeneration) return;
        if (isTransientNetworkError(error) && pollAttempt < TRANSIENT_BOOTSTRAP_RETRY_LIMIT) {
          pollTimer = globalThis.setTimeout(() => {
            pollTimer = null;
            void requestBootstrap(pollAttempt + 1);
          }, partialBootstrapPollDelay(pollAttempt));
          setState((previous) => ({
            ...previous,
            status: "会话连接暂时变化，正在有限重试并保留当前内容",
          }));
          return;
        }
        const message = errorMessage(error);
        const recoveryFailure = threadRecoveryFailure(error);
        setState((previous) => {
          const timeline = timelineForScope(previous.turnTimelinesByThreadScope, sessionCacheKey);
          if (timeline.generation !== targetGeneration) return previous;
          const unavailable = (reconcilingWindow || checkingCurrentWindow)
            && error instanceof HttpRequestError && (error.status === 404 || error.status === 410);
          const hasVisibleContent = !unavailable && (timeline.orderedTurnIds.length > 0
            || timeline.internalExecutions.length > 0);
          const nextTimeline = hasVisibleContent
            ? {
                ...timeline,
                loadingBefore: false,
                loadingAfter: false,
                error: recoveryFailure ? null : timeline.restoredFromCache || reconcilingWindow || checkingCurrentWindow ? message : null,
                recoveryError: recoveryFailure ?? timeline.recoveryError,
              }
            : {
                ...failTurnTimeline(
                  unavailable ? createSessionTurnTimeline(sessionCacheKey, targetGeneration) : timeline,
                  targetGeneration,
                  isTransientNetworkError(error)
                    ? "会话服务暂时不可用，请稍后重试"
                    : message,
                ),
                recoveryError: recoveryFailure ?? timeline.recoveryError,
              };
          return {
            ...previous,
            turnTimelinesByThreadScope: writeTurnTimelineCache(
              previous.turnTimelinesByThreadScope,
              sessionCacheKey,
              nextTimeline,
            ),
            status: isTransientNetworkError(error)
              ? "会话连接暂时不可用，已保留当前内容，请稍后重试"
              : `加载 Turn 历史失败: ${message}`,
          };
        });
      }
    };

    if (canReuseCachedTimeline) {
      confirmWindow(requestSignal);
      return () => {
        if (pollTimer !== null) globalThis.clearTimeout(pollTimer);
        controller.abort();
      };
    }
    // 宿主已有的同次权威响应只用于首次挂载；刷新和 partial 轮询仍读取后端。
    void requestBootstrap(0, isInitialScope ? initialBootstrap : undefined);
    return () => {
      if (pollTimer !== null) globalThis.clearTimeout(pollTimer);
      controller.abort();
    };
  }, [
    apiPort,
    confirmWindow,
    requestSignal,
    initialBootstrap,
    generationRef,
    invalidatedTurnIdsRef,
    manualReloadNonce,
    resumeLoadedWindow,
    retainsReadingWindow,
    reloadNonce,
    reconcileOnReload,
    sessionCacheKey,
    sessionId,
    threadId,
    workspaceId,
  ]);
}
