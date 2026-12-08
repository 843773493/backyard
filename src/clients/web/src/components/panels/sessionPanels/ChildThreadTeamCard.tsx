import { useEffect, useState } from "react";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError } from "../../../api/session/sessionMessages";
import type { listTeamMembershipChanges, TeamTaskControlAction } from "../../../api/session/sessions";
import type { ChildThreadList, ChildThreadSummary } from "../../../types/backend";
import type { MessageSubmissionOwner } from "../../../state/messageSubmissions/storage";
import { errorMessage } from "../../../utils/errorMessage";
import { formatDateTime } from "../../../utils/format";
import WorkspaceFileReferenceLink from "../../chat/WorkspaceFileReferenceLink";
import MessageSubmissionRecovery from "../../composer/MessageSubmissionRecovery";

type MembershipChanges = Awaited<ReturnType<typeof listTeamMembershipChanges>>;
type LoadMembershipChanges = (teamId: string, signal: AbortSignal) => Promise<MembershipChanges>;

export interface ChildThreadTeamActions {
  loadMembershipChanges?: LoadMembershipChanges;
  onTaskControl?: (teamId: string, taskId: string, action: TeamTaskControlAction, executionId: string | null) => Promise<void>;
  onTaskSteer?: (teamId: string, threadId: string, executionId: string, text: string) => Promise<void>;
  submissionScope?: { owner: Omit<MessageSubmissionOwner, "threadId">; port: number; onAccepted: () => void };
}

export function isUnsettledTeamTask(task: ChildThreadList["teams"][number]["tasks"][number]): boolean {
  return ["queued", "in_progress", "blocked"].includes(task.status) || (task.status === "failed" && task.error != null);
}

export default function ChildThreadTeamCard({
  team, threads, availableMembers, onAddMember, loadMembershipChanges, onTaskControl, onTaskSteer, submissionScope,
}: ChildThreadTeamActions & {
  team: ChildThreadList["teams"][number];
  threads: ChildThreadSummary[];
  availableMembers: ChildThreadSummary[];
  onAddMember?: (threadId: string) => Promise<void>;
}) {
  const recoveryThreads = new Set(team.tasks.map(task => task.assignee_thread_id));
  return (
    <article className="child-thread-item" role="listitem" data-team-id={team.team_id} data-team-version={team.version}>
      <div className="child-thread-copy"><strong>{team.name}</strong><small>{t("child.teamVersion", formatNumber(team.version))}</small></div>
      <div className="child-thread-job-status">{t("child.coordinator", team.coordinator_thread_id)}</div>
      {team.members.map((member) => (
        <div key={member.thread_id} className="child-thread-runtime" data-team-member-thread-id={member.thread_id}>
          {member.role} · {member.work_mode === "read_only" ? t("child.readOnly") : t("child.writable")} · {member.thread_id}
        </div>
      ))}
      {onAddMember ? <TeamMemberPicker threads={availableMembers} onAdd={onAddMember} /> : null}
      {team.tasks.map((task) => (
        <div key={task.task_id} tabIndex={-1} className="child-thread-runtime" data-team-task-id={task.task_id} data-team-task-status={task.status} data-team-execution-state={task.execution_state || undefined}>
          <strong>{task.title}</strong> · {{ queued: t("child.queued"), in_progress: t("child.inProgress"), blocked: t("child.blocked"), completed: t("child.completed"), failed: t("child.failed"), cancelled: t("child.cancelled") }[task.status as "queued" | "in_progress" | "blocked" | "completed" | "failed" | "cancelled"]}
          <div>{t("child.execution", task.assignee_thread_id, task.phase, formatNumber(task.cycle))}</div>
          {task.execution_state ? <div>{t(taskExecutionLabels[task.execution_state])}</div> : null}
          {onTaskControl ? (
            <TeamTaskControls task={task}
              control={(action, id) => onTaskControl(team.team_id, task.task_id, action, id)}
              steer={onTaskSteer && ((threadId, id, input) => onTaskSteer(team.team_id, threadId, id, input))} />
          ) : null}
          {task.plan_reference ? <div><WorkspaceFileReferenceLink target={`./${task.plan_reference}`} exact>{task.plan_reference}</WorkspaceFileReferenceLink></div> : null}
          {task.summary ? <div>{task.summary}</div> : null}
          {task.error ? <div className="failure-summary" role="alert">{failureSummary(task.error)}</div> : null}
        </div>
      ))}
      {submissionScope && [...recoveryThreads].map(threadId => <MessageSubmissionRecovery key={threadId}
        port={submissionScope.port} owner={{ ...submissionScope.owner, threadId }} teamId={team.team_id}
        onAccepted={submissionScope.onAccepted} render={({ rows, feedback }) => rows.length ? <div className="child-thread-runtime">
          <strong>{threads.find(thread => thread.thread_id === threadId)?.title ?? threadId}</strong>
          <div aria-label={t("composer.submission.label")} className="composer-submission-recovery" role="list">
            {feedback}{rows}
          </div>
        </div> : null} />)}
      {loadMembershipChanges ? <TeamMembershipHistory team={team} threads={threads} load={loadMembershipChanges} /> : null}
    </article>
  );
}

