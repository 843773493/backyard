import { useCallback, useEffect, useMemo, useRef } from "react";
import { createSnapshotReadCoordinator, SnapshotReadSupersededError } from "../../../../shared/core/syncState";
import { observeThreadExecution } from "../../api/jobs";
import { queryExecutionSteer } from "../../api/session/sessionMessages";
import type { ExecutionSteerReceiptDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import type { AppState } from "../../types/frontend";
import type { PendingRequestList, ThreadExecutionControlDTO } from "../../types/backend";
import { listThreadPendingRequests } from "../../pendingRequestsApi";
import { writePendingSnapshot } from "../../state/conversations";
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
  const observed = useRef<{ owner: typeof owner; control?: ThreadExecutionControlDTO; pending?: PendingRequestList }>();
  const isConfirmedIdle = useCallback(() => {
    const current = observed.current;
    return activeRef.current && current?.owner === owner && current.control?.state === "idle"
      && !current.control.advancement_paused && current.pending !== undefined
      && !current.pending.active_job_id && !current.pending.requests?.length;
  }, [owner]);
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
    const current: NonNullable<typeof observed.current> = { owner };
    observed.current = current;
    const inputOwner = { workspaceKey: currentWorkspaceId, sessionId: currentSessionId, threadId: currentThreadId };
    let snapshotRevision = -1;
    let activeExecutionId: string | null = null;
    let activeTurnId: string | undefined;
    let pendingSteers = new Map<string, ExecutionSteerReceiptDTO>();
    for (const turn of Object.values(readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)?.turnsById ?? {})) {
      for (const input of turn.user_messages ?? []) {
        if (input.steer?.status === "pending") pendingSteers.set(input.steer.operation_id, input.steer);
      }
    }
    const reportError = (error: unknown) => {
      if (!controller.signal.aborted && ownerRef.current === owner)
        setState(previous => ({ ...previous, sessionExecutionSyncError: errorMessage(error) }));
    };
    let inputsRead: { turnId: string; revision: number; promise: Promise<void> } | undefined;
    const refreshInputs = async (turnId: string, revision: number, received = false) => {
      const turn = readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)?.turnsById[turnId];
      // 已接收回执可先于活动 Turn 的首次读回；离开窗口的历史仍按需加载。
      if (turn?.bodyEvicted || (!turn && (!received || turnId !== activeTurnId))) return;
      if (inputsRead?.turnId === turnId && inputsRead.revision >= revision) return inputsRead.promise;
      const promise = refreshTurnInputs(turnId).catch(error => {
        if (inputsRead?.promise === promise) inputsRead = undefined;
        reportError(error);
      });
      inputsRead = { turnId, revision, promise };
      await promise;
    };
    const receiveSteer = async (receipt: ExecutionSteerReceiptDTO) => {
      if (controller.signal.aborted || ownerRef.current !== owner) return;
      const input = readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)
        ?.turnsById[receipt.turn_id]?.user_messages?.find(item => item.message_id === receipt.message_id);
      const known = input?.steer ?? pendingSteers.get(receipt.operation_id);
      if (known && known.revision > receipt.revision) {
        if (known.status !== "pending") pendingSteers.delete(receipt.operation_id);
        return;
      }
      if (receipt.status === "pending") pendingSteers.set(receipt.operation_id, receipt);
      else pendingSteers.delete(receipt.operation_id);
      if (input?.steer && input.steer.revision >= receipt.revision) return;
      if (!input) await refreshInputs(receipt.turn_id, receipt.revision, true);
      setState(previous => {
        if (controller.signal.aborted || ownerRef.current !== owner) return previous;
        const current = previous.turnTimelinesByThreadScope?.get(currentThreadScopeKey);
        const turn = current?.turnsById[receipt.turn_id];
        if (!current || !turn || turn.bodyEvicted) return previous;
        const users = turn.user_messages?.map(item => item.message_id === receipt.message_id
          && (!item.steer || item.steer.revision < receipt.revision) ? { ...item, steer: receipt } : item);
        return { ...previous, turnTimelinesByThreadScope: new Map(previous.turnTimelinesByThreadScope)
          .set(currentThreadScopeKey, { ...current, turnsById: { ...current.turnsById,
            [turn.turn_id]: { ...turn, user_messages: users } as typeof turn } }) };
      });
    };
    const reconcileSteer = async (item: ExecutionSteerReceiptDTO) => {
      try {
        const receipt = await queryExecutionSteer(apiPort, inputOwner, item.execution_id, item.operation_id, controller.signal);
        if (!receipt) throw new Error(`已知补充操作不存在: ${item.operation_id}`);
        await receiveSteer(receipt);
      } catch (error) { reportError(error); }
    };
    void observeThreadExecution(apiPort, currentWorkspaceId, currentSessionId, currentThreadId, {
      disconnected: () => {
        current.control = undefined;
        current.pending = undefined;
      },
      control: snapshot => {
        if (snapshot.steer_revision === undefined || snapshot.steer_revision < snapshotRevision) return;
        if (controller.signal.aborted || ownerRef.current !== owner) return;
        current.control = snapshot;
        const nextTurnId = snapshot.turn_id, nextExecutionId = snapshot.execution_id;
        const changed = snapshot.steer_revision > snapshotRevision;
        snapshotRevision = snapshot.steer_revision;
        activeTurnId = snapshot.turn_id;
        if (snapshot.job_id && nextTurnId && nextExecutionId && activeExecutionId !== nextExecutionId) {
          activeExecutionId = nextExecutionId;
          const jobId = snapshot.job_id;
          setState(previous => {
            if (controller.signal.aborted || ownerRef.current !== owner) return previous;
            const next = cloneMaps(previous);
            const pending = next.pendingConversations.get(currentThreadScopeKey) ?? [];
            const row = pending.find(item => item.jobId === jobId);
            next.activeJobIdsByThreadScope.set(currentThreadScopeKey, jobId);
            next.pendingConversations.set(currentThreadScopeKey, [...pending.filter(item => item.turnId !== nextTurnId && item.jobId !== jobId), {
              conversationId: nextTurnId, sessionId: currentSessionId, threadId: currentThreadId,
              displayMode: "live", userMessage: null, assistantMessages: [], events: [], source: "pending",
              ...row, turnId: nextTurnId, jobId, executionId: nextExecutionId, status: "running",
              queueOperationId: snapshot.composer_operation_id ?? row?.queueOperationId,
              activeJobOverlay: true, pending: true, pendingPosition: undefined,
            }]);
            return next;
          });
          void refreshInputs(nextTurnId, snapshotRevision);
        } else if (changed && nextTurnId) {
          // 队列版本也会在普通执行结束时推进。终态历史已沿原 Turn 结算，
          // 这里仅补读活动 Turn 内可能错过的补充输入。
          void refreshInputs(nextTurnId, snapshotRevision);
        }
        const previous = pendingSteers;
        pendingSteers = new Map(snapshot.pending_steers.map(item => [item.operation_id, item]));
        for (const item of previous.values()) {
          const known = readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)?.turnsById[item.turn_id]
            ?.user_messages?.find(input => input.message_id === item.message_id)?.steer;
          if (known && known.revision >= item.revision && known.status !== "pending") continue;
          if (pendingSteers.has(item.operation_id)) continue;
          if (item.revision > snapshotRevision) pendingSteers.set(item.operation_id, item);
          else void reconcileSteer(item);
        }
        for (const item of snapshot.pending_steers) void receiveSteer(item);
      },
      steer: receipt => {
        const known = readState().turnTimelinesByThreadScope?.get(currentThreadScopeKey)?.turnsById[receipt.turn_id]
          ?.user_messages?.find(input => input.message_id === receipt.message_id)?.steer;
        if (receipt.status === "pending" && (!known || known.revision < receipt.revision)
          && receipt.revision <= snapshotRevision && !pendingSteers.has(receipt.operation_id))
          void reconcileSteer(receipt);
        else void receiveSteer(receipt);
      },
      pending: snapshot => {
        if ((snapshot.snapshot_version ?? -1) >= (current.pending?.snapshot_version ?? 0)) current.pending = snapshot;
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
      if (observed.current === current) observed.current = undefined;
      if (!controller.signal.aborted && ownerRef.current === owner)
        setState(previous => ({ ...previous, sessionExecutionSyncError: errorMessage(error) }));
    });
    return () => {
      if (observed.current === current) observed.current = undefined;
      controller.abort();
      reads.current.dispose();
    };
  }, [active, apiPort, currentSessionId, currentThreadId, currentWorkspaceId, currentThreadScopeKey, owner, setState, readState, refreshTurnInputs]);
  return { confirmExecutionSnapshot, isConfirmedIdle };
}
