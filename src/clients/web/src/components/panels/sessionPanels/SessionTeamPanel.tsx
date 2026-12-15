import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { ChatItemMenuContext, useChatItemMenu, type ChatItemMenuAction } from "../../chat/itemContextMenu";
import { useWarmConfirm } from "../../shell/WarmConfirmProvider";
import { errorMessage } from "../../../utils/errorMessage";
import { formatDateTime } from "../../../utils/format";
import WorkspaceFileReferenceLink from "../../chat/WorkspaceFileReferenceLink";
import TooltipButton from "../../overlays/TooltipButton";
import type { useSessionTeams } from "../../../hooks/session/useSessionTeams";
import { changeTeamMembership, cancelTeamTask, createSessionTeam, listTeamMembershipChanges } from "../../../api/session/teams";
import type { TeamBoardSummaryDTO, TeamThreadDTO, TeamTaskSummaryDTO } from "../../../types/protocol_generated/boxteam/workspace/v2/public";

type MembershipChanges = Awaited<ReturnType<typeof listTeamMembershipChanges>>;
type LoadMembershipChanges = (teamId: string, signal: AbortSignal) => Promise<MembershipChanges>;

type OpenThread = (threadId: string, title: string, turnId?: string) => void;

export default function SessionTeamPanel({ workspaceId, sessionId, data, error, loading, refresh, teamId, onSelect, onOpenThread }: ReturnType<typeof useSessionTeams> & {
  workspaceId: string;
  sessionId: string;
  teamId?: string;
  onSelect: (id: string) => void;
  onOpenThread: OpenThread;
}) {
  const showMenu = useContext(ChatItemMenuContext);
  const [historyTeam, setHistoryTeam] = useState<string>();
  const [name, setName] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const team = teamId ? data?.items.find(item => item.team_id === teamId) : data?.items[0];
  const assigned = new Set(data?.items.flatMap(item => item.members.map(member => member.thread_id)));
  async function create() {
    if (!name?.trim() || busy) return;
    setBusy(true);
    setFailure("");
    try {
      const created = await createSessionTeam(0, workspaceId, sessionId, { name: name.trim() });
      onSelect(created.team_id);
      setName(null);
    } catch (cause) {
      setFailure(t("teams.createTeamFailed", errorMessage(cause)));
    } finally {
      setBusy(false);
    }
  }
  return <section className="session-team-panel" aria-busy={loading}>
    {error && <div role="alert" className="panel-feedback">{error}
      <button type="button" className="button-with-icon panel-action" onClick={refresh}>{t("thread.archive.retry")}</button>
    </div>}
    {name !== null ? <form className="team-toolbar" onSubmit={event => { event.preventDefault(); void create(); }}>
      <input className="team-control" autoFocus aria-label={t("teams.name")} placeholder={t("teams.name")}
        value={name} disabled={busy} onChange={event => setName(event.target.value)} />
      <button type="submit" className="button-with-icon panel-action" disabled={busy || !name.trim()}>{t("teams.createTeam")}</button>
      <button type="button" className="button-with-icon panel-action" disabled={busy}
        onClick={() => { setName(null); setFailure(""); }}>{t("dialogs.cancel")}</button>
    </form> : data && <div className="team-toolbar">
      {data.items.length > 0 ? <select className="team-control" aria-label={t("teams.select")} value={team?.team_id ?? ""}
        onChange={event => { setHistoryTeam(undefined); onSelect(event.target.value); }}>
        {!team && <option value="" disabled>{t("teams.select")}</option>}
        {data.items.map(item => <option key={item.team_id} value={item.team_id}>{item.name}</option>)}
      </select> : <p>{t("teams.empty")}</p>}
      <TooltipButton type="button" className={data.items.length ? "resource-icon-button" : "button-with-icon panel-action"} aria-label={t("teams.createTeam")} tooltip={t("teams.createTeam")}
        onClick={() => setName("")}>
        <span className="codicon codicon-add" aria-hidden="true" />
        {!data.items.length && <span className="button-label">{t("teams.createTeam")}</span>}
      </TooltipButton>
      {team && <TooltipButton type="button" className="resource-icon-button" aria-label={t("teams.more")}
        aria-haspopup="menu" tooltip={t("teams.more")} onClick={({ currentTarget }) => showMenu?.({
          source: currentTarget, anchor: currentTarget, actions: [{
            id: "membershipHistory", label: t("teams.membershipHistory"), tooltip: t("teams.membershipHistory"),
            checked: historyTeam === team.team_id,
            run: () => setHistoryTeam(historyTeam === team.team_id ? undefined : team.team_id),
          }],
        })}><span className="codicon codicon-ellipsis" aria-hidden="true" /></TooltipButton>}
    </div>}
    {failure && <div role="alert" className="failure-summary">{failure}</div>}
    {team && data && <TeamBoard key={team.team_id} team={team} threads={data.threads} onOpenThread={onOpenThread}
      available={data.threads.filter(thread => !assigned.has(thread.thread_id))}
      workspaceId={workspaceId} showHistory={historyTeam === team.team_id} onCloseHistory={() => setHistoryTeam(undefined)} />}
  </section>;
}

