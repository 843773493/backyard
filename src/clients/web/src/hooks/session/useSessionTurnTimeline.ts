import { useCallback, useEffect, type MutableRefObject } from "react";
import type { AppState } from "../../types/frontend";
import type { useSessionTurnHistory } from "../sessionTurnHistory/useSessionTurnHistory";
import type { SetAppState } from "../contentViewLoaderTypes";
import { errorMessage } from "../../utils/errorMessage";

/** getCurrentTurnTimeline 读 ref 取最新快照；currentTurnTimeline 读本次渲染的 state。 */
export function useSessionTurnTimeline(
  state: AppState,
  latestStateRef: MutableRefObject<AppState>,
  currentSessionCacheKey: string | null,
) {
  const getCurrentTurnTimeline = useCallback(() => {
    const latest = latestStateRef.current;
    if (!currentSessionCacheKey) return null;
    return latest.turnTimelinesBySession.get(currentSessionCacheKey) ?? null;
  }, [currentSessionCacheKey]);
  const currentTurnTimeline = currentSessionCacheKey
    ? state.turnTimelinesBySession.get(currentSessionCacheKey) ?? null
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
    ? state.activeJobIdsBySession.get(sessionCacheKey) : undefined;
  const activePending = sessionCacheKey && activeJobId
    ? state.pendingConversations.get(sessionCacheKey)?.find((conversation) =>
      conversation.jobId === activeJobId,
    ) : undefined;
  const activeTurnId = activePending?.turnId;
  const timeline = sessionCacheKey
    ? state.turnTimelinesBySession.get(sessionCacheKey) : undefined;
  const needsActiveTurn = Boolean(activeTurnId && timeline?.phase === "ready"
    && timeline.scopeKey === sessionCacheKey && !timeline.turnsById[activeTurnId]);
  // model.started 在派发登记提交后发布；快照也携带当前调用，不等待首个输出。
  const activeModelCallId = [...(state.messageStreamsByTurnStream?.values() ?? [])]
    .find(stream => stream.sessionCacheKey === sessionCacheKey && stream.turnId === activeTurnId
      && stream.threadId === timeline?.threadId)?.currentModelCallId;
  const activeReadIdentity = activeTurnId && (needsActiveTurn || activeModelCallId)
    ? `active-turn:${activeTurnId}:${activeModelCallId ?? "root"}` : null;
  useEffect(() => {
    if (!activeReadIdentity || !activeTurnId) return;
    let cancelled = false;
    // 读取根消息的正式附件引用，不让上传前的临时 ID 留在活动回合；不刷新整段历史。
    void loadTurnDetails([activeTurnId], activeReadIdentity, false, ["metadata", "user"])
      .catch((error: unknown) => {
        if (cancelled) return;
        setState((previous) => ({
          ...previous,
          status: `加载活动 Turn 身份失败: ${errorMessage(error)}`,
        }));
      });
    return () => { cancelled = true; };
  }, [activeTurnId, activeReadIdentity, loadTurnDetails, sessionCacheKey, setState]);
  return useCallback(
    async (jobId: string) => {
      if (!sessionCacheKey) return;
      const state = latestStateRef.current;
      const pending = state.pendingConversations.get(sessionCacheKey)?.find((conversation) => conversation.jobId === jobId);
      const timeline = state.turnTimelinesBySession.get(sessionCacheKey);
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
