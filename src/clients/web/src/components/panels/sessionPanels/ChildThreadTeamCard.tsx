import { useEffect, useState } from "react";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { HttpRequestError } from "../../../api/http";
import { observeThreadExecution } from "../../../api/jobs";
import { queryExecutionSteer, sendTeamMessage, type TeamMessageRequest } from "../../../api/session/sessionMessages";
import { workspaceOwnerFromKey } from "../../../api/workspaceIdentity";
import type { listTeamMembershipChanges, TeamTaskControlAction } from "../../../api/session/sessions";
import type { ChildThreadList, ChildThreadSummary } from "../../../types/backend";
import type { MessageSubmissionOwner } from "../../../state/messageSubmissions/storage";
import { errorMessage } from "../../../utils/errorMessage";
import { formatDateTime } from "../../../utils/format";
import WorkspaceFileReferenceLink from "../../chat/WorkspaceFileReferenceLink";
import { browserViewKey, readBrowserView, subscribeBrowserViews, updateBrowserView } from "../../../state/browserViewStore";
import type { ExecutionSteerReceiptDTO } from "../../../types/protocol_generated/boxteam/workspace/v2/public";

type MembershipChanges = Awaited<ReturnType<typeof listTeamMembershipChanges>>;
type LoadMembershipChanges = (teamId: string, signal: AbortSignal) => Promise<MembershipChanges>;

export interface ChildThreadTeamActions {
  loadMembershipChanges?: LoadMembershipChanges;
  onTaskControl?: (teamId: string, taskId: string, action: TeamTaskControlAction, executionId: string | null) => Promise<void>;
  submissionScope?: { owner: Omit<MessageSubmissionOwner, "threadId">; port: number; onAccepted: () => void };
}

export function isUnsettledTeamTask(task: ChildThreadList["teams"][number]["tasks"][number]): boolean {
  return ["queued", "in_progress", "blocked"].includes(task.status) || (task.status === "failed" && task.error != null);
}

export default function ChildThreadTeamCard({
  team, threads, availableMembers, onAddMember, loadMembershipChanges, onTaskControl, submissionScope,
}: ChildThreadTeamActions & {
  team: ChildThreadList["teams"][number];
  threads: ChildThreadSummary[];
  availableMembers: ChildThreadSummary[];
  onAddMember?: (threadId: string) => Promise<void>;
}) {
  const [recipient, setRecipient] = useState<string | null>(null);
  const memberIds = new Set(team.members.map(member => member.thread_id));
  const sendButton = (threadId: string) => submissionScope && memberIds.has(threadId) && threadId !== team.coordinator_thread_id
    ? <button type="button" className="child-thread-report-link"
      onClick={() => setRecipient(threadId)}>{t("child.teamMessage")}</button> : null;
  return (
    <article className="child-thread-item" role="listitem" data-team-id={team.team_id} data-team-version={team.version}>
      <div className="child-thread-copy"><strong>{team.name}</strong><small>{t("child.teamVersion", formatNumber(team.version))}</small></div>
      <div className="child-thread-job-status">{t("child.coordinator", team.coordinator_thread_id)}</div>
      {team.members.map((member) => (
        <div key={member.thread_id} className="child-thread-runtime" data-team-member-thread-id={member.thread_id}>
          {member.role} · {member.work_mode === "read_only" ? t("child.readOnly") : t("child.writable")} · {member.thread_id}
          {sendButton(member.thread_id)}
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
              control={(action, id) => onTaskControl(team.team_id, task.task_id, action, id)} />
          ) : null}
          {sendButton(task.assignee_thread_id)}
          {task.plan_reference ? <div><WorkspaceFileReferenceLink target={`./${task.plan_reference}`} exact>{task.plan_reference}</WorkspaceFileReferenceLink></div> : null}
          {task.summary ? <div>{task.summary}</div> : null}
          {task.error ? <div className="failure-summary" role="alert">{failureSummary(task.error)}</div> : null}
        </div>
      ))}
      {submissionScope ? <TeamMessageForm scope={submissionScope} teamId={team.team_id}
        recipient={recipient} recipientLabel={threadId => threads.find(thread => thread.thread_id === threadId)?.title ?? threadId}
        onClose={() => setRecipient(null)} /> : null}
      {loadMembershipChanges ? <TeamMembershipHistory team={team} threads={threads} load={loadMembershipChanges} /> : null}
    </article>
  );
}

