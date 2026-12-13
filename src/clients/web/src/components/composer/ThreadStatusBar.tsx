import React, { useContext, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { latestThreadExecution, queuedThreadMessages, threadStatusSyncError, type ThreadStatusInput, type ThreadSystemNotice } from "../../state/threadStatus";
import QueueDetails from "../chat/pending/PendingQueueBar";
import { ChatItemMenuContext, type ChatItemMenuAction } from "../chat/itemContextMenu";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import ComposerQuestions from "./ComposerQuestions";
import { useUserQuestions } from "../../hooks/runtime/useUserQuestions";
import type { UserQuestionOwner } from "../../api/userQuestions";
import type { ChildThreadList } from "../../types/backend";
import ComposerTaskList, { composerTaskStatus, type ComposerTasks } from "./ComposerTaskList";
import { ThreadSystemNotices, noticeTitle } from "./ThreadSystemNotices";
import { observeThreadCompaction } from "../../api/session/sessions";
import type { ThreadCompactionStatusDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";
import TooltipButton from "../overlays/TooltipButton";
import WarmActionDialog from "../overlays/WarmActionDialog";
import ToolApprovalPanel from "./ToolApprovalPanel";
import { isLiveConversationView } from "../../state/trace/traceAggregation";
import { activityKindLabel } from "../chat/turn/activityRenderers";
import type { SubmissionRecoveryView } from "./MessageSubmissionRecovery";

export interface ThreadStatusBarProps extends ThreadStatusInput {
  echoOperationId?: string;
  backendBlocked?: boolean;
  queueActions?: Pick<React.ComponentProps<typeof QueueDetails>, "onRemove" | "onChangePolicy" | "onReorder"> & { onClear: () => Promise<void> };
  queueEditAction?: React.ComponentProps<typeof QueueDetails>["editAction"];
  submission?: Pick<SubmissionRecoveryView, "rows" | "attention" | "feedback">;
  tasks?: ComposerTasks;
  teams?: { items: Pick<ChildThreadList["teams"][number], "team_id" | "name" | "running_count" | "queued_count" | "paused_count">[]; onOpen: (teamId: string) => void; error: string | null };
  threadOwner?: UserQuestionOwner;
  mcpAuthorizationHref?: string;
  historySync?: { error: string | null; onRetry: () => void; cached?: boolean };
  onFocusComposer?: () => void;
  onRetrySync?: () => void;
  systemNotices?: Omit<React.ComponentProps<typeof ThreadSystemNotices>, "notices" | "onDismiss"> & {
    notices?: readonly ThreadSystemNotice[]; selected?: ThreadSystemNotice;
  };
}

type Section = "tasks" | "queue" | "questions" | "teams" | "system" | "approval" | "mcp-authorization";

interface StatusItem {
  id: Section;
  label: string;
  icon: string;
  hint?: string;
  attention?: boolean;
  content: React.ReactNode;
  action?: ChatItemMenuAction;
}

/** 只组合既有 owner 的展示事实与操作，不注册轮询或保存业务状态。 */
export default function ThreadStatusBar({ queueActions: queue, queueEditAction, submission, tasks, teams, threadOwner, mcpAuthorizationHref, historySync, systemNotices, onFocusComposer, onRetrySync, backendBlocked, echoOperationId, ...input }: ThreadStatusBarProps) {
  const queueActions = backendBlocked ? undefined : queue;
  const backendBlockedRef = useRef(backendBlocked);
  backendBlockedRef.current = backendBlocked;
  const queued = queuedThreadMessages(input.conversations).filter(item =>
    !echoOperationId || item.queueOperationId !== echoOperationId);
  const report = useContext(ComposerDiagnosticsContext);
  const showMenu = useContext(ChatItemMenuContext);
  const [confirmQuestions, setConfirmQuestions] = useState(false);
  const [queueOperation, setQueueOperation] = useState<"clearing" | "failed">();
  const [presentation, setPresentation] = useState<{
    ids: Section[]; open?: Section; selected?: ThreadSystemNotice; dismissed: ReadonlySet<string>;
  }>({ ids: [], dismissed: new Set() });
  const questions = useUserQuestions(backendBlocked ? undefined : threadOwner, presentation.open === "questions", report);
  useEffect(() => { if (backendBlocked) setConfirmQuestions(false); }, [backendBlocked]);
  const { port, workspaceKey, sessionId, threadId } = threadOwner ?? {};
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
  useEffect(() => { if (teams?.error) report(`${t("child.teams")}: ${teams.error}`); }, [report, teams?.error]);
  const panelPrefix = useId();
  const stack = useRef<HTMLDivElement>(null);
  const triggers = useRef<Partial<Record<Section, HTMLButtonElement | null>>>({});
  const items: StatusItem[] = [];
  const focused = useRef<{ element: HTMLElement; section: Section; root: Node }>();
  const focusAfterRemoval = (section: Section) => {
    const button = triggers.current[section] ?? Object.values(triggers.current).find(Boolean);
    if (button) button.focus({ preventScroll: true });
    else onFocusComposer?.();
  };
  const sources = [...(systemNotices?.notices ?? [])];
  const latest = latestThreadExecution(input.conversations, Boolean(input.timeline?.hasAfter));
  for (const activity of latest?.messageStream?.activities ?? []) {
    // 压缩由上面的 Thread 状态快照负责，不为同一个错误建立第二条提示。
    if (activity.kind === "context.compaction" || (activity.status !== "failed" && activity.status !== "unknown")) continue;
    sources.push({ id: `activity:${latest?.jobId}:${activity.activity_id}`, kind: "activity",
      message: activity.summary ?? activity.detail_error ?? t("chat.activity.noResult"),
      hint: `${activityKindLabel(activity.kind)} · ${t(activity.status === "failed" ? "chat.activity.failed" : "chat.activity.unknown")}` });
  }

  if (compaction?.status === "failed") sources.push({
    id: `compaction:${compaction.task_id}`, kind: "compaction", message: compaction.error ?? "",
  });
  // 只提示已确认的同步失败；普通重连和摘要准备不是用户待办。
  const visibleSyncError = historySync?.error ?? input.syncError;
  if (visibleSyncError) {
    const kind = historySync ? "history-sync" : "execution-sync";
    sources.push({ id: `${kind}:${visibleSyncError}`, kind, message: visibleSyncError,
      onRetry: historySync?.onRetry ?? onRetrySync, hint: historySync?.cached ? t("thread.status.cached") : undefined });
  } else if (historySync?.cached) {
    sources.push({ id: "history-cache", kind: "feedback", message: t("thread.status.cached") });
  }
  const selected = systemNotices?.selected;
  const reveal = selected && selected !== presentation.selected;
  const dismissed = [...presentation.dismissed].filter(id => sources.some(notice => notice.id === id));
  const notices = sources.filter(notice => !presentation.dismissed.has(notice.id) || reveal && notice.id === selected.id);
  const dismiss = (ids: readonly string[]) => {
    for (const notice of notices) if (ids.includes(notice.id)) notice.onDismiss?.();
    setPresentation(current => ({
      ...current, dismissed: new Set(sources.filter(notice => !notice.onDismiss
        && (ids.includes(notice.id) || current.dismissed.has(notice.id))).map(notice => notice.id)),
    }));
  };
  const noticeFailure = notices.find(notice => notice.kind !== "feedback");
  const noticeSummary = noticeFailure
    ? [noticeTitle(noticeFailure), notices.length === 1 ? failureSummary(noticeFailure.message) : "", noticeFailure.hint].filter(Boolean).join("\n")
    : notices.length === 1 ? notices[0].message : "";
  if (notices.length) items.push({
    id: "system", icon: noticeFailure ? "codicon-warning" : "codicon-info", attention: Boolean(noticeFailure),
    label: t("thread.status.systemCount", formatNumber(notices.length)),
    hint: [noticeSummary, t("thread.status.systemHint")].filter(Boolean).join("\n"),
    action: notices.length > 1 ? {
      id: "clearNotices", label: t("thread.status.clearNotices"), tooltip: t("thread.status.clearNoticesHint"),
      run: () => dismiss(notices.map(notice => notice.id)),
    } : undefined,
    content: <ThreadSystemNotices notices={notices} onLocate={systemNotices?.onLocate}
      onPickModel={systemNotices?.onPickModel} onInspectContext={systemNotices?.onInspectContext}
      onRefreshExecution={systemNotices?.onRefreshExecution} onDismiss={id => dismiss([id])}
      retryExecution={backendBlocked ? undefined : systemNotices?.retryExecution} />,
  });
  if (tasks && (tasks.items.length || tasks.error)) items.push({
    id: "tasks", icon: "codicon-checklist", attention: Boolean(tasks.error),
    label: tasks.items.length ? t("composer.tasks.count", formatNumber(tasks.items.length)) : t("thread.status.tasks"),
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
    id: "approval", label: t("thread.status.approval"), hint: t("chat.approval.panel"), icon: "codicon-shield", attention: true,
    content: <ToolApprovalPanel key={JSON.stringify([port, workspaceKey, sessionId, threadId, approvalWaits])}
      apiPort={port} workspaceId={workspaceKey} sessionId={sessionId} threadId={threadId} disabled={backendBlocked} />,
  });
  if (mcpAuthorizationHref && !backendBlocked) items.push({
    id: "mcp-authorization", label: t("thread.status.mcpAuthorization"), icon: "codicon-key", attention: true,
    content: <a className="thread-status-link" target="_blank" rel="noopener noreferrer"
      href={mcpAuthorizationHref}>{t("thread.status.openMcpAuthorization")}</a>,
  });
  const recoveryCount = submission?.rows.length ?? 0;
  if (queued.length || recoveryCount) {
    const submissionNeedsAttention = Boolean(recoveryCount && submission?.attention);
    items.push({
      id: "queue", icon: "codicon-list-ordered", attention: submissionNeedsAttention || queueOperation === "failed",
      label: [queued.length ? t("thread.status.queueTotal", formatNumber(queued.length)) : "",
        recoveryCount ? t("thread.status.submissionCount", formatNumber(recoveryCount)) : ""].filter(Boolean).join(" · "),
      hint: [
        queueOperation === "failed" ? t("thread.status.withdrawFailed") : "",
        queued.length ? t("thread.status.queueHint", formatNumber(queued.length)) : "",
        recoveryCount ? t("thread.status.submissionsHint", formatNumber(recoveryCount)) : "",
      ].filter(Boolean).join("\n"),
      action: queued.length > 1 && queueActions ? {
        id: "withdrawQueue", label: t("chat.pending.withdrawAll"), tooltip: t("thread.status.withdrawQueueHint"),
        enabled: queueOperation !== "clearing",
        run: async () => {
          setQueueOperation("clearing");
          try { await queueActions.onClear(); setQueueOperation(undefined); }
          catch (error) { report(errorMessage(error)); setQueueOperation("failed"); }
        },
      } : undefined,
      content: <QueueDetails conversations={queued} onRemove={queueActions?.onRemove}
        onChangePolicy={queueActions?.onChangePolicy} onReorder={queueActions?.onReorder}
        editAction={queueEditAction}
        recoveryRows={submission?.rows} feedback={submission?.feedback} />,
    });
  }
  if (questions.count > 0) items.push({
    id: "questions", label: t("composer.questions.count", formatNumber(questions.count)),
    hint: t("composer.questions.hint"), icon: "codicon-comment-discussion",
    action: questions.count > 1 ? {
      id: "clearQuestions", label: t("composer.questions.clear"), tooltip: t("thread.status.clearQuestionsHint"),
      enabled: !questions.removing, run: () => setConfirmQuestions(true),
    } : undefined,
    content: presentation.open === "questions" && <ComposerQuestions {...questions} />,
  });
  if (teams && (teams.items.length || teams.error)) items.push({
    id: "teams", icon: "codicon-organization", attention: Boolean(teams.error),
    label: teams.items.length ? t("thread.status.teamCount", formatNumber(teams.items.length)) : t("child.teams"),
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
    || selected !== presentation.selected || dismissed.length !== presentation.dismissed.size) {
    const added = ids.filter(id => !presentation.ids.includes(id));
    const suggested = added.includes("approval") ? "approval"
      : !presentation.open && added.includes("queue") ? "queue" : undefined;
    const open = reveal && ids.includes("system") ? "system"
      : presentation.open && ids.includes(presentation.open) ? presentation.open
        : suggested;
    setPresentation({ ids: [...presentation.ids.filter(id => ids.includes(id)), ...added], open, selected,
      dismissed: new Set(reveal ? dismissed.filter(id => id !== selected.id) : dismissed) });
  }
  const openItem = items.find(item => item.id === presentation.open);
  useLayoutEffect(() => {
    if (stack.current) stack.current.scrollTop = 0;
  }, [presentation.open]);
  useLayoutEffect(() => {
    if (presentation.selected) triggers.current.system?.focus({ preventScroll: true });
  }, [presentation.selected]);
  useLayoutEffect(() => {
    const last = focused.current;
    if (!last || last.element.isConnected && !last.element.closest("[hidden]")) return;
    focused.current = undefined;
    const doc = last.element.ownerDocument;
    const root = last.root;
    // 只接住被删除/收起的焦点，不从外层工作台或原生菜单抢焦点。
    if (doc.activeElement === doc.body || (root instanceof ShadowRoot && doc.activeElement === root.host && !root.activeElement)) {
      focusAfterRemoval(last.section);
    }
  });
  if (!items.length) return null;
  const orderedItems = (ids.includes("system") ? ["system", ...presentation.ids.filter(id => id !== "system")] : presentation.ids)
    .flatMap(id => items.filter(item => item.id === id));
  const menu = (event: React.MouseEvent<HTMLButtonElement> | React.KeyboardEvent<HTMLButtonElement>, item: StatusItem, pointer = false) => {
    if (!showMenu || !item.action || event.defaultPrevented) return;
    event.preventDefault();
    event.stopPropagation();
    const action = item.action;
    showMenu({ source: event.currentTarget, actions: [{ ...action, run: () => {
      if (!backendBlockedRef.current || item.id === "system") return action.run();
    } }], anchor: pointer && "clientX" in event
      ? { x: event.clientX, y: event.clientY } : event.currentTarget });
  };
  return <div className="thread-status-region" data-testid="thread-status" aria-label={t("thread.status.label")}
    onFocusCapture={event => {
      const section = (event.target as HTMLElement).closest<HTMLElement>("[data-status-section], [data-status-panel], [data-status-menu]")?.dataset;
      const id = section?.statusSection ?? section?.statusPanel ?? section?.statusMenu;
      if (id) focused.current = { element: event.target as HTMLElement, section: id as Section, root: event.currentTarget.getRootNode() };
    }}>
    <div className="thread-status">
      <div className="thread-status-stack" ref={stack}>
        {orderedItems.map(item => <section key={item.id} id={`${panelPrefix}-${item.id}`}
          className="thread-status-detail-body" role="region" aria-label={item.label}
          data-status-panel={item.id} hidden={presentation.open !== item.id}
          onKeyDown={event => {
            if (event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing) return;
            event.preventDefault(); event.stopPropagation();
            setPresentation(current => ({ ...current, open: undefined }));
            triggers.current[item.id]?.focus({ preventScroll: true });
          }}>{item.content}</section>)}
      </div>
      <div className={`thread-status-row${openItem ? " has-details" : ""}`} role="group" aria-label={t("thread.status.label")}>
        {orderedItems.map(item => {
          const tip = [item.label, item.hint, showMenu && item.action ? t("thread.status.menuHint", item.action.label) : ""].filter(Boolean).join("\n");
          return <TooltipButton key={item.id} ref={node => { triggers.current[item.id] = node; }} type="button"
            data-status-section={item.id} className={`thread-status-trigger${item.attention ? " needs-attention" : ""}`}
            aria-label={item.label} tooltip={tip} aria-haspopup={showMenu && item.action ? "menu" : undefined}
            aria-expanded={presentation.open === item.id} aria-controls={`${panelPrefix}-${item.id}`}
            onContextMenu={event => menu(event, item, true)}
            onKeyDown={event => {
              if (event.key === "ContextMenu" || event.key === "F10" && event.shiftKey) menu(event, item);
            }}
            onClick={() => setPresentation(current => ({ ...current, open: current.open === item.id ? undefined : item.id }))}>
            <span className={`codicon ${item.icon}`} aria-hidden="true" /><span className="thread-status-label">{item.label}</span>
          </TooltipButton>;
        })}
        {showMenu && openItem?.action ? <TooltipButton type="button" className="composer-status-icon thread-status-more"
          data-status-menu={openItem.id}
          aria-haspopup="menu" aria-label={t("thread.status.more", openItem.label)} tooltip={t("thread.status.more", openItem.label)}
          onClick={event => menu(event, openItem)}>
          <span className="codicon codicon-ellipsis" aria-hidden="true" />
        </TooltipButton> : null}
      </div>
      <span className="thread-status-announcement" role="status">{noticeSummary || orderedItems.map(item => item.label).join(" · ")}</span>
    </div>
    {!backendBlocked && confirmQuestions ? <WarmActionDialog open title={t("composer.questions.clear")} description={t("thread.status.clearQuestionsConfirm")}
      confirmText={t("composer.questions.clear")} danger onClose={() => setConfirmQuestions(false)}
      onConfirm={async () => {
        const source = triggers.current.questions;
        await questions.remove();
        // 让确认框先完成自己的归焦，再接住被删除的留言入口。
        source?.ownerDocument.defaultView?.requestAnimationFrame(() => {
          if (!source.isConnected) focusAfterRemoval("questions");
        });
      }} /> : null}
  </div>;
}