function isUnsettledTeamTask(task: TeamTaskSummaryDTO) {
  return ["queued", "in_progress", "blocked"].includes(task.status) || (task.status === "failed" && task.error != null);
}

const taskLabels = { queued: "teams.queued", in_progress: "teams.inProgress", blocked: "teams.blocked",
  completed: "child.completed", failed: "child.failed", cancelled: "teams.cancelled" } as const;

function TeamBoard({ team, threads, available, workspaceId, onOpenThread, showHistory, onCloseHistory }: {
  showHistory: boolean;
  onCloseHistory: () => void;
  team: TeamBoardSummaryDTO;
  threads: TeamThreadDTO[];
  available: TeamThreadDTO[];
  workspaceId: string;
  onOpenThread: OpenThread;
}) {
  const { session_id: sessionId, team_id: teamId } = team;
  const [leaving, setLeaving] = useState<string>();
  const [error, setError] = useState("");
  const panel = useRef<HTMLElement>(null);
  const load = useCallback((id: string, signal: AbortSignal) =>
    listTeamMembershipChanges(0, workspaceId, sessionId, id, signal), [workspaceId, sessionId]);
  const titles = new Map(threads.map(thread => [thread.thread_id, thread.title]));
  titles.set(team.coordinator_thread_id, t("child.main"));
  const label = (id: string) => titles.get(id) || team.members.find(member => member.thread_id === id)?.role || t("teams.formerMember");
  const change = (id: string, action: "join" | "leave") => changeTeamMembership(0, workspaceId, sessionId, id, teamId, action);
  async function leave(id: string) {
    setLeaving(id);
    setError("");
    try { await change(id, "leave"); }
    catch (cause) { setError(errorMessage(cause)); }
    finally { setLeaving(undefined); }
  }
  return <article ref={panel} data-team-id={teamId} data-team-version={team.version}>
    {showHistory && <section className="team-history">
      <header><strong>{t("teams.membershipHistory")}</strong>
        <TooltipButton type="button" className="resource-icon-button" aria-label={t("teams.closeHistory")}
          tooltip={t("teams.closeHistory")} onClick={onCloseHistory}><span className="codicon codicon-close" aria-hidden="true" /></TooltipButton>
      </header>
      <TeamMembershipEvents teamId={teamId} version={team.version} threads={threads} load={load} />
    </section>}
    <header><strong>{t("teams.members")}</strong><small>{formatNumber(team.members.length)}</small>
      <TeamMemberPicker threads={available} onAdd={id => change(id, "join")} />
    </header>
    {team.members.map(member => {
      const id = member.thread_id;
      const coordinator = id === team.coordinator_thread_id;
      const blocker = team.tasks.find(task => task.assignee_thread_id === id && isUnsettledTeamTask(task));
      const active = team.tasks.find(task => task.assignee_thread_id === id && task.execution_state && task.execution_state !== "finished");
      const role = coordinator ? t("teams.coordinator") : member.role === "member" ? "" : member.role;
      const permission = t(member.work_mode === "read_only" ? "teams.readOnly" : "teams.writable");
      return <div key={id} className="team-member" data-team-member-thread-id={id}>
        <TooltipButton type="button" className="team-open" tooltip={[label(id), role, permission].filter(Boolean).join(" · ")}
          onClick={() => onOpenThread(id, label(id))}>
          <span className={coordinator ? "codicon codicon-star-empty" : "codicon codicon-person"} aria-hidden="true" />
          <span>{label(id)}</span>
          {active?.execution_state ? <small>{t(taskExecutionLabels[active.execution_state])}</small>
            : role && role !== label(id) && <small>{role}</small>}
        </TooltipButton>
        {!coordinator && !blocker && <TooltipButton type="button" className="resource-icon-button"
          aria-label={t("teams.leaveTeam", team.name)} tooltip={t("teams.leaveTeam", team.name)} disabled={Boolean(leaving)}
          onClick={() => void leave(id)}><span className="codicon codicon-sign-out" aria-hidden="true" /></TooltipButton>}
        {blocker && <TooltipButton type="button" className="resource-icon-button"
          aria-label={t("teams.showBlockingTeamTask", blocker.title)} tooltip={t("teams.taskBlocksLeave", blocker.title)}
          onClick={() => {
            const row = panel.current?.querySelector<HTMLDetailsElement>(`[data-team-task-id="${CSS.escape(blocker.task_id)}"]`);
            if (row) { row.open = true; row.querySelector("summary")?.focus(); row.scrollIntoView({ block: "nearest" }); }
          }}><span className="codicon codicon-lock" aria-hidden="true" /></TooltipButton>}
      </div>;
    })}
    {error && <div role="alert" className="failure-summary">{error}</div>}
    {team.tasks.length > 0 && <header><strong>{t("teams.tasks")}</strong><small>{formatNumber(team.tasks.length)}</small></header>}
    {team.tasks.map(task => <TeamTaskRow key={task.task_id} task={task} assignee={label(task.assignee_thread_id)}
      onOpenThread={onOpenThread} onCancel={() => cancelTeamTask(0, workspaceId, sessionId, teamId, task.task_id, task.execution_id ?? null)} />)}
  </article>;
}

