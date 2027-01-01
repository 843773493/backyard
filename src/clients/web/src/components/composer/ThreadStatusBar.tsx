import React, { useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { TERMINAL_TURN_STATUSES } from "../../state/conversations/conversationMerge";
import { latestThreadExecution, queuedThreadMessages, syncNotices, threadStatusSyncError, type ThreadStatusAvailability, type ThreadStatusInput, type ThreadSystemNotice } from "../../state/threadStatus";
import PendingQueueDetails from "../chat/pending/PendingQueueDetails";
import { ChatItemMenuContext, type ChatItemMenuAction, type ChatItemMenuRequest } from "../chat/itemContextMenu";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import ComposerQuestions from "./ComposerQuestions";
import { useUserQuestions } from "../../hooks/runtime/useUserQuestions";
import type { UserQuestionOwner } from "../../api/userQuestions";
import ComposerTaskList, { composerTaskStatus, type ComposerTasks } from "./ComposerTaskList";
import { isTerminalTask } from "../../api/persistentTasks";
import { ThreadSystemNotices, noticeTitle } from "./ThreadSystemNotices";
import type { TeamBoardSummaryDTO } from "@backyard/protocol/json/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";
import PanelFeedback from "../feedback/PanelFeedback";
import TooltipButton from "../overlays/TooltipButton";
import WarmActionDialog from "../overlays/WarmActionDialog";
import ToolApprovalPanel from "./ToolApprovalPanel";
import { useThreadCompactionStatus } from "../../hooks/session/useThreadCompactionStatus";
import { toolApprovalWaits } from "../../hooks/sessionToolApprovals/useToolApprovals";
import { activityKindLabel } from "../chat/turn/activityRenderers";
import type { SubmissionRecoveryView } from "./MessageSubmissionRecovery";
import { useThreadNoticeState } from "../../hooks/session/useThreadNoticeState";
import { useActivityNoticePage } from "../../hooks/session/useActivityNoticePage";
import { isDefinitiveHttpRejection } from "../../api/http";
import type { PendingWithdrawalTarget } from "../../pendingRequestsApi";

export interface ThreadStatusBarProps extends ThreadStatusInput {
  backendBlocked?: boolean;
  noticeReadBlocked?: boolean;
  queueActions?: Pick<React.ComponentProps<typeof PendingQueueDetails>, "onSteer" | "onReorder"> & {
    onLoadMore?: (afterCommit: number, revision: number) => Promise<void>;
    onWithdraw?: (targets: readonly PendingWithdrawalTarget[], forEdit?: boolean) => Promise<Record<string, string>>;
  };
  queueEditAction?: React.ComponentProps<typeof PendingQueueDetails>["editAction"];
  revealQueueOperationId?: string;
  onQuestionsRevealed?: () => void;
  onQuoteQuestion?: (markdown: string) => Promise<void>;
  waitingUploads?: { operationIds: readonly string[]; rows: readonly React.ReactNode[] };
  submission?: Pick<SubmissionRecoveryView, "rows" | "attention" | "feedback">;
  tasks?: ComposerTasks;
  teams?: { items: Pick<TeamBoardSummaryDTO, "team_id" | "name" | "running_count" | "queued_count" | "paused_count">[]; onOpen: (teamId: string) => void; error: string | null };
  threadOwner?: UserQuestionOwner;
  mcpAuthorizationHref?: string;
  mcpAuthorizationPending?: boolean;
  availability?: ThreadStatusAvailability;
  onFocusComposer?: () => void;
  systemNotices?: Omit<React.ComponentProps<typeof ThreadSystemNotices>, "notices" | "onDismiss" | "sharedReadOnly"> & {
    notices?: readonly ThreadSystemNotice[]; selected?: ThreadSystemNotice;
    onCloseHistoricalNotice?: () => void;
  };
}

const sections = {
  availability: { title: "thread.status.label", icon: "codicon-warning" },
  system: { title: "thread.status.system", countTitle: "thread.status.systemCount", icon: "codicon-info" },
  "idle-compaction": { title: "thread.status.preparingIdleCompaction", icon: "codicon-fold" },
  recompaction: { title: "thread.status.recompressing", icon: "codicon-fold" },
  tasks: { title: "thread.status.tasks", countTitle: "composer.tasks.count", icon: "codicon-checklist" },
  approval: { title: "chat.approval.title", icon: "codicon-shield" },
  "mcp-authorization": { title: "thread.status.mcpAuthorization", icon: "codicon-key" },
  queue: { title: "thread.status.queue", countTitle: "thread.status.queueTotal", icon: "codicon-list-ordered" },
  questions: { title: "composer.questions.title", countTitle: "composer.questions.count", icon: "codicon-comment-discussion" },
  teams: { title: "teams.title", countTitle: "thread.status.teamCount", icon: "codicon-organization" },
};

type Section = keyof typeof sections;
type Detail = Section | ThreadSystemNotice;
type QueueFeedback = { messageId?: string; label: string; message: string };

function detailSection(detail?: Detail): Section | undefined {
  return typeof detail === "object" ? "system" : detail;
}

function focusWasLost(doc: Document, root: Node): boolean {
  const Shadow = doc.defaultView?.ShadowRoot;
  return doc.activeElement === doc.body
    || Boolean(Shadow && root instanceof Shadow && doc.activeElement === root.host && !root.activeElement);
}

type StatusItem = (
  | { id: "availability"; archived?: boolean }
  | { id: "approval" | "mcp-authorization" | "idle-compaction" | "recompaction" }
  | { id: "system" | "tasks" | "questions" | "teams" | "queue"; count: number }
) & {
  hint?: string;
  announcement?: string;
  attention?: boolean;
  feedback?: React.ReactNode;
  content: React.ReactNode;
  action?: ChatItemMenuAction;
};

function statusTitle(item: StatusItem): string {
  const section = sections[item.id];
  const counted = "count" in item && "countTitle" in section && (item.count > 0 || item.id === "questions")
    ? t(section.countTitle, formatNumber(item.count)) : "";
  return counted || t(section.title);
}

/** 只组合既有 owner 的展示事实与操作，不注册轮询或保存业务状态。 */
export default function ThreadStatusBar({ queueActions: queue, queueEditAction, revealQueueOperationId, onQuestionsRevealed, onQuoteQuestion, waitingUploads, submission, tasks, teams, threadOwner, mcpAuthorizationHref, mcpAuthorizationPending, availability, systemNotices, onFocusComposer, backendBlocked = false, noticeReadBlocked = backendBlocked, ...input }: ThreadStatusBarProps) {
  const queueActions = backendBlocked ? undefined : queue;
  const availabilityScope = useMemo(() => ({ current: false }), [
    backendBlocked, threadOwner?.port, threadOwner?.workspaceKey, threadOwner?.sessionId, threadOwner?.threadId,
  ]);
  useLayoutEffect(() => {
    availabilityScope.current = true;
    return () => { availabilityScope.current = false; };
  }, [availabilityScope]);
  const canWrite = () => availabilityScope.current && !backendBlocked;
  const [withdrawal, setWithdrawal] = useState<{
    scope: typeof availabilityScope; ids: readonly string[]; error?: QueueFeedback;
  }>();
  const [steerFailure, setSteerFailure] = useState<{ scope: typeof availabilityScope; error: QueueFeedback }>();
  const currentWithdrawal = withdrawal?.scope === availabilityScope ? withdrawal : undefined;
  const withdrawing = Boolean(currentWithdrawal?.ids.length);
  const pending = queuedThreadMessages(input.conversations).filter(item =>
    !currentWithdrawal?.ids.includes(item.userMessage?.message_id ?? item.conversationId));
  const uploadWaitCount = waitingUploads?.operationIds.length ?? 0;
  const recoveryCount = submission?.rows.length ?? 0;
  const countedPage = input.conversations.find(row => row.pending && row.queuePage);
  const queueCount = countedPage?.queuePage?.count ?? pending.length;
  const [loadingQueuePage, setLoadingQueuePage] = useState(false);
  const [queuePageError, setQueuePageError] = useState<string>();
  const loadQueuePage = async () => {
    const cursor = countedPage?.queuePage?.nextAfterCommit;
    const revision = countedPage?.queueThreadRevision;
    if (loadingQueuePage || cursor === undefined || revision === undefined || !queueActions?.onLoadMore) return;
    setLoadingQueuePage(true);
    setQueuePageError(undefined);
    try {
      await queueActions.onLoadMore(cursor, revision);
    } catch (error) {
      setQueuePageError(errorMessage(error));
    } finally {
      setLoadingQueuePage(false);
    }
  };
  // 单条普通用户队首可能正从持久队列交给执行。由后端给出的等待原因决定它是否需要展示。
  const queued = pending.filter(item => queueCount >= 2 || (item.userMessage
    ? item.waitingReason || item.jobId || item.pendingSteering
    : recoveryCount || uploadWaitCount));
  const displayedQueueCount = queued.length && (countedPage ? queueCount : queued.length);
  const pendingCount = displayedQueueCount + uploadWaitCount + recoveryCount;
  const recoverable = input.conversations.filter(item => item.steeringNotApplied);
  const inlineQueue = pendingCount === 1 && Boolean(queued[0]?.modelWait) && !recoverable.length;
  const queueTargets = queued.flatMap(item => item.queueWithdrawable
    ? [{ messageId: item.userMessage?.message_id ?? item.conversationId, operationId: item.queueOperationId }] : []);
  const queueVersion = queued[0]?.queueSnapshotVersion;
  const coversQueue = queueVersion !== undefined && queueTargets.length === queued.length && !countedPage?.queuePage?.nextAfterCommit
    && queued.every(item => item.source === "pending" && item.queueSnapshotVersion === queueVersion);
  const report = useContext(ComposerDiagnosticsContext);
  const showMenu = useContext(ChatItemMenuContext);
  const [confirmQuestions, setConfirmQuestions] = useState(false);
  const restoreQuestionFocus = useRef<() => void>();
  useLayoutEffect(() => {
    // 确认框卸载、浏览器解除模态限制后，才允许把焦点交回状态栏。
    if (confirmQuestions) return;
    restoreQuestionFocus.current?.();
    restoreQuestionFocus.current = undefined;
  }, [confirmQuestions]);
  const withdraw = async (ids: readonly string[], run: () => Promise<Record<string, string>>) => {
    if (withdrawing || !canWrite()) return;
    const attempt = { scope: availabilityScope, ids };
    const messageId = ids.length === 1 ? ids[0] : undefined;
    setWithdrawal(attempt);
    try {
      const outcomes = await run();
      const claimed = Object.values(outcomes ?? {}).filter(result => result === "claimed").length;
      const missing = Object.values(outcomes ?? {}).filter(result => result === "not_pending").length;
      const message = [
        claimed ? t("thread.status.withdrawClaimed", formatNumber(claimed)) : "",
        missing ? t("thread.status.withdrawMissing", formatNumber(missing)) : "",
      ].filter(Boolean).join(" ");
      setWithdrawal(current => current === attempt
        ? message ? { scope: availabilityScope, ids: [],
          error: { messageId, message, label: t("thread.status.withdrawFailed") } } : undefined
        : current);
    } catch (error) {
      const message = errorMessage(error);
      report(message);
      setWithdrawal(current => current === attempt && canWrite() ? {
        scope: availabilityScope, ids: [], error: { messageId, message,
          label: t(isDefinitiveHttpRejection(error) ? "thread.status.withdrawFailed" : "thread.status.withdrawUnknown") },
      } : current);
    }
  };
  const steerQueued = queueActions?.onSteer;
  const steerInput: NonNullable<ThreadStatusBarProps["queueActions"]>["onSteer"] = steerQueued && (async (id, revision) => {
      if (!canWrite()) return;
      setSteerFailure(current => current?.scope === availabilityScope && current.error.messageId === id ? undefined : current);
      try {
        await steerQueued(id, revision);
      } catch (error) {
        const message = errorMessage(error);
        report(`message_id=${id}: ${message}`);
        if (canWrite()) setSteerFailure({ scope: availabilityScope, error: { messageId: id, message,
          label: t(isDefinitiveHttpRejection(error) ? "thread.status.steerFailed" : "thread.status.steerUnknown") } });
      }
    });
  const [presentation, setPresentation] = useState<{
    ids: Section[]; open?: Detail; selected?: ThreadSystemNotice; revealedQueueOperationId?: string;
  }>({ ids: [] });
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(() => new Set());
  const selected = systemNotices?.selected;
  const reveal = selected && selected !== presentation.selected;
  const revealQueue = revealQueueOperationId !== undefined && revealQueueOperationId !== presentation.revealedQueueOperationId
    && (queued.some(({ queueOperationId }) => queueOperationId === revealQueueOperationId)
      || waitingUploads?.operationIds.includes(revealQueueOperationId));
  const openDetail = reveal ? selected : revealQueue ? "queue" : typeof presentation.open === "object" && presentation.open !== selected
    ? "system" : presentation.open;
  const requestedSection = detailSection(openDetail);
  const openSection = inlineQueue && requestedSection === "queue" ? undefined : requestedSection;
  const questions = useUserQuestions(backendBlocked ? undefined : threadOwner, openSection === "questions", report);
  useEffect(() => {
    if (!onQuestionsRevealed || backendBlocked || !questions.ready) return;
    if (questions.count) setPresentation(current => ({ ...current, open: "questions" }));
    onQuestionsRevealed();
  }, [onQuestionsRevealed, backendBlocked, questions.ready, questions.count]);
  useEffect(() => {
    if (backendBlocked) {
      restoreQuestionFocus.current = undefined;
      setConfirmQuestions(false);
    }
  }, [backendBlocked]);
  const noticeOwner = input.active && !noticeReadBlocked ? threadOwner : undefined;
  const compaction = useThreadCompactionStatus(noticeOwner, report);
  const syncFailures = syncNotices(input.syncIssues);
  const reported = useRef(new Set<string>());
  useEffect(() => {
    for (const notice of syncFailures) if (!reported.current.has(notice.id))
      report([notice.title, notice.message, notice.diagnostic].filter(Boolean).join(": "));
    reported.current = new Set(syncFailures.map(item => item.id));
  }, [report, input.syncIssues]);
  const syncError = threadStatusSyncError(input);
  useEffect(() => { if (syncError) report(`${t("thread.status.syncFailed")}: ${syncError}`); }, [report, syncError]);
  useEffect(() => { if (tasks?.error) report(`${t("composer.tasks.title")}: ${tasks.error}`); }, [report, tasks?.error]);
  useEffect(() => { if (teams?.error) report(`${t("teams.title")}: ${teams.error}`); }, [report, teams?.error]);
  const panelPrefix = useId();
  const stack = useRef<HTMLDivElement>(null);
  const row = useRef<HTMLDivElement>(null);
  const overflow = useRef<HTMLButtonElement>(null);
  const [slots, setSlots] = useState(Number.POSITIVE_INFINITY);
  const triggers = useRef<Partial<Record<Section, HTMLButtonElement | null>>>({});
  const items: StatusItem[] = [];
  if (availability) items.push({
    id: "availability", archived: availability.kind === "archived", attention: true,
    hint: availability.message, announcement: availability.message,
    content: <><p>{availability.message}</p>{availability.action && <button type="button" className="thread-status-link"
      onClick={availability.action.run}>{availability.action.label}</button>}</>,
  });
  const focused = useRef<{ element: HTMLElement; root: Node; section?: Section }>();
  const focusAfterRemoval = (section?: Section) => {
    const button = (section && triggers.current[section]) || overflow.current || Object.values(triggers.current).find(Boolean);
    if (button) button.focus({ preventScroll: true });
    else onFocusComposer?.();
  };
  const restoreOverlayFocus = (source: HTMLElement, section?: Section) => {
    const root = source.getRootNode();
    const doc = source.ownerDocument;
    // 宿主浮层会先尝试把焦点交回原入口，入口已消失时再接手。
    return () => doc.defaultView?.requestAnimationFrame(() => {
      if (availabilityScope.current && !source.isConnected && focusWasLost(doc, root)) focusAfterRemoval(section);
    });
  };
  const sources = [...(systemNotices?.notices ?? [])];
  const latest = latestThreadExecution(input.conversations, input.timeline);
  const stream = latest?.messageStream;
  const historyTurn = input.timeline?.restoredFromCache ? undefined : input.timeline?.latestTurn;
  const historyReady = Boolean(historyTurn && TERMINAL_TURN_STATUSES.has(historyTurn.status) && latest?.turnId === historyTurn.turn_id
    && latest.executionId === (historyTurn.execution_id ?? undefined));
  const activities = useActivityNoticePage(noticeOwner, latest?.turnId, latest?.executionId, stream, historyReady);
  for (const activity of activities.items) {
    sources.push({ id: activity.notice_id, sharedId: activity.notice_id, kind: "activity",
      message: activity.message ?? t("chat.activity.noResult"),
      hint: `${activityKindLabel(activity.kind)} · ${t(activity.status === "failed" ? "chat.activity.failed" : "chat.activity.unknown")}` });
  }

  if (compaction?.status === "failed" && compaction.task_id && compaction.attempt != null) {
    const id = `compaction:${compaction.task_id}:${compaction.attempt}`;
    sources.push({ id, sharedId: id, kind: "compaction", message: compaction.error ?? "" });
  }
  if (compaction?.status === "preparing_idle") {
    items.push({ id: "idle-compaction", content: <p>{t("thread.status.preparingIdleCompactionDetail")}</p> });
  } else if (compaction?.status === "recompressing") {
    const pickModel = systemNotices?.onPickModel;
    items.push({
      id: "recompaction",
      content: <><p>{t("thread.status.recompressingDetail")}</p>
        {pickModel && <button type="button" className="thread-status-link" onClick={event => pickModel(event.currentTarget)}>
          {t("thread.status.switchModelPlan")}
        </button>}</>,
    });
  }
  // 只提示已确认的同步失败；普通重连和摘要准备不是用户待办。
  sources.push(...syncFailures);
  const activityIds = new Set(activities.items.map(activity => activity.notice_id));
  const sharedActivities = useThreadNoticeState(threadOwner, [...activityIds], Boolean(noticeOwner));
  const shared = useThreadNoticeState(threadOwner, sources.flatMap(notice =>
    notice.sharedId && !activityIds.has(notice.sharedId) ? [notice.sharedId] : []), Boolean(noticeOwner));
  // 实时转历史及候选确认的首读期间，保留正在查看的提示面板。
  const readingNotices = Boolean(noticeOwner && (activities.loading || sources.some(notice => {
    const id = notice.sharedId;
    return id && !(activityIds.has(id) ? sharedActivities : shared).ready.has(id);
  })));
  if (dismissed.size) {
    const present = new Set(sources.filter(notice => !notice.sharedId).map(notice => notice.id));
    const remaining = [...dismissed].filter(id => present.has(id));
    if (remaining.length !== dismissed.size) setDismissed(new Set(remaining));
  }
  const notices = [...new Map(sources.map(notice => [notice.sharedId ?? notice.id, notice])).values()].filter(notice => {
    if (!notice.sharedId) return !dismissed.has(notice.id);
    const observation = activityIds.has(notice.sharedId) ? sharedActivities : shared;
    return observation.ready.has(notice.sharedId) && !observation.acknowledged.has(notice.sharedId);
  });
  const inspected = typeof openDetail === "object" ? openDetail : undefined;
  const inspectedIdentity = inspected?.sharedId ?? inspected?.id;
  const inspectedPending = inspected && notices.find(notice => (notice.sharedId ?? notice.id) === inspectedIdentity);
  const shownNotices = inspected ? [
    inspectedPending ? { ...inspectedPending, ...inspected, id: inspectedPending.id } : inspected,
    ...notices.filter(notice => notice !== inspectedPending),
  ] : notices;
  const dismiss = (ids: readonly string[]) => {
    const targets = notices.filter(notice => ids.includes(notice.id));
    const local = targets.filter(notice => !notice.sharedId);
    for (const notice of local) notice.onDismiss?.();
    const ephemeral = local.filter(notice => !notice.onDismiss).map(notice => notice.id);
    if (ephemeral.length) setDismissed(current => new Set([...current, ...ephemeral]));
    if (canWrite()) {
      const sharedIds = targets.flatMap(notice => notice.sharedId ? [notice.sharedId] : []);
      void sharedActivities.dismiss(sharedIds.filter(id => activityIds.has(id)), canWrite)
        .then(() => shared.dismiss(sharedIds.filter(id => !activityIds.has(id)), canWrite));
    }
  };
  const noticeFailure = notices.find(notice => notice.kind !== "feedback");
  const noticeSummary = noticeFailure
    ? [noticeTitle(noticeFailure), notices.length === 1 ? failureSummary(noticeFailure.message) : "", noticeFailure.hint].filter(Boolean).join("\n")
    : notices.length === 1 ? notices[0].message : "";
  const sharedVisible = notices.filter(notice => notice.sharedId);
  const activityError = activities.error;
  const paginatedActivities = activities.paginated;
  const observationErrors = [shared, sharedActivities].filter(observation => observation.error);
  const failures = [...observationErrors.map(item => item.error), activityError].filter(Boolean);
  if (shownNotices.length || failures.length || paginatedActivities) items.push({
    id: "system", count: notices.length, attention: Boolean(noticeFailure || observationErrors.length || activityError),
    hint: [noticeSummary, paginatedActivities ? t("thread.status.noticePageHint") : t("thread.status.systemHint")].filter(Boolean).join("\n"),
    action: sharedVisible.length > 1 && !backendBlocked ? {
      id: "clearNotices", label: t("thread.status.clearNotices"), tooltip: t("thread.status.clearNoticesHint"),
      run: () => dismiss(sharedVisible.map(notice => notice.id)),
    } : undefined,
    feedback: failures.length > 0 && <PanelFeedback count={failures.length} summary={t("thread.status.failures", failures.length)}
      message={failures.join("\n")} retry={() => {
        for (const observation of observationErrors) observation.retry(canWrite);
        if (activityError) activities.retry();
      }} />,
    content: <>
      <ThreadSystemNotices notices={shownNotices} historicalId={inspectedPending ? undefined : inspected?.id} onLocate={systemNotices?.onLocate}
      onPickModel={systemNotices?.onPickModel} onInspectContext={systemNotices?.onInspectContext}
      onDismiss={id => dismiss([id])}
      sharedReadOnly={backendBlocked}
      retryExecution={backendBlocked ? undefined : systemNotices?.retryExecution} />
      {paginatedActivities && <div className="thread-system-notice-actions">
        <button className="thread-status-link" type="button" disabled={!activities.previous || activities.loading}
          onClick={activities.previous}>{t("thread.status.previousNotices")}</button>
        <button className="thread-status-link" type="button" disabled={!activities.next || activities.loading}
          onClick={activities.next}>{t("thread.status.nextNotices")}</button>
      </div>}
    </>,
  });
  const statusTasks = tasks?.items.filter(task => !isTerminalTask(task) || task.terminal_pending) ?? [];
  if (tasks && (statusTasks.length || tasks.error)) items.push({
    id: "tasks", count: statusTasks.length,
    attention: Boolean(tasks.error || statusTasks.some(task => task.lifecycle === "needs_attention")),
    hint: [tasks.error ? t("thread.status.tasksFailed") : statusTasks.length === 1 ? composerTaskStatus(statusTasks[0]) : "", t("thread.status.tasksHint")].filter(Boolean).join("\n"),
    action: backendBlocked ? undefined : { id: "manageTasks", label: t("composer.tasks.manage"), tooltip: t("thread.status.manageTasksHint"), run: tasks.onManage },
    content: <ComposerTaskList {...tasks} items={statusTasks} disabled={backendBlocked} />,
  });
  // 等待事件和恢复快照是唯一入口；空闲 Thread 不读取审批。
  const approvalOwner = availability?.kind === "archived" ? undefined : threadOwner;
  const approvalEnabled = Boolean(noticeOwner) && !backendBlocked;
  const approvalWaits = approvalOwner ? toolApprovalWaits(input.conversations, approvalOwner.sessionId, approvalOwner.threadId) : [];
  if (approvalOwner && approvalWaits.length) items.push({
    id: "approval", hint: t("chat.approval.panel"), announcement: t("chat.approval.waiting"), attention: true,
    content: <ToolApprovalPanel key={JSON.stringify([approvalOwner, approvalWaits])}
      apiPort={approvalOwner.port} workspaceId={approvalOwner.workspaceKey}
      sessionId={approvalOwner.sessionId} threadId={approvalOwner.threadId} disabled={!approvalEnabled} />,
  });
  if (mcpAuthorizationHref) {
    const message = t("thread.status.mcpAuthorizationRequired");
    items.push({
      id: "mcp-authorization", attention: true,
      hint: message, announcement: message,
      content: <><p>{message}</p>{backendBlocked || !input.active || mcpAuthorizationPending ? null : <a className="thread-status-link" target="_blank" rel="noopener noreferrer"
        href={mcpAuthorizationHref}>{t("thread.status.openMcpAuthorization")}</a>}</>,
    });
  }
  const feedbackByMessage = new Map<string, QueueFeedback[]>();
  const queueFeedback: QueueFeedback[] = [];
  for (const error of [currentWithdrawal?.error, steerFailure?.scope === availabilityScope ? steerFailure.error : undefined]) {
    if (!error) continue;
    if (error.messageId && queued.some(row => (row.userMessage?.message_id ?? row.conversationId) === error.messageId)) {
      feedbackByMessage.set(error.messageId, [...(feedbackByMessage.get(error.messageId) ?? []), error]);
    } else queueFeedback.push(error);
  }
  if (inlineQueue && queueFeedback.length) {
    const messageId = queued[0].userMessage?.message_id ?? queued[0].conversationId;
    feedbackByMessage.set(messageId, [...(feedbackByMessage.get(messageId) ?? []), ...queueFeedback]);
  }
  const discardSteering = queueActions?.onWithdraw;
  if (pendingCount || queueFeedback.length || recoverable.length) {
    const submissionNeedsAttention = Boolean(recoveryCount && submission?.attention);
    items.push({
      id: "queue", count: pendingCount,
      attention: submissionNeedsAttention || Boolean(queueFeedback.length || feedbackByMessage.size),
      announcement: queueFeedback.length ? queueFeedback.at(-1)?.label : undefined,
      hint: [
        ...queueFeedback.map(error => `${error.label}: ${error.message}`),
        displayedQueueCount ? t("thread.status.queueHint", formatNumber(displayedQueueCount)) : "",
        recoveryCount ? t("thread.status.submissionsHint", formatNumber(recoveryCount)) : "",
        recoverable.length ? t("composer.steer.notAppliedCount", formatNumber(recoverable.length)) : "",
      ].filter(Boolean).join("\n"),
      action: queueTargets.length > 1 && queueActions?.onWithdraw ? {
        id: "withdrawQueue", label: t(coversQueue ? "chat.pending.withdrawAll" : "chat.pending.withdrawSeen"),
        tooltip: t("thread.status.withdrawQueueHint"),
        enabled: !withdrawing,
        run: () => withdraw(queueTargets.map(({ messageId }) => messageId), () => queueActions.onWithdraw!(queueTargets)),
      } : undefined,
      feedback: queueFeedback.length > 0 && <PanelFeedback count={queueFeedback.length}
        summary={t("thread.status.failures", queueFeedback.length)}
        message={queueFeedback.map(error => error.label + " · " + error.message).join("\n")} />,
      content: <><PendingQueueDetails queued={queued} recoverable={recoverable} readOnly={backendBlocked}
          onRemove={queueActions?.onWithdraw && !withdrawing
          ? messageId => withdraw([messageId], () => queueActions.onWithdraw!(queueTargets.filter(target => target.messageId === messageId)))
          : undefined}
          onDiscard={discardSteering && !withdrawing ? async target => {
            const outcomes = await discardSteering([target]);
            if (outcomes[target.messageId] !== "withdrawn") throw new Error(t("chat.pending.editUnavailable"));
          } : undefined}
          feedbackByMessage={feedbackByMessage}
          onSteer={withdrawing ? undefined : steerInput}
          onReorder={withdrawing ? undefined : queueActions?.onReorder}
          editAction={backendBlocked || withdrawing ? undefined : queueEditAction}
          recoveryRows={[...waitingUploads?.rows ?? [], ...submission?.rows ?? []]} feedback={submission?.feedback} />
        {countedPage?.queuePage?.nextAfterCommit !== undefined && queueActions?.onLoadMore && <button
          className="thread-status-link" type="button" disabled={loadingQueuePage} onClick={() => void loadQueuePage()}>
          {t("chat.pending.loadMore")}
        </button>}
        {queuePageError && <p role="alert">{queuePageError}</p>}</>,
    });
  }
  if (questions.count > 0 || questions.removeFailed) items.push({
    id: "questions", count: questions.count, hint: t("composer.questions.hint"),
    action: questions.count > 1 ? {
      id: "clearQuestions", label: t("composer.questions.clear"), tooltip: t("thread.status.clearQuestionsHint"),
      enabled: !questions.removing, run: () => {
        const source = triggers.current.questions ?? overflow.current;
        restoreQuestionFocus.current = source ? restoreOverlayFocus(source, "questions") : undefined;
        setConfirmQuestions(true);
      },
    } : undefined,
    content: openSection === "questions" && <ComposerQuestions {...questions} onQuote={onQuoteQuestion} />,
  });
  if (teams && (teams.items.length || teams.error)) items.push({
    id: "teams", count: teams.items.length, attention: Boolean(teams.error),
    hint: [teams.error ? t("thread.status.teamsFailed") : "", t("thread.status.teamsHint")].filter(Boolean).join("\n"),
    content: <>
      {teams.error ? <p>{t("composer.operationFailed")}</p> : null}
      {teams.items.map(team => {
        const activity = [
          team.running_count && t("thread.status.teamRunning", formatNumber(team.running_count)),
          team.queued_count && t("thread.status.queueCount", formatNumber(team.queued_count)),
          team.paused_count && t("thread.status.teamPaused", formatNumber(team.paused_count)),
        ].filter(Boolean).join(" · ");
        return <TooltipButton key={team.team_id} type="button" className="thread-status-team"
          tooltip={[team.name, activity, t("thread.status.teamOpenHint")].filter(Boolean).join("\n")}
          onClick={() => teams.onOpen(team.team_id)}>
          <span>{team.name}</span>{activity ? <small>{activity}</small> : null}
          <span className="codicon codicon-chevron-right" aria-hidden="true" />
        </TooltipButton>;
      })}
    </>,
  });
  const ids = items.map(item => item.id);
  const hasTriggers = ids.some(id => id !== "queue" || !inlineQueue);
  // 按钮按第一次出现的顺序保留；被动更新不切走正在看的详情。
  const keepOpen = openSection && (ids.includes(openSection) || openSection === "system" && readingNotices);
  if (ids.length !== presentation.ids.length || ids.some(id => !presentation.ids.includes(id))
    || selected !== presentation.selected || revealQueue || (openSection && !keepOpen)) {
    const added = ids.filter(id => !presentation.ids.includes(id));
    setPresentation({ ids: [...presentation.ids.filter(id => ids.includes(id)), ...added],
      open: keepOpen ? openDetail : undefined, selected,
      revealedQueueOperationId: revealQueue ? revealQueueOperationId : presentation.revealedQueueOperationId });
  }
  useLayoutEffect(() => {
    if (stack.current) stack.current.scrollTop = 0;
  }, [presentation.open]);
  useLayoutEffect(() => {
    if (presentation.selected) (triggers.current.system ?? overflow.current)?.focus({ preventScroll: true });
  }, [presentation.selected]);
  useLayoutEffect(() => {
    const last = focused.current;
    if (!last || last.element.isConnected && !last.element.closest("[hidden]")) return;
    focused.current = undefined;
    // 只接住被删除/收起的焦点，不从外层工作台或原生菜单抢焦点。
    if (focusWasLost(last.element.ownerDocument, last.root)) {
      focusAfterRemoval(last.section);
    }
  });
  useLayoutEffect(() => {
    const element = row.current;
    const Observer = element?.ownerDocument.defaultView?.ResizeObserver;
    if (!element || !Observer) return;
    const measure = () => setSlots(Math.max(0, Math.floor((element.clientWidth - 32) / 100)));
    const observer = new Observer(measure);
    measure();
    observer.observe(element);
    return () => observer.disconnect();
  }, [hasTriggers]);
  if (!items.length && !confirmQuestions) return null;
  const priority: readonly Section[] = ["approval", "mcp-authorization", "availability", "system"];
  const orderedItems = [...priority, ...presentation.ids.filter(id => !priority.includes(id))]
    .flatMap(id => items.filter(item => item.id === id))
    .map(item => ({ ...item, title: statusTitle(item),
      icon: item.id === "availability" && item.archived ? "codicon-lock"
        : item.id === "system" && item.attention ? "codicon-warning" : sections[item.id].icon,
    }));
  const triggerItems = inlineQueue ? orderedItems.filter(item => item.id !== "queue") : orderedItems;
  const openItem = triggerItems.find(item => item.id === openSection);
  const visibleItems = showMenu && (triggerItems.length !== 1 || triggerItems[0].action)
    ? triggerItems.slice(0, slots) : triggerItems;
  const hiddenItems = triggerItems.slice(visibleItems.length);
  const overflowLabel = t("thread.status.overflow");
  const overflowAttention = hiddenItems.filter(item => item.attention);
  const overflowName = hiddenItems.length
    ? [overflowLabel, ...overflowAttention.map(item => item.title)].join(" · ")
    : t("thread.status.more", openItem?.title ?? "");
  const toggle = (id: Section) => {
    if (!availabilityScope.current || !presentation.ids.includes(id)) return;
    if (inspected) systemNotices?.onCloseHistoricalNotice?.();
    setPresentation(current => ({ ...current, open: detailSection(current.open) === id ? undefined : id }));
  };
  const guarded = (action: ChatItemMenuAction): ChatItemMenuAction => ({
    ...action, run: () => { if (canWrite()) return action.run(); },
  });
  const openMenu = (request: ChatItemMenuRequest, section?: Section) => {
    const restore = restoreOverlayFocus(request.source, section);
    showMenu?.({ ...request, onVisibilityChange: visible => { if (!visible) restore(); } });
  };
  const menu = (event: React.MouseEvent<HTMLButtonElement> | React.KeyboardEvent<HTMLButtonElement>, item: StatusItem, pointer = false) => {
    if (!showMenu || !item.action || event.defaultPrevented) return;
    event.preventDefault();
    event.stopPropagation();
    openMenu({ source: event.currentTarget, actions: [guarded(item.action)], anchor: pointer && "clientX" in event
      ? { x: event.clientX, y: event.clientY } : event.currentTarget }, item.id);
  };
  return <div className="thread-status-region" data-testid="thread-status" aria-label={t("thread.status.label")}
    onFocusCapture={event => {
      const element = event.target as HTMLElement;
      const section = element.closest<HTMLElement>("[data-status-section], [data-status-panel], [data-status-menu]")?.dataset;
      if (section) focused.current = { element, root: element.getRootNode(),
        section: (section.statusSection ?? section.statusPanel ?? (section.statusMenu || undefined)) as Section | undefined };
    }}
    onBlurCapture={event => {
      if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) focused.current = undefined;
    }}>
    {items.length > 0 && <div className="thread-status" onKeyDown={event => {
      if (!openSection || event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing
        || !event.currentTarget.contains(event.target as Node)) return;
      event.preventDefault();
      event.stopPropagation();
      if (inspected) systemNotices?.onCloseHistoricalNotice?.();
      setPresentation(current => ({ ...current, open: undefined }));
      focusAfterRemoval(openSection);
    }}>
      <div className="thread-status-stack" ref={stack}>
        {orderedItems.map(item => {
          const inline = inlineQueue && item.id === "queue";
          return <section key={item.id} id={`${panelPrefix}-${item.id}`}
            className="thread-status-detail-body" role="region" aria-label={inline ? t("chat.pending.modelWaiting") : item.title}
            data-status-panel={item.id} hidden={!inline && openSection !== item.id}>{item.content}</section>;
        })}
      </div>
      {hasTriggers && <div ref={row} className={`thread-status-row${openItem ? " has-details" : ""}`} role="group" aria-label={t("thread.status.label")}>
        {visibleItems.map(item => {
          const tip = [item.title, item.hint, showMenu && item.action ? t("thread.status.menuHint", item.action.label) : ""].filter(Boolean).join("\n");
          return <TooltipButton key={item.id} ref={node => { triggers.current[item.id] = node; }} type="button"
            data-status-section={item.id} className={`thread-status-trigger${item.attention ? " needs-attention" : ""}`}
            aria-label={item.title} tooltip={tip} aria-haspopup={showMenu && item.action ? "menu" : undefined}
            aria-expanded={openSection === item.id} aria-controls={`${panelPrefix}-${item.id}`}
            onContextMenu={event => menu(event, item, true)}
            onKeyDown={event => {
              if (event.key === "ContextMenu" || event.key === "F10" && event.shiftKey) menu(event, item);
            }}
            onClick={() => toggle(item.id)}>
            <span className={`codicon ${item.icon}`} aria-hidden="true" /><span className="thread-status-label">{item.title}</span>
          </TooltipButton>;
        })}
        {openItem?.feedback}
        {showMenu && (hiddenItems.length > 0 || openItem?.action) ? <TooltipButton ref={overflow}
          type="button" className={`composer-status-icon thread-status-more${overflowAttention.length ? " needs-attention" : ""}`}
          data-status-menu={openItem?.id ?? ""}
          aria-haspopup="menu" aria-label={overflowName} tooltip={overflowName}
          onClick={event => openMenu({
            source: event.currentTarget, anchor: event.currentTarget,
            actions: [
              ...hiddenItems.map(item => ({
                id: item.id, label: item.title, tooltip: item.hint ?? item.title,
                checked: openSection === item.id, run: () => toggle(item.id),
              })),
              ...(openItem?.action ? [{ ...guarded(openItem.action), separatorBefore: hiddenItems.length > 0 }] : []),
            ],
          }, openItem?.id)}>
          <span className="codicon codicon-ellipsis" aria-hidden="true" />
        </TooltipButton> : null}
      </div>}
      <span className="thread-status-announcement" role="status" aria-atomic={false}>
        {orderedItems.map(item => <span key={item.id}>{item.announcement ?? (inlineQueue && item.id === "queue"
          ? t("chat.pending.modelWaiting") : item.title)}{" "}</span>)}
      </span>
    </div>}
    {!backendBlocked && confirmQuestions ? <WarmActionDialog open title={t("composer.questions.clear")} description={t("thread.status.clearQuestionsConfirm")}
      confirmText={t("composer.questions.clear")} danger onClose={() => setConfirmQuestions(false)}
      onConfirm={async () => {
        if (!canWrite()) return;
        await questions.remove();
      }} /> : null}
  </div>;
}
