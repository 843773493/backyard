import { useEffect, useMemo, useRef } from "react";
import { observeThreadExecution } from "../../api/jobs";
import type { AppState } from "../../types/frontend";
import { listThreadPendingRequests } from "../../pendingRequestsApi";
import { writePendingSnapshot } from "../../state/conversations";
import { localTurnInput } from "../../state/messageSubmissions/projection";
import { cloneMaps } from "../../state/appStateMaps";
import { observationFailure } from "../../api/stream/realtime";
import { threadSyncReporter } from "../../state/threadStatus";
import type { SetAppState } from "../contentViewLoaderTypes";

/** bootstrap 的一次性读取与持续观察分开确认；重读只影响本次队列查询。 */
export function pendingSnapshotReader(apiPort: number, workspaceId: string | null, sessionId: string,
  threadId: string | undefined, scope: string, signal: AbortSignal, setState: SetAppState) {
  const report = threadSyncReporter(setState, signal, "queue");
  let version = 0;
  return async function read() {
    if (signal.aborted) return;
    const request = ++version;
    try {
      const snapshot = await listThreadPendingRequests(apiPort, sessionId, workspaceId, signal, threadId);
      if (signal.aborted || request !== version) return;
      report();
      setState(previous => {
        if (signal.aborted || request !== version || previous.currentSession?.session_id !== sessionId
          || workspaceId && previous.currentSessionWorkspaceId !== workspaceId) return previous;
        const next = cloneMaps(previous);
        writePendingSnapshot(next.pendingConversations, next.activeJobIdsByThreadScope, snapshot, scope, next.pendingQueueVersions);
        return next;
      });
    } catch (error) {
      if (signal.aborted || request !== version) return;
      const issue = observationFailure(error, () => {
        if (!signal.aborted && request === version) {
          report({ ...issue, retry: undefined, recovering: true });
          void read();
        }
      });
      report(issue);
    }
  };
}

export function useSessionExecutionSnapshot({ active, apiPort, currentSessionId, currentThreadId,
  currentThreadScopeKey, currentWorkspaceId, setState, readState, refreshTurnInputs }: {
  active: boolean; apiPort: number; currentSessionId: string | null; currentThreadId: string | null;
  currentThreadScopeKey: string | null; currentWorkspaceId: string | null; setState: SetAppState;
  readState: () => AppState;
  refreshTurnInputs: (turnId: string) => Promise<void>;
}) {
  const owner = useMemo(() => ({}), [apiPort, currentSessionId, currentThreadId, currentWorkspaceId, currentThreadScopeKey, active]);
  const ownerRef = useRef(owner); ownerRef.current = owner;
  useEffect(() => {
    if (!active || !currentSessionId || !currentThreadId || !currentWorkspaceId || !currentThreadScopeKey) return;
    const controller = new AbortController();
    let reconnecting = false;
    let activeExecutionId: string | null = null;
    let activeTurnId: string | undefined;
    let pendingRevision = -1;
    let steeringIds = new Set<string>();
    const report = threadSyncReporter(setState, controller.signal, "execution");
    const inputs = threadSyncReporter(setState, controller.signal, "inputs");
    const refreshInputs = (turnId: string) => {
      const turn = readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)?.turnsById[turnId];
      if (!turn?.bodyEvicted && !controller.signal.aborted) void refreshTurnInputs(turnId).then(() => inputs(), error => {
        const issue = observationFailure(error, () => {
          if (readState().threadSyncIssues.inputs === issue) refreshInputs(turnId);
        });
        inputs(issue);
      });
    };
    void observeThreadExecution(apiPort, currentWorkspaceId, currentSessionId, currentThreadId, {
      failure: report,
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
        setState(previous => {
          if (controller.signal.aborted || ownerRef.current !== owner) return previous;
          const next = cloneMaps(previous);
          writePendingSnapshot(next.pendingConversations, next.activeJobIdsByThreadScope, snapshot, currentThreadScopeKey, next.pendingQueueVersions);
          return next;
        });
      },
    }, controller.signal).catch(error => {
      report(observationFailure(error));
    });
    return () => controller.abort();
  }, [active, apiPort, currentSessionId, currentThreadId, currentWorkspaceId, currentThreadScopeKey, owner, setState, readState, refreshTurnInputs]);
}