function TeamTaskRow({ task, assignee, onOpenThread, onCancel }: {
  task: TeamTaskSummaryDTO;
  assignee: string;
  onOpenThread: OpenThread;
  onCancel: () => Promise<void>;
}) {
  const confirm = useWarmConfirm();
  const showMenu = useContext(ChatItemMenuContext);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const cancellable = isUnsettledTeamTask(task);
  const actions = (): ChatItemMenuAction[] => [{
    id: "cancelTask", label: t("teams.cancel"), tooltip: t("teams.cancel"), enabled: !busy,
    decoration: { icon: "stop-circle", tone: "danger" },
    run: async () => {
      if (!await confirm({ title: t("teams.cancel"), message: t("teams.cancelQuestion", task.title),
        confirmText: t("teams.confirmCancel"), danger: true })) return;
      setBusy(true);
      setError("");
      try { await onCancel(); }
      catch (cause) { setError(errorMessage(cause)); }
      finally { setBusy(false); }
    },
  }];
  const menu = useChatItemMenu(actions, cancellable);
  const state = task.execution_state;
  const status = task.status === "in_progress" && state && state !== "finished"
    ? t(taskExecutionLabels[state]) : t(taskLabels[task.status as keyof typeof taskLabels]);
  return <>
    <details className="team-task" data-team-task-id={task.task_id} data-team-task-status={task.status}
      data-team-execution-state={state || undefined}>
      <summary {...menu}>
        <span className="codicon codicon-chevron-right" aria-hidden="true" />
        {task.assigned_turn_id ? <TooltipButton type="button" className="team-open" tooltip={t("teams.openTask", task.title, assignee)}
          onClick={event => {
            event.preventDefault();
            onOpenThread(task.assignee_thread_id, assignee, task.assigned_turn_id);
          }}><span>{task.title}</span></TooltipButton> : <span>{task.title}</span>}
        <small>{status}</small>
        {cancellable && <TooltipButton type="button" className="resource-icon-button" aria-label={t("teams.taskActions", task.title)}
          aria-haspopup="menu" tooltip={t("teams.taskActions", task.title)} onClick={event => {
            event.preventDefault();
            showMenu?.({ source: event.currentTarget, anchor: event.currentTarget, actions: actions() });
          }}><span className="codicon codicon-ellipsis" aria-hidden="true" /></TooltipButton>}
      </summary>
      <div className="team-detail">
        <div>{t("teams.execution", assignee, task.phase, formatNumber(task.cycle))}</div>
        {state && t(taskExecutionLabels[state]) !== status && <small>{t(taskExecutionLabels[state])}</small>}
        {task.plan_reference && <div><WorkspaceFileReferenceLink target={`./${task.plan_reference}`} exact>{task.plan_reference}</WorkspaceFileReferenceLink></div>}
        {task.summary && <p>{task.summary}</p>}
        {task.error && <div className="failure-summary" role="alert">{failureSummary(task.error)}</div>}
      </div>
    </details>
    {error && <div role="alert" className="failure-summary">{error}</div>}
  </>;
}