function TeamMemberPicker({ threads, onAdd }: {
  threads: ChildThreadSummary[];
  onAdd: (threadId: string) => Promise<void>;
}) {
  const [selection, setSelection] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  if (selection === null) return <button type="button" className="child-thread-report-link"
    onClick={() => setSelection("")}>{t("child.addTeamMember")}</button>;
  const selected = threads.find(thread => thread.thread_id === selection);
  async function submit(threadId: string) {
    setPending(true);
    setFailure(null);
    try {
      await onAdd(threadId);
      setSelection(null);
    } catch (error: unknown) {
      setFailure(t("child.addTeamMemberFailed", errorMessage(error)));
    } finally {
      setPending(false);
    }
  }
  return <form className="child-thread-team-picker" onSubmit={event => {
    event.preventDefault();
    if (selected && !pending) void submit(selected.thread_id);
  }}>
    {threads.length ? <>
      <select className="child-thread-team-control" autoFocus aria-label={t("child.selectTeamMember")}
        value={selected?.thread_id ?? ""} disabled={pending} onChange={event => setSelection(event.target.value)}>
        <option value="" disabled>{t("child.selectTeamMember")}</option>
        {threads.map(thread => <option key={thread.thread_id} value={thread.thread_id}>{thread.title ?? thread.thread_id}</option>)}
      </select>
      <button type="submit" className="child-thread-report-link" disabled={pending || !selected}>{t("child.addTeamMember")}</button>
    </> : <span>{t("child.noTeamMemberCandidates")}</span>}
    <button type="button" className="child-thread-report-link" disabled={pending} onClick={() => {
      setSelection(null);
      setFailure(null);
    }}>{t("dialogs.cancel")}</button>
    {failure ? <div role="alert" className="failure-summary">{failure}</div> : null}
  </form>;
}

const taskExecutionLabels: Record<string, "child.queued" | "child.status.running" | "child.teamPaused" | "child.teamExecutionFinished"> = {
  queued: "child.queued", running: "child.status.running", paused: "child.teamPaused", finished: "child.teamExecutionFinished",
};

