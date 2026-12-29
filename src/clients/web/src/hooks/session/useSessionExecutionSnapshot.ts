import { useCallback, useEffect, useMemo, useRef } from "react";
import { createSnapshotReadCoordinator, SnapshotReadSupersededError } from "../../../../shared/core/syncState";
import { observeThreadExecution } from "../../api/jobs";
import type { AppState } from "../../types/frontend";
import { listThreadPendingRequests } from "../../pendingRequestsApi";
import { writePendingSnapshot } from "../../state/conversations";
import { localTurnInput } from "../../state/messageSubmissions/projection";
import { cloneMaps } from "../../state/appStateMaps";
import { errorMessage } from "../../utils/errorMessage";
import type { SetAppState } from "../contentViewLoaderTypes";

/** 执行队列的确认独立于 Goal；只在初始化、可见性恢复和原事件流恢复时读取。 */
export function useSessionExecutionSnapshot({ active, apiPort, currentSessionId, currentThreadId,
  currentThreadScopeKey, currentWorkspaceId, setState, readState, refreshTurnInputs }: {
  active: boolean; apiPort: number; currentSessionId: string | null; currentThreadId: string | null;
  currentThreadScopeKey: string | null; currentWorkspaceId: string | null; setState: SetAppState;
  readState: () => AppState;
  refreshTurnInputs: (turnId: string) => Promise<void>;
}) {
  const reads = useRef(createSnapshotReadCoordinator());
  const owner = useMemo(() => ({}), [apiPort, currentSessionId, currentThreadId, currentWorkspaceId, currentThreadScopeKey]);
  const ownerRef = useRef(owner); ownerRef.current = owner;
  const activeRef = useRef(active); activeRef.current = active;
  const currentThreadIdRef = useRef(currentThreadId); currentThreadIdRef.current = currentThreadId;
  const currentThreadScopeKeyRef = useRef(currentThreadScopeKey); currentThreadScopeKeyRef.current = currentThreadScopeKey;
  const confirmExecutionSnapshot = useCallback(async () => {
    if (!activeRef.current || ownerRef.current !== owner || !currentSessionId || !currentThreadId || !currentWorkspaceId || !currentThreadScopeKey) return;
    const target = { sessionId: currentSessionId, threadId: currentThreadId, workspaceId: currentWorkspaceId,
      cacheKey: currentThreadScopeKey };
    const executionKey = `${apiPort}:${target.workspaceId}:${target.sessionId}:${target.threadId}`;
    try {
      const { snapshot, signal } = await reads.current.read(executionKey, async (signal) => ({
        snapshot: await listThreadPendingRequests(apiPort, target.sessionId, target.workspaceId, signal, target.threadId), signal,
      }));
      setState((previous) => {
        if (signal.aborted || ownerRef.current !== owner || !activeRef.current || previous.currentSession?.session_id !== target.sessionId
          || previous.currentSessionWorkspaceId !== target.workspaceId
          || currentThreadIdRef.current !== target.threadId
          || currentThreadScopeKeyRef.current !== target.cacheKey) return previous;
        const next = cloneMaps(previous);
        writePendingSnapshot(
          next.pendingConversations, next.activeJobIdsByThreadScope, snapshot,
          target.cacheKey, next.pendingQueueVersions,
        );
        next.sessionExecutionSyncError = null;
        return next;
      });
    } catch (error) {
      if (error instanceof SnapshotReadSupersededError) return;
      setState((previous) => ownerRef.current !== owner || !activeRef.current || previous.currentSession?.session_id !== target.sessionId
        || previous.currentSessionWorkspaceId !== target.workspaceId
        || currentThreadIdRef.current !== target.threadId
        || currentThreadScopeKeyRef.current !== target.cacheKey
        ? previous : { ...previous, sessionExecutionSyncError: errorMessage(error) });
    }
  }, [apiPort, currentThreadScopeKey, currentSessionId, currentThreadId, currentWorkspaceId, owner, setState]);

  useEffect(() => {
    if (!active || !currentSessionId || !currentThreadId || !currentWorkspaceId || !currentThreadScopeKey) return;
    const controller = new AbortController();
    let reconnecting = false;
    let activeExecutionId: string | null = null;
    let activeTurnId: string | undefined;
    let pendingRevision = -1;
    let steeringIds = new Set<string>();
    const reportError = (error: unknown) => {
      if (!controller.signal.aborted && ownerRef.current === owner)
        setState(previous => ({ ...previous, sessionExecutionSyncError: errorMessage(error) }));
    };
    const refreshInputs = (turnId: string) => {
      const turn = readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)?.turnsById[turnId];
      if (!turn?.bodyEvicted) void refreshTurnInputs(turnId).catch(reportError);
    };
    void observeThreadExecution(apiPort, currentWorkspaceId, currentSessionId, currentThreadId, {
      control: snapshot => {
        if (controller.signal.aborted || ownerRef.current !== owner) return;
        const nextTurnId = snapshot.turn_id, nextExecutionId = snapshot.execution_id;
        activeTurnId = nextTurnId;
        if (!nextExecutionId) activeExecutionId = null;
        if (snapshot.job_id && nextTurnId && nextExecutionId && activeExecutionId !== nextExecutionId) {
          activeExecutionId = nextExecutionId;
          const jobId = snapshot.job_id;
          // 已确认的本机输入可沿用发送时的预览。重新订阅仍需补齐断线期间的引导。
          const local = !reconnecting && localTurnInput(
            readState().pendingConversations.get(currentThreadScopeKey) ?? [], snapshot.composer_operation_id,
            currentSessionId, currentThreadId, nextTurnId, jobId, nextExecutionId,
          );
          reconnecting = false;
          setState(previous => {
            if (controller.signal.aborted || ownerRef.current !== owner) return previous;
            const next = cloneMaps(previous);
            const pending = next.pendingConversations.get(currentThreadScopeKey) ?? [];
            const row = pending.find(item => item.jobId === jobId) ?? localTurnInput(
              pending, snapshot.composer_operation_id, currentSessionId, currentThreadId, nextTurnId, jobId, nextExecutionId,
            );
            next.activeJobIdsByThreadScope.set(currentThreadScopeKey, jobId);
            next.pendingConversations.set(currentThreadScopeKey, [...pending.filter(item => item !== row && item.turnId !== nextTurnId && item.jobId !== jobId), {
              sessionId: currentSessionId, threadId: currentThreadId,
              displayMode: "live", userMessage: null, assistantMessages: [], events: [], source: "pending",
              ...row, conversationId: nextTurnId, turnId: nextTurnId, jobId, executionId: nextExecutionId, status: "running",
              queueOperationId: snapshot.composer_operation_id ?? row?.queueOperationId,
              activeJobOverlay: true, pending: true, pendingPosition: undefined,
            }]);
            return next;
          });
          if (!local || local.activeJobOverlay) refreshInputs(nextTurnId);
        }
      },
      disconnected: () => { activeExecutionId = null; reconnecting = true; },
      pending: snapshot => {
        const revision = snapshot.thread_revision ?? snapshot.snapshot_version ?? 0;
        if (controller.signal.aborted || ownerRef.current !== owner || revision < pendingRevision) return;
        const nextSteeringIds = new Set((snapshot.requests ?? []).filter(item => item.pending_steering).map(item => item.message_id));
        // 待采用输入离开列表后，从实际 Turn 读取已封存的消息身份。
        if (activeTurnId && revision > pendingRevision && [...steeringIds].some(id => !nextSteeringIds.has(id))) {
          refreshInputs(activeTurnId);
        }
        steeringIds = nextSteeringIds;
        pendingRevision = revision;
        reads.current.dispose();
        setState(previous => {
          if (controller.signal.aborted || ownerRef.current !== owner || !activeRef.current) return previous;
          const next = cloneMaps(previous);
          writePendingSnapshot(next.pendingConversations, next.activeJobIdsByThreadScope, snapshot, currentThreadScopeKey, next.pendingQueueVersions);
          next.sessionExecutionSyncError = null;
          return next;
        });
      },
    }, controller.signal).catch(error => {
      if (!controller.signal.aborted && ownerRef.current === owner)
        setState(previous => ({ ...previous, sessionExecutionSyncError: errorMessage(error) }));
    });
    return () => {
      controller.abort();
      reads.current.dispose();
    };
  }, [active, apiPort, currentSessionId, currentThreadId, currentWorkspaceId, currentThreadScopeKey, owner, setState, readState, refreshTurnInputs]);
  return { confirmExecutionSnapshot };
}