function TeamMemberPicker({ threads, onAdd }: {
  threads: TeamThreadDTO[];
  onAdd: (threadId: string) => Promise<void>;
}) {
  const [selection, setSelection] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  if (selection === null) return <button type="button" className="button-with-icon panel-action"
    onClick={() => setSelection("")}><span className="codicon codicon-add" aria-hidden="true" />{t("teams.addTeamMember")}</button>;
  const selected = threads.find(thread => thread.thread_id === selection);
  async function submit(threadId: string) {
    setPending(true);
    setFailure(null);
    try {
      await onAdd(threadId);
      setSelection(null);
    } catch (error: unknown) {
      setFailure(t("teams.addTeamMemberFailed", errorMessage(error)));
    } finally {
      setPending(false);
    }
  }
  return <form className="team-picker" onSubmit={event => {
    event.preventDefault();
    if (selected && !pending) void submit(selected.thread_id);
  }}>
    {threads.length ? <>
      <select className="team-control" autoFocus aria-label={t("teams.selectTeamMember")}
        value={selected?.thread_id ?? ""} disabled={pending} onChange={event => setSelection(event.target.value)}>
        <option value="" disabled>{t("teams.selectTeamMember")}</option>
        {threads.map(thread => <option key={thread.thread_id} value={thread.thread_id}>{thread.title || t("teams.untitled")}</option>)}
      </select>
      <button type="submit" className="button-with-icon panel-action" disabled={pending || !selected}>{t("teams.addTeamMember")}</button>
    </> : <span>{t("teams.noTeamMemberCandidates")}</span>}
    <button type="button" className="button-with-icon panel-action" disabled={pending} onClick={() => {
      setSelection(null);
      setFailure(null);
    }}>{t("dialogs.cancel")}</button>
    {failure ? <div role="alert" className="failure-summary">{failure}</div> : null}
  </form>;
}

const taskExecutionLabels: Record<string, "teams.queued" | "child.status.running" | "teams.paused" | "teams.executionFinished"> = {
  queued: "teams.queued", running: "child.status.running", paused: "teams.paused", finished: "teams.executionFinished",
};

function TeamMembershipEvents({ teamId, version, threads, load }: {
  teamId: string; version: number; threads: TeamThreadDTO[]; load: LoadMembershipChanges;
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
  if (result === null) return <div role="status">{t("teams.loadingMembershipHistory")}</div>;
  if (typeof result === "string") return <div className="bt-error-notice" role="alert">{t("teams.historyFailed", result)}</div>;
  if (result.length === 0) return <div>{t("teams.emptyMembershipHistory")}</div>;
  const titles = new Map(threads.map(thread => [thread.thread_id, thread.title]));
  return (
    <ul>
      {result.map(({ id, threadId, joined, at }) => (
        <li key={id}>{t(joined ? "teams.memberJoined" : "teams.memberLeft", titles.get(threadId) || t("teams.formerMember"))} · <time dateTime={at}>{formatDateTime(at)}</time></li>
      ))}
    </ul>
  );
}