function TeamTaskControls({ task, control, steer }: {
  task: ChildThreadList["teams"][number]["tasks"][number];
  control: (action: TeamTaskControlAction, executionId: string | null) => Promise<void>;
  steer?: (threadId: string, executionId: string, text: string) => Promise<void>;
}) {
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ executionId: string; text: string } | null>(null);
  const [cancelTarget, setCancelTarget] = useState<{ executionId: string | null } | null>(null);
  const executionId = task.execution_id ?? null;
  const running = task.status !== "failed" && task.execution_state === "running";
  const paused = task.status !== "failed" && task.execution_state === "paused";
  const invoke = async (operation: () => Promise<void>) => {
    setPending(true);
    setFailure(null);
    try {
      await operation();
      setDraft(null);
      setCancelTarget(null);
    } catch (error: unknown) {
      setFailure(errorMessage(error));
    } finally {
      setPending(false);
    }
  };
  if (!isUnsettledTeamTask(task)) return failure ? <div role="alert" className="failure-summary">{failure}</div> : null;
  const actions = running ? (["pause", "interrupt"] as const) : paused ? (["resume"] as const) : [];
  const labels = { pause: "child.teamPause", resume: "child.teamResume", interrupt: "child.teamInterrupt" } as const;
  return (
    <div>
      {actions.map(action => <button type="button" key={action} disabled={pending} className="child-thread-report-link"
        onClick={() => void invoke(() => control(action, executionId))}>{t(labels[action])}</button>)}
      {running && steer && executionId ? (
        <button type="button" disabled={pending} className="child-thread-report-link"
          onClick={() => setDraft({ executionId, text: "" })}>{t("child.teamSteer")}</button>
      ) : null}
      {!cancelTarget ? (
        <button type="button" disabled={pending} className="child-thread-report-link"
          onClick={() => setCancelTarget({ executionId })}>{t("child.teamCancel")}</button>
      ) : null}
      {cancelTarget ? (
        <div role="group" aria-label={t("child.teamCancel")}>
          <button type="button" disabled={pending || cancelTarget.executionId !== executionId} className="child-thread-report-link"
            onClick={() => void invoke(() => control("cancel", cancelTarget.executionId))}>{t("child.teamConfirmCancel")}</button>
          <button type="button" disabled={pending} className="child-thread-report-link"
            onClick={() => setCancelTarget(null)}>{t("child.dismiss")}</button>
        </div>
      ) : null}
      {draft && steer ? (
        <form onSubmit={event => {
          event.preventDefault();
          if (running && draft.executionId === executionId && draft.text.trim()) {
            void invoke(async () => {
              try {
                await steer(task.assignee_thread_id, draft.executionId, draft.text);
              } catch (error) {
                // 已冻结的输入由原操作恢复，保留草稿会让下一次点击生成另一操作。
                if (error instanceof MessageSubmissionUnknownError || error instanceof MessageSubmissionRejectedError) setDraft(null);
                throw error;
              }
            });
          }
        }}>
          <textarea aria-label={t("child.teamSteer")} value={draft.text} disabled={pending}
            onChange={event => setDraft({ ...draft, text: event.target.value })} />
          <button type="submit" disabled={pending || !running || draft.executionId !== executionId || !draft.text.trim()}
            className="child-thread-report-link">{t("child.teamSendSteer")}</button>
          <button type="button" disabled={pending} className="child-thread-report-link"
            onClick={() => setDraft(null)}>{t("child.dismiss")}</button>
        </form>
      ) : null}
      {failure ? <div role="alert" className="failure-summary">{failure}</div> : null}
    </div>
  );
}

function TeamMembershipHistory({ team, threads, load }: {
  team: ChildThreadList["teams"][number]; threads: ChildThreadSummary[]; load: LoadMembershipChanges;
}) {
  const [open, setOpen] = useState(false);
  return (
    <details className="child-thread-runtime" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{t("child.membershipHistory")}</summary>
      {open ? <TeamMembershipEvents teamId={team.team_id} version={team.version} threads={threads} load={load} /> : null}
    </details>
  );
}

function TeamMembershipEvents({ teamId, version, threads, load }: {
  teamId: string; version: number; threads: ChildThreadSummary[]; load: LoadMembershipChanges;
}) {
  const [result, setResult] = useState<MembershipChanges | string | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    void load(teamId, controller.signal).then(changes => {
      if (!controller.signal.aborted) setResult(changes);
    }, (error: unknown) => {
      if (!controller.signal.aborted) setResult(errorMessage(error));
    });
    return () => controller.abort();
  }, [teamId, version, load]);
  if (result === null) return <div role="status">{t("child.loadingMembershipHistory")}</div>;
  if (typeof result === "string") return <div className="bt-error-notice" role="alert">{t("child.loadFailed", result)}</div>;
  if (result.length === 0) return <div>{t("child.emptyMembershipHistory")}</div>;
  const titles = new Map(threads.map(thread => [thread.thread_id, thread.title]));
  return (
    <ul>
      {result.map(({ id, threadId, joined, at }) => (
        <li key={id}>{t(joined ? "child.memberJoined" : "child.memberLeft", titles.get(threadId) ?? threadId)} · <time dateTime={at}>{formatDateTime(at)}</time></li>
      ))}
    </ul>
  );
}
