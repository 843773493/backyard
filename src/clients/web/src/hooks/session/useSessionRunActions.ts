import { mergeThreadSelection } from "../../state/session/sessions";
import { getThreadSelection } from "../../api/session/sessions";
import { useCallback, useEffect, useRef } from "react";
import { MessageSubmissionUnknownError, ThreadSelectionChangedError, reconcileMessageSubmissions } from "../../api/session/sessionMessages";
import { loadMessageSubmissions, messageSubmissionKey } from "../../state/messageSubmissions/storage";
import { mergeSubmissionConversation, submissionConversation } from "../../state/messageSubmissions/projection";
import { subscribeBrowserViews } from "../../state/browserViewStore";
import { UnconfirmedPlanSelectionError, withPlanSelection } from "../../state/modelPlanState";
import { createSnapshotReadCoordinator, SnapshotReadSupersededError } from "../../../../shared/core/syncState";
import {
  compactSessionContext as apiCompactSessionContext,
  DEFAULT_SESSION_TITLE,
  replayMessageTurn as apiReplayMessageTurn,
  sendUserMessage as apiSendMessage,
} from "../../api";
import type {
  AttachmentRef,
  MessageReplayRequest,
  ComposerInputAccepted,
  ComposerDelivery,
  Session,
  SessionCompactResult,
  ThreadSelectionDTO,
} from "../../types/backend";
import type { AppState, ConversationContentView, ConversationView } from "../../types/frontend";
import { updateSessionAttachmentSummary } from "../../state/attachments";
import {
  writeDispatchActiveJob,
} from "../../state/conversations";
import { appendFrontendEvent } from "../../state/traceEvents";
import { errorMessage } from "../../utils/errorMessage";
import type { SetAppState } from "../contentViewLoaderTypes";
import { sessionScopeKey } from "../../state/session/sessionScope";
import type { useSessionLifecycleActions } from "./useSessionLifecycleActions";
import type { RequireThreadAction } from "./useThreadActionAvailability";
import { usePendingRequestActions } from "../runtime/usePendingRequestActions";

function isCurrentSessionOwner(
  state: Pick<
    AppState,
    "currentSession" | "currentSessionWorkspaceId" | "activeGatewayWorkspaceId"
  >,
  sessionId: string,
  workspaceId: string | null,
): boolean {
  return state.currentSession !== null
    && sessionScopeKey(
      state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId,
      state.currentSession.session_id,
    ) === sessionScopeKey(workspaceId, sessionId);
}

