import { useCallback, useEffect, useRef } from "react";
import { errorMessage } from "../../utils/errorMessage";
import { isDefinitiveHttpRejection } from "../../api/http";
import { queryMessageSubmission } from "../../api/session/sessionMessages";

import {
  withdrawPendingRequests as apiWithdrawPendingRequests,
  reorderPendingRequests as apiReorderPendingRequests,
  listThreadPendingRequests as apiListThreadPendingRequests,
  removePendingRequest as apiRemovePendingRequest,
  steerPendingInput as apiSteerPendingInput,
  type PendingWithdrawalTarget,
} from "../../pendingRequestsApi";
import { cloneMaps } from "../../state/appStateMaps";
import {
  appendPendingQueuePage,
  writePendingSnapshot,
} from "../../state/conversations";
import type {
  PendingRequestList,
  Session,
} from "../../types/backend";
import type { RequireThreadAction } from "../session/useThreadActionAvailability";
import type { SetAppState } from "../contentViewLoaderTypes";


export function usePendingRequestActions({
  apiPort,
  currentSession,
  currentThreadId,
  currentSessionGatewayWorkspaceId,
  currentThreadScopeKey,
  requireThreadAction,
  setState,
}: {
  apiPort: number;
  currentSession: Session | null;
  currentThreadId?: string;
  currentSessionGatewayWorkspaceId: string | null;
  currentThreadScopeKey: string | null;
  requireThreadAction?: RequireThreadAction;
  setState: SetAppState;
}) {
  const orderRequest = useRef<AbortController | null>(null);
  useEffect(() => () => orderRequest.current?.abort(), [currentThreadScopeKey, currentThreadId]);
  const requireTarget = useCallback(() => {
    requireThreadAction?.("write");
    if (!currentSession) {
      throw new Error("当前没有可操作的会话");
    }
    const threadId = currentThreadId ?? currentSession.thread_id;
    if (!threadId) throw new Error("当前没有可操作的 Thread");
    return {
      sessionId: currentSession.session_id,
      threadId,
      workspaceId: currentSessionGatewayWorkspaceId,
      cacheKey: currentThreadScopeKey ?? currentSession.session_id,
    };
  }, [
    currentSession,
    currentThreadId,
    currentThreadScopeKey,
    currentSessionGatewayWorkspaceId,
    requireThreadAction,
  ]);

  const replaceSnapshot = useCallback((
    sessionId: string,
    sessionCacheKey: string,
    snapshot: PendingRequestList,
    threadId: string,
  ) => {
    if (snapshot.session_id !== sessionId || snapshot.thread_id !== threadId) {
      throw new Error("待处理快照与请求的 Session / Thread 归属不一致");
    }
    setState((previous) => {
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
  }, [setState]);

  const refreshSnapshot = useCallback(async (
    sessionId: string,
    workspaceId: string | null,
    cacheKey: string,
    threadId: string,
  ) => {
    replaceSnapshot(
      sessionId,
      cacheKey,
      await apiListThreadPendingRequests(apiPort, sessionId, workspaceId, undefined, threadId),
      threadId,
    );
  }, [apiPort, replaceSnapshot]);

  const applyServerMutation = useCallback(async (
    target: {
      sessionId: string;
      workspaceId: string | null;
      cacheKey: string;
      threadId: string;
    },
    request: () => Promise<PendingRequestList>,
    confirmAfterLostResponse?: () => Promise<boolean>,
  ) => {
    try {
      const snapshot = await request();
      replaceSnapshot(target.sessionId, target.cacheKey, snapshot, target.threadId);
    } catch (error) {
      // 补偿重取失败不得覆盖原始错误：变更请求返回的 409/422 才是用户真正
      // 需要看到的失败原因，对账用的待处理队列重取失败只是次生信息。
      try {
        await refreshSnapshot(
          target.sessionId,
          target.workspaceId,
          target.cacheKey,
          target.threadId,
        );
        if (confirmAfterLostResponse && !isDefinitiveHttpRejection(error)
          && await confirmAfterLostResponse()) return;
      } catch (recoveryError) {
        const recoveryMessage = errorMessage(recoveryError);
        // 必须是同一个错误对象：上层按 HttpRequestError 与 status 判断语义。
        if (error instanceof Error) {
          error.message =
            `${error.message}；重新读取待处理队列也失败: ${recoveryMessage}`;
        }
      }
      throw error;
    }
  }, [refreshSnapshot, replaceSnapshot]);

  const removePendingRequest = useCallback(async (messageId: string, operationId?: string) => {
    const target = requireTarget();
    const workspaceKey = target.workspaceId;
    await applyServerMutation(target, () =>
      apiRemovePendingRequest(
        apiPort,
        target.sessionId,
        messageId,
        target.workspaceId,
      ),
      operationId && workspaceKey ? async () => {
        const result = await queryMessageSubmission(apiPort, {
          sessionId: target.sessionId, threadId: target.threadId, workspaceKey,
        }, operationId);
        return result.accepted?.message_id === messageId && result.accepted.disposition === "withdrawn";
      } : undefined,
    );
  }, [apiPort, applyServerMutation, requireTarget]);

  const withdrawPendingRequests = useCallback(async (targets: readonly PendingWithdrawalTarget[], forEdit = false) => {
    const target = requireTarget();
    const { sessionId, threadId, workspaceId } = target;
    const ids = targets.map(({ messageId }) => messageId);
    let outcomes: Record<string, string> = {};
    await applyServerMutation(target, async () => {
      const result = await apiWithdrawPendingRequests(apiPort, sessionId, threadId, ids, workspaceId, forEdit);
      if (Object.keys(result.outcomes).length !== ids.length
        || ids.some(id => !["withdrawn", "claimed", "not_pending"].includes(result.outcomes[id]))) {
        throw new Error("排队消息撤回回执与请求目标不一致");
      }
      outcomes = result.outcomes;
      return result.snapshot;
    }, workspaceId ? async () => {
      const receipts = await Promise.all(targets.map(async ({ messageId, operationId }) => {
        if (!operationId) return [messageId, undefined] as const;
        const { accepted } = await queryMessageSubmission(apiPort, { sessionId, threadId, workspaceKey: workspaceId }, operationId);
        const disposition = accepted?.message_id === messageId ? accepted.disposition : undefined;
        const outcome = disposition === "withdrawn" ? "withdrawn"
          : disposition === "opened" || disposition === "applied" ? "claimed" : undefined;
        return [messageId, outcome] as const;
      }));
      if (receipts.some(([, outcome]) => !outcome)) return false;
      outcomes = Object.fromEntries(receipts) as Record<string, string>;
      return true;
    } : undefined);
    return outcomes;
  }, [apiPort, applyServerMutation, requireTarget]);

  const steerPendingInput = useCallback(async (messageId: string, expectedRevision: number) => {
    const target = requireTarget();
    const { sessionId, threadId, workspaceId, cacheKey } = target;
    const operationId = crypto.randomUUID();
    const submit = () => apiSteerPendingInput(apiPort, sessionId, threadId, messageId, operationId, expectedRevision, workspaceId);
    const receipt = await submit().catch(error => {
      if (isDefinitiveHttpRejection(error)) throw error;
      return submit();
    });
    if (receipt.session_id !== sessionId || receipt.thread_id !== threadId || receipt.message_id !== messageId) {
      throw new Error("引导回执与原待发消息不一致");
    }
    await refreshSnapshot(sessionId, workspaceId, cacheKey, threadId);
  }, [apiPort, refreshSnapshot, requireTarget]);

  const reorderPendingRequests = useCallback(async (messageIds: string[], expectedRevision: number) => {
    const target = requireTarget();
    if (!target.threadId) throw new Error("重排必须指定 Thread");
    orderRequest.current?.abort();
    const controller = new AbortController();
    orderRequest.current = controller;
    let snapshot: PendingRequestList;
    try {
      snapshot = await apiReorderPendingRequests(apiPort, target.sessionId, target.threadId, messageIds,
        expectedRevision, target.workspaceId, controller.signal);
    } catch (error) {
      if (controller.signal.aborted) return;
      // 409、超时或丢失回执均重读权威顺序；不猜测服务端是否提交成功。
      snapshot = await apiListThreadPendingRequests(apiPort, target.sessionId, target.workspaceId, controller.signal, target.threadId);
    }
    if (!controller.signal.aborted) replaceSnapshot(target.sessionId, target.cacheKey, snapshot, target.threadId);
  }, [apiPort, replaceSnapshot, requireTarget]);

  const loadPendingQueuePage = useCallback(async (afterCommit: number, revision: number) => {
    const target = requireTarget();
    const { sessionId, threadId, workspaceId, cacheKey } = target;
    const requested = { afterCommit, revision };
    let page: PendingRequestList;
    try {
      page = await apiListThreadPendingRequests(apiPort, sessionId, workspaceId, undefined, threadId, requested);
    } catch (error) {
      if (!isDefinitiveHttpRejection(error) || error.status !== 409) throw error;
      await refreshSnapshot(sessionId, workspaceId, cacheKey, threadId);
      return;
    }
    setState(previous => {
      const next = cloneMaps(previous);
      appendPendingQueuePage(next.pendingConversations, cacheKey, page, requested);
      return next;
    });
  }, [apiPort, refreshSnapshot, requireTarget, setState]);

  return {
    loadPendingQueuePage,
    reorderPendingRequests,
    removePendingRequest,
    withdrawPendingRequests,
    steerPendingInput,
  };
}
