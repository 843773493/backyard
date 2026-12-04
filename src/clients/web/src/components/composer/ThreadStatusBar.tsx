import React, { useContext, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { queuedThreadMessages, threadStatusSyncError, type ThreadStatusInput } from "../../state/threadStatus";
import QueueDetails from "../chat/pending/PendingQueueBar";
import { copyItemAction, useChatItemMenu } from "../chat/itemContextMenu";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import ComposerQuestions from "./ComposerQuestions";
import { useUserQuestions } from "../../hooks/runtime/useUserQuestions";
import type { UserQuestionOwner } from "../../api/userQuestions";
import type { ChildThreadList } from "../../types/backend";
import ComposerTaskList, { type ComposerTasks } from "./ComposerTaskList";
import { ThreadSystemNotices } from "./ThreadSystemNotices";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import { observeThreadCompaction } from "../../api/session/sessions";
import type { ThreadCompactionStatusDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";
import TooltipButton, { TooltipText } from "../overlays/TooltipButton";

export interface ThreadStatusBarProps extends ThreadStatusInput {
  queueActions?: Pick<React.ComponentProps<typeof QueueDetails>, "onClear" | "onRemove" | "onChangePolicy" | "onReorder">;
  submission?: { count: number; attention: boolean; content: React.ReactNode };
  tasks?: ComposerTasks;
  teams?: { items: Pick<ChildThreadList["teams"][number], "team_id" | "name" | "running_count" | "queued_count" | "paused_count">[]; onOpen: (teamId: string) => void; error: string | null };
  threadOwner?: UserQuestionOwner;
  historySync?: { error: string | null; onRetry: () => void; cached?: boolean };
  systemNotices?: Omit<React.ComponentProps<typeof ThreadSystemNotices>, "notices" | "onDismiss" | "onClear"> & {
    notices?: readonly ThreadSystemNotice[]; selected?: ThreadSystemNotice;
  };
}

type Section = "tasks" | "queue" | "questions" | "teams" | "system" | "history-sync" | "compaction";

const compactionLabels = {
  waiting: "thread.status.compactionWaiting",
  compressing: "thread.status.compressing",
  scheduled: "thread.status.compactionScheduled",
  generating: "thread.status.compactionGenerating",
  ready: "thread.status.compactionReady",
} as const;

/** 只组合既有 owner 的展示事实与操作，不注册轮询或保存业务状态。 */
export default function ThreadStatusBar({ queueActions, submission, tasks, teams, threadOwner, historySync, systemNotices, ...input }: ThreadStatusBarProps) {
  const queued = queuedThreadMessages(input.conversations);
  const report = useContext(ComposerDiagnosticsContext);
  const [presentation, setPresentation] = useState<{
    ids: Section[]; open: Section[]; selected?: ThreadSystemNotice; dismissed: ReadonlySet<string>;
  }>({ ids: [], open: [], dismissed: new Set() });
  const questions = useUserQuestions(threadOwner, presentation.open.includes("questions"), report);
  const { port, workspaceKey, sessionId, threadId } = threadOwner ?? {};
  const [compactionSnapshot, setCompactionSnapshot] = useState<{
    workspaceKey: string; status: ThreadCompactionStatusDTO;
  }>();
  useEffect(() => {
    setCompactionSnapshot(undefined);
    if (!input.active || port === undefined || !workspaceKey || !sessionId || !threadId) return;
    const controller = new AbortController();
    void observeThreadCompaction(port, workspaceKey, sessionId, threadId, controller.signal, status => {
      if (!controller.signal.aborted) setCompactionSnapshot({ workspaceKey, status });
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
  const historyError = historySync?.error;
  const historyErrorMenu = useChatItemMenu(() => [copyItemAction(historyError ?? "")], Boolean(historyError));
  useEffect(() => { if (syncError) report(`${t("thread.status.syncFailed")}: ${syncError}`); }, [report, syncError]);
  useEffect(() => { if (tasks?.error) report(`${t("composer.tasks.title")}: ${tasks.error}`); }, [report, tasks?.error]);
  useEffect(() => { if (teams?.error) report(`${t("child.teams")}: ${teams.error}`); }, [report, teams?.error]);
  const panelPrefix = useId();
  const stack = useRef<HTMLDivElement>(null);
  const triggers = useRef<Partial<Record<Section, HTMLButtonElement | null>>>({});
  const items: { id: Section; label: string; icon: string; status?: string; hint?: string; attention?: boolean; content: React.ReactNode }[] = [];
  const sources = [...(systemNotices?.notices ?? [])];
  if (compaction?.status === "failed") sources.push({
    id: `compaction:${compaction.task_id}`, kind: "compaction", message: compaction.error ?? "",
  });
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
  const attention = notices.some(notice => notice.kind !== "feedback");
  const onlyNotice = notices.length === 1 ? notices[0] : undefined;
  if (notices.length) items.push({ id: "system", label: t("thread.status.system"),
    status: notices.some(notice => notice.kind === "submission") ? t("thread.status.sendBlocked")
      : onlyNotice?.kind === "feedback" ? onlyNotice.message
        : onlyNotice?.kind === "execution-control" ? t("thread.status.executionControlFailed")
          : onlyNotice?.kind === "navigation" ? t("thread.status.navigationFailed")
            : onlyNotice?.kind === "compaction" ? t("thread.status.compactionFailed") : t("thread.status.systemCount", notices.length),
    icon: "codicon-info", attention,
    content: <ThreadSystemNotices notices={notices} onLocate={systemNotices?.onLocate}
      onPickModel={systemNotices?.onPickModel} onInspectContext={systemNotices?.onInspectContext}
      onRefreshExecution={systemNotices?.onRefreshExecution}
      onDismiss={id => dismiss([id])} onClear={() => dismiss(notices.map(notice => notice.id))} /> });
  if (compaction && compaction.status in compactionLabels) {
    const phase = compaction.status as keyof typeof compactionLabels;
    const status = t(compactionLabels[phase]);
    const hint = phase === "ready" ? t("thread.status.compactionAdoption") : undefined;
    items.push({ id: "compaction", label: t("thread.status.compaction"), icon: "codicon-fold", status, hint,
      content: <><p>{status}</p>{hint ? <p className="thread-status-summary">{hint}</p> : null}</> });
  }
  const historyStatus = t(historyError ? "thread.status.syncFailed" : "thread.status.syncing");
  if (historySync) items.push({ id: "history-sync", label: t("thread.status.synchronization"),
    status: historyStatus, icon: "codicon-sync",
    attention: Boolean(historySync.error),
    content: <>
      <p>{historyStatus}</p>
      {historySync.cached ? <p>{t("thread.status.cached")}</p> : null}
      {historyError ? <div className="thread-system-notice-heading">
        <p {...historyErrorMenu}><TooltipText tooltip={historyError}>{failureSummary(historyError)}</TooltipText></p>
        <TooltipButton type="button" className="composer-status-icon" aria-label={t("thread.status.refresh")}
          tooltip={t("thread.status.refresh")} onClick={() => historySync.onRetry()}>
          <span className="codicon codicon-refresh" aria-hidden="true" />
        </TooltipButton>
      </div> : null}
    </>,
  });
  if (tasks && tasks.items.length > 0) {
    const status = t("composer.tasks.count", tasks.items.length);
    items.push({ id: "tasks", label: t("thread.status.tasks"), icon: "codicon-checklist", status,
      attention: Boolean(tasks.error), content: <><p className="thread-status-summary">{status}</p><ComposerTaskList {...tasks} /></> });
  }
  const queueStatus = [
    queued.length > 0 ? t("thread.status.queueCount", queued.length) : "",
    submission?.count ? t("thread.status.pendingSubmissionCount", submission.count) : "",
  ].filter(Boolean).join(" · ");
  if (queueStatus) items.push({ id: "queue", label: t("thread.status.queue"),
    status: queueStatus, icon: "codicon-list-ordered", attention: submission?.attention,
    content: <><p className="thread-status-summary">{queueStatus}</p>
      {queued.length > 0 && queueActions ? <QueueDetails conversations={queued} {...queueActions} /> : null}
      {submission?.content}</> });

  if (questions.count > 0) {
    const status = t("composer.questions.count", questions.count);
    items.push({ id: "questions", label: t("thread.status.questions"), status,
      hint: t("composer.questions.hint"), icon: "codicon-comment-discussion",
      content: presentation.open.includes("questions")
        ? <><p className="thread-status-summary">{status}</p><ComposerQuestions {...questions} /></> : null });
  }
  if (teams?.items.length) items.push({ id: "teams", label: t("child.teams"),
    icon: "codicon-organization", attention: Boolean(teams.error),
    content: teams.items.map(team => <button key={team.team_id} type="button" className="thread-status-team"
      onClick={() => teams.onOpen(team.team_id)}>{team.name}
      {team.running_count + team.queued_count + team.paused_count > 0 ? <small>
        {t("child.teamActivity", formatNumber(team.running_count), formatNumber(team.queued_count), formatNumber(team.paused_count))}
      </small> : null}</button>) });
  const ids = items.map(item => item.id);
  // 只在条目增删时协调展示态；普通状态更新保留手动折叠和首次出现顺序。
  if (ids.length !== presentation.ids.length || ids.some(id => !presentation.ids.includes(id))
    || selected !== presentation.selected || dismissed.length !== presentation.dismissed.size) {
    const added = ids.filter(id => !presentation.ids.includes(id));
    const open = [...presentation.open.filter(id => ids.includes(id)), ...added.filter(id => id === "queue")];
    if (reveal && ids.includes("system") && !open.includes("system")) open.push("system");
    setPresentation({ ids: [...presentation.ids.filter(id => ids.includes(id)), ...added], open, selected,
      dismissed: new Set(reveal ? dismissed.filter(id => id !== selected.id) : dismissed) });
  }
  const previousOpen = useRef(presentation.open);
  useLayoutEffect(() => {
    if (presentation.open.some(id => !previousOpen.current.includes(id)) && stack.current) stack.current.scrollTop = 0;
    previousOpen.current = presentation.open;
  }, [presentation.open]);
  useLayoutEffect(() => {
    if (presentation.selected) triggers.current.system?.focus({ preventScroll: true });
  }, [presentation.selected]);
  const toggle = (id: Section) => {
    setPresentation(current => ({ ...current,
      open: current.open.includes(id) ? current.open.filter(value => value !== id) : [...current.open, id] }));
  };
  if (!items.length) return null;
  const orderedItems = (ids.includes("system") ? ["system", ...presentation.ids.filter(id => id !== "system")] : presentation.ids)
    .flatMap(id => items.filter(item => item.id === id));
  const panelOrder = [...presentation.open].reverse().concat(presentation.ids.filter(id => !presentation.open.includes(id)));
  return <div className="thread-status-region" data-testid="thread-status" aria-label={t("thread.status.label")}>
    <div className="thread-status">
      <div className="thread-status-stack" ref={stack}>
      {panelOrder.map(id => {
        const item = items.find(item => item.id === id);
        return item ? <section key={id} id={`${panelPrefix}-${id}`} className="thread-status-detail-body"
          role="region" aria-label={item.label} data-status-panel={id} hidden={!presentation.open.includes(id)}
          onKeyDown={event => {
            if (event.key !== "Escape" || event.defaultPrevented) return;
            event.preventDefault(); event.stopPropagation(); toggle(id); triggers.current[id]?.focus({ preventScroll: true });
          }}>{item.content}</section> : null;
      })}
    </div>
    <div className={`thread-status-row${presentation.open.length ? " has-details" : ""}`} role="group" aria-label={t("thread.status.label")}>
      {orderedItems.map(item => <TooltipButton key={item.id} ref={node => { triggers.current[item.id] = node; }} type="button"
        data-status-section={item.id} className={`thread-status-trigger${item.attention ? " needs-attention" : ""}`}
        aria-label={item.label} tooltip={[item.status ?? item.label, item.hint].filter(Boolean).join("\n")}
        aria-expanded={presentation.open.includes(item.id)} aria-controls={`${panelPrefix}-${item.id}`}
        onClick={() => toggle(item.id)}>
        <span className={`codicon ${item.icon}`} aria-hidden="true" /><span className="thread-status-label">{item.label}</span>
      </TooltipButton>)}
      </div>
      <span className="thread-status-announcement" role="status">{orderedItems.map(item => item.status ?? item.label).join(" · ")}</span>
    </div>
  </div>;
}