export function useSessionRunActions({
  apiPort,
  currentSession,
  currentThreadId,
  threadSelection,
  activeGatewayWorkspaceId,
  currentSessionGatewayWorkspaceId,
  currentSessionCacheKey,
  defaultGatewayWorkspaceId,
  active = true,
  contentView,
  setState,
  refreshAgentStateSnapshot,
  createSession,
  requireThreadAction,
  canEchoFirstSubmission,
}: {
  apiPort: number;
  currentSession: Session | null;
  currentThreadId?: string;
  threadSelection?: ThreadSelectionDTO | null;
  activeGatewayWorkspaceId: string | null;
  currentSessionGatewayWorkspaceId: string | null;
  currentSessionCacheKey: string | null;
  defaultGatewayWorkspaceId: string | null;
  active?: boolean;
  contentView: ConversationContentView;
  setState: SetAppState;
  refreshAgentStateSnapshot: (sessionId: string) => Promise<void>;
  requireThreadAction?: RequireThreadAction;
  canEchoFirstSubmission?: () => boolean;
  createSession: ReturnType<typeof useSessionLifecycleActions>["createSession"];
}) {
  const pendingRequestActions = usePendingRequestActions({
    apiPort,
    currentSession,
    currentThreadId,
    currentSessionGatewayWorkspaceId,
    currentSessionCacheKey,
    requireThreadAction,
    setState,
  });
  const submissionThread = currentThreadId ?? currentSession?.thread_id;
  const submissionSession = currentSession?.session_id;
  useEffect(() => {
    if (!active || !submissionSession || !submissionThread || !currentSessionGatewayWorkspaceId || !currentSessionCacheKey) return;
    const owner = { workspaceKey: currentSessionGatewayWorkspaceId, sessionId: submissionSession, threadId: submissionThread };
    const storageKey = messageSubmissionKey(owner);
    let observing = true;
    const reads = createSnapshotReadCoordinator();
    const tracked = new Set<string>();
    const canPublish = () => observing && document.visibilityState !== "hidden";
    const apply = (results: Awaited<ReturnType<typeof reconcileMessageSubmissions>>) => {
      if (!canPublish()) return;
      setState(previous => {
        if (!canPublish()) return previous;
        const next = { ...previous, pendingConversations: new Map(previous.pendingConversations) };
        let pending = next.pendingConversations.get(currentSessionCacheKey) ?? [];
        for (const { record, accepted } of results) {
          pending = accepted
            ? pending.filter(item => item.pendingSubmissionId !== accepted.operation_id)
            : mergeSubmissionConversation(pending, submissionConversation(record));
        }
        next.pendingConversations.set(currentSessionCacheKey, pending);
        return next;
      });
    };
    const refreshStoredSubmissions = async (signal?: AbortSignal) => {
      const records = await loadMessageSubmissions(owner);
      signal?.throwIfAborted();
      if (!canPublish()) return;
      setState(previous => {
        if (!canPublish() || signal?.aborted) return previous;
        const pending = previous.pendingConversations.get(currentSessionCacheKey) ?? [];
        const ids = new Set(records.map(record => record.request.operation_id));
        const retained = pending.filter(item => !item.pendingSubmissionId || item.jobId
          || !tracked.has(item.pendingSubmissionId) || ids.has(item.pendingSubmissionId));
        for (const id of ids) tracked.add(id);
        return { ...previous, pendingConversations: new Map(previous.pendingConversations).set(currentSessionCacheKey, retained) };
      });
      apply(records.map(record => ({ record, accepted: null })));
    };
    const confirm = async (reconcile: boolean) => {
      if (!canPublish()) return;
      try {
        if (!reconcile) await refreshStoredSubmissions();
        else apply(await reads.read(storageKey, async signal => {
          await refreshStoredSubmissions(signal);
          return reconcileMessageSubmissions(apiPort, owner, signal);
        }));
      } catch (error) {
        if (error instanceof SnapshotReadSupersededError) return;
        if (canPublish()) setState(previous => canPublish() && isCurrentSessionOwner(previous, submissionSession, owner.workspaceKey)
          ? { ...previous, status: `消息接收状态未确认: ${errorMessage(error)}` } : previous);
      }
    };
    const refresh = () => { void confirm(true); };
    const visibilityChanged = () => {
      if (document.visibilityState === "hidden") {
        reads.invalidate(storageKey);
      } else {
        refresh();
      }
    };
    visibilityChanged();
    window.addEventListener("focus", refresh);
    window.addEventListener("online", refresh);
    document.addEventListener("visibilitychange", visibilityChanged);
    const unsubscribe = subscribeBrowserViews(key => { if (key === storageKey) void confirm(false); });
    return () => {
      observing = false; reads.dispose(); unsubscribe();
      window.removeEventListener("focus", refresh); window.removeEventListener("online", refresh);
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, [active, apiPort, submissionSession, submissionThread, currentSessionGatewayWorkspaceId, currentSessionCacheKey, setState]);
  const pendingCreation = useRef<{ workspace: string; key: string }>();
  const sendMessage = useCallback(
    async (
      content: string,
      attachments: AttachmentRef[] = [],
      queueDispatchPolicy: ComposerDelivery = "after_execution",
      skillRefs: string[] = [],
    ) => {
      const activeSessionGatewayWorkspaceId = currentSessionGatewayWorkspaceId ??
        activeGatewayWorkspaceId ?? defaultGatewayWorkspaceId;
      if (!activeSessionGatewayWorkspaceId) throw new Error("发送消息缺少工作区");
      let activeSession: Session;
      let selection: ThreadSelectionDTO | null | undefined;
      if (currentSession) {
        activeSession = currentSession;
        selection = requireThreadAction?.("submit") ?? threadSelection;
      } else {
        if (pendingCreation.current?.workspace !== activeSessionGatewayWorkspaceId) {
          pendingCreation.current = { workspace: activeSessionGatewayWorkspaceId, key: crypto.randomUUID() };
        }
        const created = await createSession(DEFAULT_SESSION_TITLE, activeSessionGatewayWorkspaceId, undefined,
          { operation_id: pendingCreation.current.key });
        activeSession = created;
        selection = created.initial_thread_selection;
        pendingCreation.current = undefined;
      }
      const targetThreadId = currentSession ? currentThreadId ?? activeSession.thread_id : activeSession.thread_id;
      if (!targetThreadId) throw new Error("发送消息缺少 catalog 主线程身份");
      if (selection?.session_id !== activeSession.session_id || selection.thread_id !== targetThreadId) {
        throw new Error("发送前需确认当前 Thread 的 Agent 和模型方案");
      }
      const activeSessionCacheKey =
        currentSession && currentSessionCacheKey
          ? currentSessionCacheKey
          : sessionScopeKey(activeSessionGatewayWorkspaceId, activeSession.session_id);
      const pendingSubmissionId = `op_${crypto.randomUUID().replaceAll("-", "")}`;
      const submittedAt = new Date().toISOString();
      const echo = currentSession && queueDispatchPolicy === "after_execution" && canEchoFirstSubmission?.();
      setState((prev) => {
        const next = {
          ...prev,
          pendingConversations: new Map(prev.pendingConversations),
          pendingQueueVersions: new Map(prev.pendingQueueVersions),
          sessionAttachmentSummaries: attachments.length > 0
            ? new Map(prev.sessionAttachmentSummaries)
            : prev.sessionAttachmentSummaries,
        };
        const conversation: ConversationView = {
          conversationId: pendingSubmissionId,
          displayMode: "live",
          sessionId: activeSession.session_id,
          threadId: targetThreadId,
          userMessage: {
            message_id: pendingSubmissionId,
            session_id: activeSession.session_id,
            thread_id: targetThreadId,
            role: "user",
            content,
            metadata: {
              source: "optimistic",
              pending_submission_id: pendingSubmissionId,
            },
            attachments,
            created_at: submittedAt,
            updated_at: submittedAt,
          },
          assistantMessages: [],
          events: [],
          status: "queued",
          jobId: null,
          pending: true,
          activeJobOverlay: false,
          pendingSubmissionId,
          source: "pending",
          queueDispatchPolicy,
        };
        updateSessionAttachmentSummary(
          next.sessionAttachmentSummaries,
          activeSessionCacheKey,
          attachments,
          submittedAt,
        );
        const pendingList =
          next.pendingConversations.get(activeSessionCacheKey) ?? [];
        if (echo && !prev.transcriptSubmission && !prev.activeJobIdsBySession.get(activeSessionCacheKey)
          && !pendingList.some(item => item.pending)) {
          next.transcriptSubmission = { scopeKey: activeSessionCacheKey, conversation, queued: false };
        }
        next.pendingConversations.set(activeSessionCacheKey, [
          ...pendingList,
          conversation,
        ]);
        if (isCurrentSessionOwner(prev, activeSession.session_id, activeSessionGatewayWorkspaceId)) {
          next.status = "正在发送消息";
          next.contentView = prev.contentView === "agent" ? "default" : prev.contentView;
        }
        return next;
      });

      let accepted: ComposerInputAccepted;
      try {
        accepted = await apiSendMessage(
          apiPort,
          activeSession.session_id,
          content,
          undefined,
          attachments,
          activeSessionGatewayWorkspaceId,
          queueDispatchPolicy,
          targetThreadId,
          pendingSubmissionId,
          selection.revision,
          skillRefs,
          requireThreadAction && (() => { requireThreadAction("submit"); }),
        );
        if (currentThreadId !== undefined && accepted.thread_id !== targetThreadId) throw new Error("消息接受结果的 Thread 归属不一致");
      } catch (error) {
        const message = errorMessage(error);
        setState((prev) => {
          const next = {
            ...prev,
            pendingConversations: new Map(prev.pendingConversations),
            pendingQueueVersions: new Map(prev.pendingQueueVersions),
            activeJobIdsBySession: new Map(prev.activeJobIdsBySession),
          };
          const pendingList = next.pendingConversations.get(activeSessionCacheKey) ?? [];
          if (next.transcriptSubmission?.conversation.pendingSubmissionId === pendingSubmissionId) {
            next.transcriptSubmission = undefined;
          }
          next.pendingConversations.set(activeSessionCacheKey, error instanceof ThreadSelectionChangedError
            ? pendingList.filter(conversation => conversation.pendingSubmissionId !== pendingSubmissionId) : pendingList.map(conversation =>
            conversation.pendingSubmissionId === pendingSubmissionId
              ? { ...conversation, status: "error", pending: error instanceof MessageSubmissionUnknownError,
                  userMessage: conversation.userMessage ? { ...conversation.userMessage,
                    metadata: { ...conversation.userMessage.metadata, submission_error: message } } : null }
              : conversation,
          ));
          // 待处理队列按会话作用域写回，切走后仍须校准发起会话自己的队列；
          // 但失败文案是全局状态栏字段，当前 Gateway workspace + Session owner
          // 已切走时不得覆盖。
          if (
            isCurrentSessionOwner(
              prev,
              activeSession.session_id,
              activeSessionGatewayWorkspaceId,
            )
          ) {
            next.status = `发送失败: ${message}`;
          }
          return next;
        });
        if (error instanceof ThreadSelectionChangedError) {
          await withPlanSelection(activeSessionCacheKey, async () => {
            const refreshed = await getThreadSelection(apiPort, activeSessionGatewayWorkspaceId, activeSession.session_id, targetThreadId)
              .catch((cause: unknown) => {
                throw new UnconfirmedPlanSelectionError(`${message}；选择状态未确认：${errorMessage(cause)}`, { cause });
              });
            setState(prev => isCurrentSessionOwner(prev, activeSession.session_id, activeSessionGatewayWorkspaceId)
              && prev.threadSelection?.thread_id === targetThreadId
              ? { ...prev, threadSelection: mergeThreadSelection(prev.threadSelection, refreshed) } : prev);
          });
        }
        throw error;
      }
      setState(prev => {
        const pending = prev.pendingConversations.get(activeSessionCacheKey) ?? [];
        const current = isCurrentSessionOwner(prev, activeSession.session_id, activeSessionGatewayWorkspaceId);
        const echo = prev.transcriptSubmission;
        return {
          ...prev,
          transcriptSubmission: echo?.conversation.pendingSubmissionId === pendingSubmissionId
            ? accepted.disposition === "opened" ? { ...echo, turnId: accepted.turn_id ?? undefined }
              : accepted.disposition === "queued" ? { ...echo, queued: true } : undefined
            : echo,
          pendingConversations: new Map(prev.pendingConversations).set(activeSessionCacheKey,
            pending.filter(item => item.pendingSubmissionId !== pendingSubmissionId)),
          ...(current ? {
            contentView: prev.contentView === "agent" ? "default" : prev.contentView,
            status: accepted.disposition === "queued" ? "已加入待发队列" : "消息已接收",
          } : {}),
        };
      });
    },
    [
      activeGatewayWorkspaceId,
      apiPort,
      currentSession,
      currentThreadId,
      threadSelection,
      currentSessionCacheKey,
      currentSessionGatewayWorkspaceId,
      createSession,
      defaultGatewayWorkspaceId,
      requireThreadAction,
      canEchoFirstSubmission,
      setState,
    ],
  );

  const compactSession = useCallback(async (): Promise<SessionCompactResult> => {
    requireThreadAction?.("write");
    const session = currentSession;
    if (!session) {
      throw new Error("当前没有可压缩上下文的会话");
    }
    const threadId = currentThreadId ?? session.thread_id;

    setState((prev) => ({
      ...prev,
      compactLoading: true,
    }));

    try {
      const result = await apiCompactSessionContext(
        apiPort,
        session.session_id,
        currentSessionGatewayWorkspaceId,
        threadId,
      );
      setState((prev) => {
        const next = {
          ...prev,
          eventQueuesBySession: new Map(prev.eventQueuesBySession),
        };
        next.compactLoading = false;
        next.lastCompactResult = result;
        // compactLoading/lastCompactResult 是全局单值，无论会话是否切走都要复位；
        // 但状态栏文案属于当前会话事实，会话已切走时不得写进新会话。
        if (result.status !== "scheduled" && isCurrentSessionOwner(prev, session.session_id, currentSessionGatewayWorkspaceId)) {
          next.status = result.status === "compacted"
            ? `已压缩上下文: ${result.summarized_message_count} 条`
            : `上下文未压缩: ${result.message}`;
        }
        appendFrontendEvent(
          next.eventQueuesBySession,
          result.session_id,
          "context_compacted",
          result.status === "scheduled"
            ? "上下文压缩已安排"
            : result.status === "compacted"
              ? "上下文已压缩"
              : "上下文未压缩",
          {
            session_id: result.session_id,
            thread_id: result.thread_id,
            task_id: result.task_id,
            status: result.status,
            before_message_count: result.before_message_count,
            effective_message_count_before: result.effective_message_count_before,
            effective_message_count_after: result.effective_message_count_after,
            summarized_message_count: result.summarized_message_count,
            retained_message_count: result.retained_message_count,
          },
          result.message,
          currentSessionCacheKey ?? result.session_id,
        );
        return next;
      });

      if (contentView === "agent") {
        await refreshAgentStateSnapshot(session.session_id);
      }
      return result;
    } catch (error) {
      setState(prev => ({ ...prev, compactLoading: false }));
      throw error;
    }
  }, [
    apiPort,
    contentView,
    currentSession,
    currentThreadId,
    threadSelection,
    currentSessionCacheKey,
    currentSessionGatewayWorkspaceId,
    refreshAgentStateSnapshot,
    requireThreadAction,
    setState,
  ]);

  const replayTurn = useCallback(async (
    targetMessageId: string,
    action: MessageReplayRequest["action"],
    displayContent: string,
    content?: string,
    attachments?: AttachmentRef[],
    skillRefs?: string[],
  ) => {
    const session = currentSession;
    if (!session) {
      throw new Error("当前没有可操作的会话");
    }
    const selection = requireThreadAction?.("submit") ?? threadSelection;
    const workspaceId = currentSessionGatewayWorkspaceId;
    const sessionCacheKey = currentSessionCacheKey ?? session.session_id;
    setState((prev) => ({
      ...prev,
      status: action === "edit_and_continue"
        ? "正在编辑并从此处继续..."
        : action === "regenerate"
          ? "正在重新生成最后回复..."
          : "正在重试失败轮次...",
    }));

    try {
      // TODO: 回放 API 当前只支持主线程，接通精确 Thread 合同后移除此限制。
      if (currentThreadId && currentThreadId !== session.thread_id) throw new Error("子线程轮次回放尚未接入");
      if (!selection || selection.thread_id !== session.thread_id) throw new Error("回放前需确认主 Thread 的选择");
      const accepted = await apiReplayMessageTurn(
        apiPort,
        session.session_id,
        targetMessageId,
        {
          action,
          content: action === "edit_and_continue" ? content : undefined,
          attachment_selection: action === "edit_and_continue" && attachments !== undefined
            ? { attachments }
            : undefined,
          skill_selection: action === "edit_and_continue" && skillRefs !== undefined ? { skill_refs: skillRefs } : undefined,
          acknowledge_context_only: true,
          selection_revision: selection.revision,
        },
        workspaceId,
      );
      const submittedAt = new Date().toISOString();
      const replacementContent = action === "edit_and_continue"
        ? (content ?? "").trim()
        : displayContent;
      setState((prev) => {
        const next = {
          ...prev,
          pendingConversations: new Map(prev.pendingConversations),
          pendingQueueVersions: new Map(prev.pendingQueueVersions),
          activeJobIdsBySession: new Map(prev.activeJobIdsBySession),
        };
        const conversation: ConversationView = {
          conversationId: accepted.message_id,
          displayMode: "live",
          sessionId: session.session_id,
          threadId: accepted.thread_id,
          userMessage: {
            message_id: accepted.message_id,
            session_id: session.session_id,
            thread_id: accepted.thread_id,
            role: "user",
            content: replacementContent,
            attachments: attachments ?? [],
            metadata: {
              source: "optimistic_replay",
              job_id: accepted.job_id,
              replay_action: action,
              replaced_message_id: targetMessageId,
            },
            created_at: submittedAt,
            updated_at: submittedAt,
          },
          assistantMessages: [],
          events: [],
          status: "running",
          jobId: accepted.job_id,
          turnId: accepted.turn_id ?? undefined,
          pending: true,
          // replay 已经被后端接受并创建 Job；历史投影刷新期间也必须留在 transcript。
          activeJobOverlay: true,
          source: "pending",
        };
        const pendingList = next.pendingConversations.get(sessionCacheKey) ?? [];
        next.pendingConversations.set(sessionCacheKey, [
          ...pendingList,
          conversation,
        ]);
        writeDispatchActiveJob(
          next.activeJobIdsBySession,
          accepted.dispatch,
          sessionCacheKey,
          next.pendingQueueVersions,
        );
        next.sessionHistoryReloadNonce = prev.sessionHistoryReloadNonce + 1;
        // 会话已切走时，旧会话的回放结果不得改写新会话状态栏；历史重载与乐观
        // 回合本身仍按会话作用域落回发起会话。
        if (isCurrentSessionOwner(prev, session.session_id, workspaceId)) {
          next.status = `${accepted.notice} 正在生成新回复。`;
        }
        return next;
      });
    } catch (error) {
      const message = errorMessage(error);
      // 轮次回放失败只是当前会话的一次动作失败，不属于「工作区初始化失败」；
      // 只写 status，绝不能写 error —— 那是初始化失败出口的专属状态。
      // 未收到接受回执，继续由历史 owner 校准。若权威窗口未变，不卸载仍打开的编辑框。
      setState((prev) => ({
        ...prev,
        sessionHistoryReloadNonce: prev.sessionHistoryReloadNonce + 1,
        sessionHistoryReconcileNonce: prev.sessionHistoryReloadNonce + 1,
        // 历史 bootstrap 属于会话作用域，必须触发；失败文案属于当前会话事实，
        // 会话已切走时不得写进新会话状态栏。
        ...(isCurrentSessionOwner(prev, session.session_id, workspaceId)
          ? { status: `轮次操作失败: ${message}` }
          : {}),
      }));
      throw error;
    }
  }, [
    apiPort,
    currentSession,
    currentThreadId,
    threadSelection,
    currentSessionCacheKey,
    currentSessionGatewayWorkspaceId,
    requireThreadAction,
    setState,
  ]);

  return {
    compactSession,
    ...pendingRequestActions,
    replayTurn,
    sendMessage,
  };
}