interface TeamMessageSubmission {
  request: TeamMessageRequest;
  steer?: ExecutionSteerReceiptDTO;
  error?: string;
}

function TeamMessageForm({ scope, teamId, recipient, recipientLabel, onClose }: {
  scope: NonNullable<ChildThreadTeamActions["submissionScope"]>;
  teamId: string;
  recipient: string | null;
  recipientLabel: (threadId: string) => string;
  onClose: () => void;
}) {
  const { owner, port, onAccepted } = scope;
  const workspace = workspaceOwnerFromKey(owner.workspaceKey);
  const key = browserViewKey(workspace.gatewayId, "team-message-submissions", workspace.workspaceId, owner.sessionId, teamId);
  const [records, setRecords] = useState<TeamMessageSubmission[]>([]);
  const [draft, setDraft] = useState("");
  const [mode, setMode] = useState<TeamMessageRequest["delivery"]>("queue");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let active = true;
    let revision = 0;
    const read = () => {
      const started = ++revision;
      void readBrowserView<TeamMessageSubmission[]>(key).then(result => {
        if (active && started === revision) setRecords(result ?? []);
      }, error => { if (active) setFailure(errorMessage(error)); });
    };
    read();
    const unsubscribe = subscribeBrowserViews(changed => { if (changed === key) read(); });
    return () => { active = false; unsubscribe(); };
  }, [key]);

  async function update(request: TeamMessageRequest, record?: TeamMessageSubmission, fresh = false) {
    await updateBrowserView<TeamMessageSubmission[]>(key, current => {
      const original = current?.find(item => item.request.operation_id === request.operation_id);
      // 迟到的 HTTP 响应不能恢复另一窗口已经结算的操作。
      if (!fresh && (!original || (original.steer && record &&
        (!record.steer || original.steer.revision >= record.steer.revision)))) return current;
      const remaining = (current ?? []).filter(item => item !== original);
      if (record) return [...remaining, record];
      return remaining.length ? remaining : undefined;
    });
  }

  async function submit(request: TeamMessageRequest, fresh: boolean) {
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      if (fresh) {
        await update(request, { request }, true);
        setDraft("");
        setMode("queue");
        onClose();
      }
      let steer: ExecutionSteerReceiptDTO | null;
      try {
        steer = await sendTeamMessage(port, owner, teamId, request);
      } catch (error) {
        if (error instanceof HttpRequestError && [400, 403, 404, 409, 422].includes(error.status)) {
          await update(request, { request, error: errorMessage(error) });
        } else {
          setFailure(t("composer.submission.unknown"));
        }
        return;
      }
      await update(request, steer && steer.status !== "applied" ? { request, steer } : undefined);
      setNotice(t(request.delivery === "queue" ? "child.teamMessageQueued" : "child.teamMessageAccepted"));
      onAccepted();
    } catch (error) {
      setFailure(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  return <>
    {recipient ? <form className="child-thread-team-picker" onSubmit={event => {
      event.preventDefault();
      if (busy || !draft.trim()) return;
      void submit({ target_thread_id: recipient, content: draft, delivery: mode,
        operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}` }, true);
    }}>
      <textarea className="child-thread-team-control" rows={2} autoFocus
        aria-label={t("child.teamMessageTo", recipientLabel(recipient))} placeholder={t("child.teamMessageTo", recipientLabel(recipient))}
        value={draft} disabled={busy} onChange={event => setDraft(event.target.value)} />
      <select className="child-thread-team-control" aria-label={t("child.teamMessageDelivery")}
        value={mode} disabled={busy} onChange={event => setMode(event.target.value === "steer" ? "steer" : "queue")}>
        <option value="queue">{t("child.teamMessageQueue")}</option>
        <option value="steer">{t("child.teamMessageSteer")}</option>
      </select>
      <button type="submit" className="child-thread-report-link" disabled={busy || !draft.trim()}>{t("child.teamMessageSend")}</button>
      <button type="button" className="child-thread-report-link" disabled={busy} onClick={onClose}>{t("dialogs.cancel")}</button>
    </form> : null}
    {failure ? <div role="alert" className="failure-summary">{failure}</div> : null}
    {notice ? <div role="status">{notice}</div> : null}
    {records.map(record => {
      const { request, steer, error } = record;
      const pending = steer?.status === "pending";
      const rejected = Boolean(error || steer?.status === "not_applied");
      const report = (cause: unknown) => setFailure(errorMessage(cause));
      return <div key={request.operation_id} className="child-thread-runtime">
        <strong>{recipientLabel(request.target_thread_id)}</strong>
        <div>{request.content}</div>
        <div role={rejected ? "alert" : "status"}>{error ?? t(pending ? "composer.steer.pending"
          : rejected ? "composer.steer.not_applied" : "composer.submission.waitingStatus")}</div>
        {pending && <TeamMessageSteerObservation owner={{ ...owner, threadId: request.target_thread_id }}
          port={port} steer={steer} onSettled={result => {
            void update(request, result.status === "applied" ? undefined : { request, steer: result }).catch(report);
          }} onError={report} />}
        {rejected ? <button type="button" className="child-thread-report-link" disabled={busy}
          onClick={() => void update(request).catch(report)}>{t("child.dismiss")}</button> : null}
        {!pending && !rejected ? <button type="button" className="child-thread-report-link" disabled={busy}
          onClick={() => void submit(request, false)}>{t("composer.submission.retry")}</button> : null}
      </div>;
    })}
  </>;
}

function TeamMessageSteerObservation({ owner, port, steer, onSettled, onError }: {
  owner: MessageSubmissionOwner;
  port: number;
  steer: ExecutionSteerReceiptDTO;
  onSettled: (result: ExecutionSteerReceiptDTO) => void;
  onError: (error: unknown) => void;
}) {
  const { workspaceKey, sessionId, threadId } = owner;
  const { operation_id: operationId, execution_id: executionId, revision } = steer;
  useEffect(() => {
    const controller = new AbortController();
    let readStarted = false;
    const settled = (result: ExecutionSteerReceiptDTO) => {
      if (!controller.signal.aborted && result.operation_id === operationId && result.status !== "pending") {
        controller.abort();
        onSettled(result);
      }
    };
    const report = (error: unknown) => { if (!controller.signal.aborted) onError(error); };
    void observeThreadExecution(port, workspaceKey, sessionId, threadId, {
      steer: settled,
      control: snapshot => {
        if (readStarted || (snapshot.steer_revision ?? -1) < revision ||
          snapshot.pending_steers.some(item => item.operation_id === operationId)) return;
        readStarted = true;
        void queryExecutionSteer(port, { workspaceKey, sessionId, threadId }, executionId, operationId, controller.signal)
          .then(result => {
            if (!result) throw new Error(`原插话回执不存在：${operationId}`);
            settled(result);
          }).catch(report).finally(() => { readStarted = false; });
      },
    }, controller.signal).catch(report);
    return () => controller.abort();
  }, [workspaceKey, sessionId, threadId, port, operationId, executionId, revision]);
  return null;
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

function TeamTaskControls({ task, control }: {
  task: ChildThreadList["teams"][number]["tasks"][number];
  control: (action: TeamTaskControlAction, executionId: string | null) => Promise<void>;
}) {
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [cancelTarget, setCancelTarget] = useState<{ executionId: string | null } | null>(null);
  const executionId = task.execution_id ?? null;
  const running = task.status !== "failed" && task.execution_state === "running";
  const paused = task.status !== "failed" && task.execution_state === "paused";
  const invoke = async (operation: () => Promise<void>) => {
    setPending(true);
    setFailure(null);
    try {
      await operation();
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
