import React, { useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { latestThreadExecution, queuedThreadMessages, threadStatusSyncError, type ThreadStatusInput, type ThreadSystemNotice } from "../../state/threadStatus";
import QueueDetails from "../chat/pending/PendingQueueBar";
import { ChatItemMenuContext, type ChatItemMenuAction, type ChatItemMenuRequest } from "../chat/itemContextMenu";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import ComposerQuestions from "./ComposerQuestions";
import { useUserQuestions } from "../../hooks/runtime/useUserQuestions";
import type { UserQuestionOwner } from "../../api/userQuestions";
import ComposerTaskList, { composerTaskStatus, type ComposerTasks } from "./ComposerTaskList";
import { ThreadSystemNotices, noticeTitle } from "./ThreadSystemNotices";
import { observeThreadCompaction } from "../../api/session/sessions";
import type { TeamBoardSummaryDTO, ThreadCompactionStatusDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";
import TooltipButton from "../overlays/TooltipButton";
import WarmActionDialog from "../overlays/WarmActionDialog";
import ToolApprovalPanel from "./ToolApprovalPanel";
import { isLiveConversationView } from "../../state/trace/traceAggregation";
import { activityKindLabel } from "../chat/turn/activityRenderers";
import type { SubmissionRecoveryView } from "./MessageSubmissionRecovery";
import { useThreadNoticeState } from "./useThreadNoticeState";
import { listActivityNotices } from "../../api/threadNotices";
import type { ThreadActivityNotice } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import { HttpRequestError } from "../../api/http";

export interface ThreadStatusBarProps extends ThreadStatusInput {
  echoOperationId?: string;
  backendBlocked?: boolean;
  queueActions?: Pick<React.ComponentProps<typeof QueueDetails>, "onChangePolicy" | "onReorder"> & {
    onClear: () => Promise<void>;
    onRemove?: (messageId: string, operationId?: string) => Promise<void>;
  };
  queueEditAction?: React.ComponentProps<typeof QueueDetails>["editAction"];
  submission?: Pick<SubmissionRecoveryView, "rows" | "attention" | "feedback">;
  tasks?: ComposerTasks;
  teams?: { items: Pick<TeamBoardSummaryDTO, "team_id" | "name" | "running_count" | "queued_count" | "paused_count">[]; onOpen: (teamId: string) => void; error: string | null };
  threadOwner?: UserQuestionOwner;
  mcpAuthorizationHref?: string;
  historySync?: { error: string | null; onRetry: () => void; cached?: boolean };
  availability?: { message: string; archived?: boolean; action?: { label: string; run: () => void } };
  onFocusComposer?: () => void;
  onRetrySync?: () => void;
  systemNotices?: Omit<React.ComponentProps<typeof ThreadSystemNotices>, "notices" | "onDismiss"> & {
    notices?: readonly ThreadSystemNotice[]; selected?: ThreadSystemNotice;
  };
}

const sections = {
  availability: { title: "thread.status.label", icon: "codicon-warning" },
  system: { title: "thread.status.system", countTitle: "thread.status.systemCount", icon: "codicon-info" },
  tasks: { title: "thread.status.tasks", countTitle: "composer.tasks.count", icon: "codicon-checklist" },
  approval: { title: "chat.approval.title", icon: "codicon-shield" },
  "mcp-authorization": { title: "thread.status.mcpAuthorization", icon: "codicon-key" },
  queue: { title: "thread.status.queue", countTitle: "thread.status.queueTotal", icon: "codicon-list-ordered" },
  questions: { title: "composer.questions.title", countTitle: "composer.questions.count", icon: "codicon-comment-discussion" },
  teams: { title: "teams.title", countTitle: "thread.status.teamCount", icon: "codicon-organization" },
};

type Section = keyof typeof sections;
type Detail = Section | ThreadSystemNotice;

function detailSection(detail?: Detail): Section | undefined {
  return typeof detail === "object" ? "system" : detail;
}

function focusWasLost(doc: Document, root: Node): boolean {
  const Shadow = doc.defaultView?.ShadowRoot;
  return doc.activeElement === doc.body
    || Boolean(Shadow && root instanceof Shadow && doc.activeElement === root.host && !root.activeElement);
}

const NOTICE_PAGE_SIZE = 64;

type StatusItem = (
  | { id: "availability"; archived?: boolean }
  | { id: "approval" | "mcp-authorization" }
  | { id: "system" | "tasks" | "questions" | "teams"; count: number }
  | { id: "queue"; count: number; recoveryCount: number }
) & {
  hint?: string;
  announcement?: string;
  attention?: boolean;
  content: React.ReactNode;
  action?: ChatItemMenuAction;
};

function statusTitle(item: StatusItem): string {
  const section = sections[item.id];
  const counted = "count" in item && "countTitle" in section && (item.count > 0 || item.id === "questions")
    ? t(section.countTitle, formatNumber(item.count)) : "";
  if (item.id === "queue" && item.recoveryCount > 0) {
    const recovery = t("thread.status.submissionCount", formatNumber(item.recoveryCount));
    return counted ? `${counted} · ${recovery}` : recovery;
  }
  return counted || t(section.title);
}

/** 只组合既有 owner 的展示事实与操作，不注册轮询或保存业务状态。 */
export default function ThreadStatusBar({ queueActions: queue, queueEditAction, submission, tasks, teams, threadOwner, mcpAuthorizationHref, historySync, availability, systemNotices, onFocusComposer, onRetrySync, backendBlocked = false, echoOperationId, ...input }: ThreadStatusBarProps) {
  const queueActions = backendBlocked ? undefined : queue;
  const availabilityScope = useMemo(() => ({ current: false }), [backendBlocked]);
  useLayoutEffect(() => {
    availabilityScope.current = true;
    return () => { availabilityScope.current = false; };
  }, [availabilityScope]);
  const canWrite = () => availabilityScope.current && !backendBlocked;
  const [withdrawal, setWithdrawal] = useState<{
    scope: typeof availabilityScope; ids: readonly string[]; error?: { message: string; uncertain: boolean };
  }>();
  const currentWithdrawal = withdrawal?.scope === availabilityScope ? withdrawal : undefined;
  const withdrawing = Boolean(currentWithdrawal?.ids.length);
  const queueError = currentWithdrawal?.error;
  const queued = queuedThreadMessages(input.conversations).filter(item =>
    (!echoOperationId || item.queueOperationId !== echoOperationId)
    && !currentWithdrawal?.ids.includes(item.userMessage?.message_id ?? ""));
  const report = useContext(ComposerDiagnosticsContext);
  const showMenu = useContext(ChatItemMenuContext);
  const [confirmQuestions, setConfirmQuestions] = useState(false);
  const [noticePage, setNoticePage] = useState(0);
  const withdraw = async (ids: readonly string[], run: () => Promise<void>) => {
    if (withdrawing || !canWrite()) return;
    const attempt = { scope: availabilityScope, ids };
    setWithdrawal(attempt);
    try {
      await run();
      setWithdrawal(current => current === attempt ? undefined : current);
    } catch (error) {
      const message = errorMessage(error);
      report(message);
      setWithdrawal(current => current === attempt && canWrite() ? {
        scope: availabilityScope, ids: [], error: { message, uncertain: !(error instanceof HttpRequestError && error.status < 500) },
      } : current);
    }
  };
  const [presentation, setPresentation] = useState<{
    ids: Section[]; open?: Detail; selected?: ThreadSystemNotice;
  }>({ ids: [] });
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(() => new Set());
  const selected = systemNotices?.selected;
  const reveal = selected && selected !== presentation.selected;
  const openDetail = reveal ? selected : typeof presentation.open === "object" && presentation.open !== selected
    ? "system" : presentation.open;
  const openSection = detailSection(openDetail);
  const questions = useUserQuestions(backendBlocked ? undefined : threadOwner, openSection === "questions", report);
  useEffect(() => { if (backendBlocked) setConfirmQuestions(false); }, [backendBlocked]);
  const { port, workspaceKey, sessionId, threadId } = backendBlocked ? {} : threadOwner ?? {};
  const [compactionSnapshot, setCompactionSnapshot] = useState<{
    workspaceKey: string; status: ThreadCompactionStatusDTO;
  }>();
  useEffect(() => {
    setCompactionSnapshot(undefined);
    if (!input.active || port === undefined || !workspaceKey || !sessionId || !threadId) return;
    const controller = new AbortController();
    void observeThreadCompaction(port, workspaceKey, sessionId, threadId, controller.signal, status => {
      if (!controller.signal.aborted) setCompactionSnapshot(status.status === "failed" ? { workspaceKey, status } : undefined);
    }).catch(error => {
      if (!controller.signal.aborted) {
        setCompactionSnapshot(undefined);
        report(errorMessage(error));
      }
    });
    return () => controller.abort();
  }, [input.active, port, workspaceKey, sessionId, threadId, report]);
  const compaction = input.active && compactionSnapshot && compactionSnapshot.workspaceKey === workspaceKey
    && compactionSnapshot.status.session_id === sessionId && compactionSnapshot.status.thread_id === threadId
    ? compactionSnapshot.status : undefined;
  const syncError = historySync?.error ?? threadStatusSyncError(input);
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
    id: "availability", archived: availability.archived, attention: true,
    hint: availability.message, announcement: availability.message,
    content: <><p>{availability.message}</p>{availability.action && <button type="button" className="thread-status-link"
      onClick={availability.action.run}>{availability.action.label}</button>}</>,
  });
  const focused = useRef<{ element: HTMLElement; root: Node; section?: Section }>();
  const focusAfterRemoval = (section?: Section) => {
    const button = (section && triggers.current[section]) || overflow.current || (section && Object.values(triggers.current).find(Boolean));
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
  const coldTurn = !stream?.turnStreamId && !input.timeline?.restoredFromCache && latest?.turnId === input.timeline?.latestTurn?.turn_id
    && latest?.executionId === (input.timeline?.latestTurn?.execution_id ?? undefined) ? input.timeline?.latestTurn : undefined;
  const coldTurnId = coldTurn?.turn_id;
  const coldExecutionId = coldTurn?.execution_id ?? undefined;
  const activitySource = useMemo(() => input.active && port !== undefined && workspaceKey && sessionId && threadId && coldTurnId
    ? { owner: { port, workspaceKey, sessionId, threadId }, turn_id: coldTurnId, execution_id: coldExecutionId } : undefined,
  [input.active, port, workspaceKey, sessionId, threadId, coldTurnId, coldExecutionId]);
  const [activityState, setActivityState] = useState<{
    source: typeof activitySource; items: ThreadActivityNotice[];
    nextAfter?: string | null; loading?: boolean; error?: string;
  }>();
  const coldActivities = activityState?.source === activitySource ? activityState : undefined;
  const activityRequest = useRef<AbortController>();
  const loadActivities = useCallback(async (after?: string, advance = false) => {
    if (!activitySource) return;
    activityRequest.current?.abort();
    const request = new AbortController();
    activityRequest.current = request;
    setActivityState(previous => ({ source: activitySource, items: after && previous?.source === activitySource ? previous.items : [],
      nextAfter: after, loading: true }));
    try {
      const result = await listActivityNotices(activitySource.owner, after ? { after } : activitySource, request.signal);
      if (request.signal.aborted) return;
      setActivityState(previous => ({ source: activitySource,
        items: after && previous?.source === activitySource ? [...previous.items, ...result.items] : result.items,
        nextAfter: result.next_after }));
      if (advance) setNoticePage(page => page + 1);
    } catch (error) {
      if (!request.signal.aborted) setActivityState(previous => previous?.source === activitySource
        ? { ...previous, loading: false, error: errorMessage(error) } : previous);
    }
  }, [activitySource]);
  useLayoutEffect(() => { setNoticePage(0); }, [activitySource, stream?.turnStreamId]);
  useEffect(() => {
    void loadActivities();
    return () => activityRequest.current?.abort();
  }, [loadActivities]);
  const nextActivity = coldActivities?.nextAfter;
  const activityNotices = stream?.turnStreamId && stream.activities
    ? stream.activities.slice().reverse().flatMap(activity =>
      activity.kind !== "context.compaction" && (activity.status === "failed" || activity.status === "unknown")
        && !(stream.streamStatus === "failed" && activity.settled_by_stream_failure)
        ? [{ notice_id: `activity:${stream.turnStreamId}:${activity.activity_id}`, kind: activity.kind, status: activity.status,
          message: activity.summary ?? activity.detail_error }]
        : [])
    : coldActivities?.items ?? [];
  for (const activity of activityNotices) {
    sources.push({ id: activity.notice_id, sharedId: activity.notice_id, kind: "activity",
      message: activity.message ?? t("chat.activity.noResult"),
      hint: `${activityKindLabel(activity.kind)} · ${t(activity.status === "failed" ? "chat.activity.failed" : "chat.activity.unknown")}` });
  }

  if (compaction?.status === "failed" && compaction.task_id && compaction.attempt != null) {
    const id = `compaction:${compaction.task_id}:${compaction.attempt}`;
    sources.push({ id, sharedId: id, kind: "compaction", message: compaction.error ?? "" });
  }
  // 只提示已确认的同步失败；普通重连和摘要准备不是用户待办。
  const visibleSyncError = historySync?.error ?? input.syncError;
  if (visibleSyncError && !availability) {
    const kind = historySync ? "history-sync" : "execution-sync";
    sources.push({ id: `${kind}:${visibleSyncError}`, kind, message: visibleSyncError,
      onRetry: historySync?.onRetry ?? onRetrySync, hint: historySync?.cached ? t("thread.status.cached") : undefined });
  } else if (historySync?.cached && !availability) {
    sources.push({ id: "history-cache", kind: "feedback", message: t("thread.status.cached") });
  }
  const sharedSources = [...new Set(sources.flatMap(notice => notice.sharedId ? [notice.sharedId] : []))];
  const pages = Math.ceil(sharedSources.length / NOTICE_PAGE_SIZE);
  const page = Math.min(noticePage, Math.max(0, pages - 1));
  const sharedPage = sharedSources.slice(page * NOTICE_PAGE_SIZE, (page + 1) * NOTICE_PAGE_SIZE);
  const loadMoreActivities = () => void loadActivities(nextActivity ?? undefined, Boolean(nextActivity && sharedPage.length === NOTICE_PAGE_SIZE));
  const shared = useThreadNoticeState(input.active && !backendBlocked ? threadOwner : undefined, sharedPage);
  if (dismissed.size) {
    const present = new Set(sources.filter(notice => !notice.sharedId).map(notice => notice.id));
    const remaining = [...dismissed].filter(id => present.has(id));
    if (remaining.length !== dismissed.size) setDismissed(new Set(remaining));
  }
  const notices = [...new Map(sources.map(notice => [notice.sharedId ?? notice.id, notice])).values()].filter(notice =>
    notice.sharedId ? shared.ready && sharedPage.includes(notice.sharedId) && !shared.acknowledged.has(notice.sharedId)
      : !dismissed.has(notice.id));
  const inspected = typeof openDetail === "object" ? openDetail : undefined;
  const historical = inspected && !notices.some(notice => notice.id === inspected.id) ? inspected : undefined;
  const shownNotices = historical ? [historical, ...notices] : notices;
  const dismiss = (ids: readonly string[]) => {
    const targets = notices.filter(notice => ids.includes(notice.id));
    if (targets.some(notice => notice.sharedId) && canWrite()) {
      shared.dismiss(targets.flatMap(notice => notice.sharedId ? [notice.sharedId] : []));
    }
    const local = targets.filter(notice => !notice.sharedId);
    for (const notice of local) notice.onDismiss?.();
    const ephemeral = local.filter(notice => !notice.onDismiss).map(notice => notice.id);
    if (ephemeral.length) setDismissed(current => new Set([...current, ...ephemeral]));
  };
  const noticeFailure = notices.find(notice => notice.kind !== "feedback");
  const noticeSummary = noticeFailure
    ? [noticeTitle(noticeFailure), notices.length === 1 ? failureSummary(noticeFailure.message) : "", noticeFailure.hint].filter(Boolean).join("\n")
    : notices.length === 1 ? notices[0].message : "";
  const sharedVisible = notices.filter(notice => notice.sharedId);
  const activityError = coldActivities?.error;
  if (shownNotices.length || shared.error || activityError || pages > 1 || nextActivity) items.push({
    id: "system", count: notices.length, attention: Boolean(noticeFailure || shared.error || activityError),
    hint: [noticeSummary, t("thread.status.systemHint")].filter(Boolean).join("\n"),
    action: sharedVisible.length > 1 && !backendBlocked ? {
      id: "clearNotices", label: t("thread.status.clearNotices"), tooltip: t("thread.status.clearNoticesHint"),
      run: () => dismiss(sharedVisible.map(notice => notice.id)),
    } : undefined,
    content: <>{shared.error && <p role="alert">{shared.error} <button className="thread-status-link" type="button" onClick={shared.retry}>{t("thread.status.refresh")}</button></p>}
      <ThreadSystemNotices notices={shownNotices} historicalId={historical?.id} onLocate={systemNotices?.onLocate}
      onPickModel={systemNotices?.onPickModel} onInspectContext={systemNotices?.onInspectContext}
      onRefreshExecution={systemNotices?.onRefreshExecution} onDismiss={id => dismiss([id])}
      retryExecution={backendBlocked ? undefined : systemNotices?.retryExecution} />
      {(pages > 1 || nextActivity) && <div className="thread-system-notice-actions">
        {pages > 1 && <button className="thread-status-link" type="button" disabled={page === 0} onClick={() => setNoticePage(page - 1)}>{t("thread.status.previousNotices")}</button>}
        <button className="thread-status-link" type="button" disabled={page + 1 >= pages && (!nextActivity || coldActivities?.loading)}
          onClick={page + 1 < pages ? () => setNoticePage(page + 1) : loadMoreActivities}>{t("thread.status.nextNotices")}</button>
      </div>}
      {activityError && <p role="alert">{activityError} <button className="thread-status-link" type="button" onClick={loadMoreActivities}>{t("thread.status.refresh")}</button></p>}</>,
  });
  if (tasks && (tasks.items.length || tasks.error)) items.push({
    id: "tasks", count: tasks.items.length, attention: Boolean(tasks.error),
    hint: [tasks.error ? t("thread.status.tasksFailed") : tasks.items.length === 1 ? composerTaskStatus(tasks.items[0]) : "", t("thread.status.tasksHint")].filter(Boolean).join("\n"),
    action: backendBlocked ? undefined : { id: "manageTasks", label: t("composer.tasks.manage"), tooltip: t("thread.status.manageTasksHint"), run: tasks.onManage },
    content: <ComposerTaskList {...tasks} disabled={backendBlocked} />,
  });
  // 等待事件和恢复快照是唯一入口；空闲 Thread 不读取审批。
  const approvalWaits = !input.active ? [] : input.conversations.flatMap(conversation =>
    conversation.sessionId === sessionId && conversation.threadId === threadId
      && isLiveConversationView(conversation) && conversation.status === "running"
      ? (conversation.messageStream?.activities ?? [])
        .filter(activity => activity.kind === "approval.wait" && (activity.status === "running" || activity.status === "waiting"))
        .map(activity => [conversation.jobId, activity.activity_id])
      : []);
  if (approvalWaits.length && port !== undefined && workspaceKey && sessionId && threadId) items.push({
    id: "approval", hint: t("chat.approval.panel"), announcement: t("chat.approval.waiting"), attention: true,
    content: <ToolApprovalPanel key={JSON.stringify([port, workspaceKey, sessionId, threadId, approvalWaits])}
      apiPort={port} workspaceId={workspaceKey} sessionId={sessionId} threadId={threadId} disabled={backendBlocked} />,
  });
  if (mcpAuthorizationHref && !backendBlocked) {
    const message = t("thread.status.mcpAuthorizationRequired");
    items.push({
      id: "mcp-authorization", attention: true,
      hint: message, announcement: message,
      content: <><p>{message}</p><a className="thread-status-link" target="_blank" rel="noopener noreferrer"
        href={mcpAuthorizationHref}>{t("thread.status.openMcpAuthorization")}</a></>,
    });
  }
  const recoveryCount = submission?.rows.length ?? 0;
  if (queued.length || recoveryCount || queueError) {
    const submissionNeedsAttention = Boolean(recoveryCount && submission?.attention);
    const withdrawalStatus = t(queueError?.uncertain ? "thread.status.withdrawUnknown" : "thread.status.withdrawFailed");
    items.push({
      id: "queue", count: queued.length, recoveryCount, attention: submissionNeedsAttention || Boolean(queueError),
      announcement: !queued.length && !recoveryCount ? withdrawalStatus : undefined,
      hint: [
        queueError ? `${withdrawalStatus}: ${queueError.message}` : "",
        queued.length ? t("thread.status.queueHint", formatNumber(queued.length)) : "",
        recoveryCount ? t("thread.status.submissionsHint", formatNumber(recoveryCount)) : "",
      ].filter(Boolean).join("\n"),
      action: queued.length > 1 && queueActions ? {
        id: "withdrawQueue", label: t("chat.pending.withdrawAll"), tooltip: t("thread.status.withdrawQueueHint"),
        enabled: !withdrawing,
        run: () => withdraw(queued.flatMap(item => item.userMessage ? [item.userMessage.message_id] : []), queueActions.onClear),
      } : undefined,
      content: <>{queueError && <p role="alert"><strong>{withdrawalStatus}</strong> {queueError.message}</p>}
        <QueueDetails conversations={queued} readOnly={backendBlocked} onRemove={queueActions?.onRemove && !withdrawing
          ? messageId => withdraw([messageId], () => queueActions.onRemove!(messageId,
            queued.find(item => item.userMessage?.message_id === messageId)?.queueOperationId)) : undefined}
          onChangePolicy={withdrawing ? undefined : queueActions?.onChangePolicy}
          onReorder={withdrawing ? undefined : queueActions?.onReorder}
          editAction={backendBlocked || withdrawing ? undefined : queueEditAction}
          recoveryRows={submission?.rows} feedback={submission?.feedback} /></>,
    });
  }
  if (questions.count > 0 || questions.removeFailed) items.push({
    id: "questions", count: questions.count, hint: t("composer.questions.hint"),
    action: questions.count > 1 ? {
      id: "clearQuestions", label: t("composer.questions.clear"), tooltip: t("thread.status.clearQuestionsHint"),
      enabled: !questions.removing, run: () => setConfirmQuestions(true),
    } : undefined,
    content: openSection === "questions" && <ComposerQuestions {...questions} />,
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
  // 按钮按第一次出现的顺序保留；被动更新不切走正在看的详情。
  if (ids.length !== presentation.ids.length || ids.some(id => !presentation.ids.includes(id))
    || selected !== presentation.selected) {
    const added = ids.filter(id => !presentation.ids.includes(id));
    setPresentation({ ids: [...presentation.ids.filter(id => ids.includes(id)), ...added],
      open: openSection && ids.includes(openSection) ? openDetail : undefined, selected });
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
    const measure = () => setSlots(Math.max(1, Math.floor((element.clientWidth - 32) / 100)));
    const observer = new Observer(measure);
    measure();
    observer.observe(element);
    return () => observer.disconnect();
  }, [Boolean(items.length)]);
  if (!items.length && !confirmQuestions) return null;
  const priority: readonly Section[] = ["approval", "mcp-authorization", "availability", "system"];
  const orderedItems = [...priority, ...presentation.ids.filter(id => !priority.includes(id))]
    .flatMap(id => items.filter(item => item.id === id))
    .map(item => ({ ...item, title: statusTitle(item),
      icon: item.id === "availability" && item.archived ? "codicon-lock"
        : item.id === "system" && item.attention ? "codicon-warning" : sections[item.id].icon,
    }));
  const openItem = orderedItems.find(item => item.id === openSection);
  const visibleItems = showMenu ? orderedItems.slice(0, Math.max(slots,
    orderedItems.filter(item => item.id === "approval" || item.id === "mcp-authorization").length)) : orderedItems;
  const hiddenItems = orderedItems.slice(visibleItems.length);
  const overflowLabel = t("thread.status.overflow");
  const toggle = (id: Section) => setPresentation(current => availabilityScope.current && current.ids.includes(id)
    ? { ...current, open: detailSection(current.open) === id ? undefined : id } : current);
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
      setPresentation(current => ({ ...current, open: undefined }));
      focusAfterRemoval(openSection);
    }}>
      <div className="thread-status-stack" ref={stack}>
        {orderedItems.map(item => <section key={item.id} id={`${panelPrefix}-${item.id}`}
          className="thread-status-detail-body" role="region" aria-label={item.title}
          data-status-panel={item.id} hidden={openSection !== item.id}>{item.content}</section>)}
      </div>
      <div ref={row} className={`thread-status-row${openItem ? " has-details" : ""}`} role="group" aria-label={t("thread.status.label")}>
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
        {showMenu && (hiddenItems.length > 0 || openItem?.action) ? <TooltipButton ref={overflow}
          type="button" className="composer-status-icon thread-status-more"
          data-status-menu={openItem?.id ?? ""}
          aria-haspopup="menu" aria-label={hiddenItems.length ? overflowLabel : t("thread.status.more", openItem?.title ?? "")}
          tooltip={hiddenItems.length ? overflowLabel : t("thread.status.more", openItem?.title ?? "")}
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
      </div>
      <span className="thread-status-announcement" role="status">
        {orderedItems.map(item => item.announcement ?? item.title).join(" · ")}
      </span>
    </div>}
    {!backendBlocked && confirmQuestions ? <WarmActionDialog open title={t("composer.questions.clear")} description={t("thread.status.clearQuestionsConfirm")}
      confirmText={t("composer.questions.clear")} danger onClose={() => setConfirmQuestions(false)}
      onConfirm={async () => {
        if (!canWrite()) return;
        const source = triggers.current.questions ?? overflow.current;
        const restore = source && restoreOverlayFocus(source, "questions");
        await questions.remove();
        restore?.();
      }} /> : null}
  </div>;
}
