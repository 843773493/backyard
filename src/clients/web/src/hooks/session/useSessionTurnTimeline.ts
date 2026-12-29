import { useCallback, useEffect, type MutableRefObject } from "react";
import type { AppState } from "../../types/frontend";
import type { useSessionTurnHistory } from "../sessionTurnHistory/useSessionTurnHistory";
import type { SetAppState } from "../contentViewLoaderTypes";
import { hasLocalTurnText } from "../../state/messageSubmissions/projection";
import { errorMessage } from "../../utils/errorMessage";

/** getCurrentTurnTimeline 读 ref 取最新快照；currentTurnTimeline 读本次渲染的 state。 */
export function useSessionTurnTimeline(
  state: AppState,
  latestStateRef: MutableRefObject<AppState>,
  currentThreadScopeKey: string | null,
) {
  const getCurrentTurnTimeline = useCallback(() => {
    const latest = latestStateRef.current;
    if (!currentThreadScopeKey) return null;
    return latest.turnTimelinesByThreadScope.get(currentThreadScopeKey) ?? null;
  }, [currentThreadScopeKey]);
  const currentTurnTimeline = currentThreadScopeKey
    ? state.turnTimelinesByThreadScope.get(currentThreadScopeKey) ?? null
    : null;
  return { getCurrentTurnTimeline, currentTurnTimeline };
}

/** 活动 Job 读取权威 Turn metadata，终态读取完整详情；内部 Job 不生成用户 Turn。 */
export function useSessionJobTurnLoader({
  state,
  loadTurnDetails,
  latestStateRef,
  sessionCacheKey,
  setState,
}: {
  state: AppState;
  loadTurnDetails: ReturnType<typeof useSessionTurnHistory>["loadTurnDetails"];
  latestStateRef: MutableRefObject<AppState>;
  sessionCacheKey: string | null;
  setState: SetAppState;
}) {
  const activeJobId = sessionCacheKey
    ? state.activeJobIdsByThreadScope.get(sessionCacheKey) : undefined;
  const activePending = sessionCacheKey && activeJobId
    ? state.pendingConversations.get(sessionCacheKey)?.find((conversation) =>
      conversation.jobId === activeJobId,
    ) : undefined;
  const activeTurnId = activePending?.turnId;
  const timeline = sessionCacheKey
    ? state.turnTimelinesByThreadScope.get(sessionCacheKey) : undefined;
  const needsActiveTurn = Boolean(activeTurnId && timeline?.phase === "ready"
    && timeline.scopeKey === sessionCacheKey && !timeline.turnsById[activeTurnId]);
  // 模型调用的标记由原正文订阅交付；这里只补读尚未出现的根消息与附件身份。
  const readTurnId = needsActiveTurn && activePending && !hasLocalTurnText(activePending) ? activeTurnId : undefined;
  useEffect(() => {
    if (!readTurnId) return;
    let cancelled = false;
    // 读取根消息的正式附件引用，不让上传前的临时 ID 留在活动回合；不刷新整段历史。
    void loadTurnDetails([readTurnId], `active-turn:${readTurnId}:root`, false, ["metadata", "user"])
      .catch((error: unknown) => {
        if (cancelled) return;
        setState((previous) => ({
          ...previous,
          status: `加载活动 Turn 身份失败: ${errorMessage(error)}`,
        }));
      });
    return () => { cancelled = true; };
  }, [readTurnId, loadTurnDetails, sessionCacheKey, setState]);
  return useCallback(
    async (jobId: string) => {
      if (!sessionCacheKey) return;
      const state = latestStateRef.current;
      const pending = state.pendingConversations.get(sessionCacheKey)?.find((conversation) => conversation.jobId === jobId);
      const timeline = state.turnTimelinesByThreadScope.get(sessionCacheKey);
      let turnId = pending?.turnId;
      if (!turnId && timeline) {
        for (const candidateTurnId in timeline.turnsById) {
          if (!Object.prototype.hasOwnProperty.call(timeline.turnsById, candidateTurnId)) continue;
          if (timeline.turnsById[candidateTurnId].job_id === jobId) {
            turnId = timeline.turnsById[candidateTurnId].turn_id;
            break;
          }
        }
      }
      // 断线错过的 Turn 由正文订阅按历史版本和当前窗口补读。
      if (!turnId) return;
      await loadTurnDetails([turnId], `terminal-turn:${turnId}`, true);
    },
    [loadTurnDetails, latestStateRef, sessionCacheKey],
  );
}
