import PropertyList from '../../feedback/PropertyList';
import StructuredDataDetails from '../../feedback/StructuredDataDetails';
import PathLabel from '../../feedback/PathLabel.js';
import PanelFeedback from '../../feedback/PanelFeedback.js';
import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import { formatLocalTimestamp } from "../../../utils/format";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { isSettledTask, isTerminalTask, readPersistentTask, type PersistentTaskDTO, type PersistentTaskConfigurationDTO, type TaskThreadTargetDTO } from "../../../api/persistentTasks";
import type { GatewayWorkspaceRequestTarget } from "../../../api/workspaceIdentity";
import { getSessionMainThread } from "../../../api/session/sessions";
import { getWorkspace } from "../../../api/workspace";
import { usePersistentTasks } from "../../../hooks/persistentTasks/usePersistentTasks";
import { availableTaskActions, type DispatchPersistentTaskAction, type PersistentTaskAction, type PersistentTaskActionSource, type TaskMutation } from "../../../hooks/persistentTasks/taskActions";
import { errorMessage } from "../../../utils/errorMessage";
import TooltipButton from "../../overlays/TooltipButton";
import ListFeedback from '../../feedback/ListFeedback.js';
import TaskEditor, { configurationProblem, type TaskTemplate } from "./TaskEditor";
import TaskGoalDetail from "./TaskGoalDetail";
import TaskRunHistory from "./TaskRunHistory";
import TaskRuntimeStatus from "./TaskRuntimeStatus";
import { taskLabel as label, taskName, taskSchedule, taskType } from "./taskPresentation";

const time = (value: string | null | undefined) => value ? formatLocalTimestamp(value) : "—";
type Editor = { task: PersistentTaskDTO | null; copy?: PersistentTaskConfigurationDTO; key: string; template: TaskTemplate | "goal" | null; targetUri?: string; goalSessionId?: string; saveFailed?: boolean };
const persistentTaskTemplates = [
  ["scheduled", "calendar", "tasks.template.scheduled", "tasks.template.scheduledHint"],
  ["script", "terminal", "tasks.type.script", "tasks.template.scriptHint"],
  ["model", "sparkle", "tasks.type.model", "tasks.template.modelHint"],
  ["custom", "settings-gear", "tasks.template.custom", "tasks.template.customHint"],
] as const;
export type TaskViewIntent = { sequence: number } & (
  { action: "list" } | { action: "details"; taskId: string } | { action: Exclude<PersistentTaskAction, TaskMutation>; task: PersistentTaskDTO }
);
export default function PersistentTaskPanel({ apiPort, target, sessionId, goalSessionId, hostError, onOpenSession, onOpenThread, onAction, intent, reading, active = true }: {
  apiPort: number; target: GatewayWorkspaceRequestTarget; sessionId?: string; goalSessionId: string | null;
  onOpenThread: (target: TaskThreadTargetDTO) => Promise<void>;
  hostError?: string; onOpenSession: (sessionId: string) => Promise<void>;
  active?: boolean;
  onAction: DispatchPersistentTaskAction;
  intent?: TaskViewIntent;
  reading?: { taskId?: string; history?: string[] };
}) {
  const [showHistory, setShowHistory] = useState(Boolean(reading?.history));
  const [positions, setPositions] = useState<string[]>(reading?.history ?? []);
  const [restore, setRestore] = useState(reading?.taskId);
  const [lifecycle, setLifecycle] = useState("");
  const [kind, setKind] = useState("");
  const [sessionFilter, setSessionFilter] = useState<string>();
  const [archiveSelection, setArchiveSelection] = useState<string[]>([]);
  const [archiving, setArchiving] = useState(false);
  const scopedSession = sessionId ?? sessionFilter;
  const page = useMemo(() => showHistory ? { before: positions.at(-1), lifecycle, kind } : undefined,
    [showHistory, positions, lifecycle, kind]);
  const state = usePersistentTasks(apiPort, target, scopedSession, active, undefined, page);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [preparing, setPreparing] = useState(false);
  const [navigationError, setNavigationError] = useState<string | null>(null);
  const historyHeading = useRef<HTMLHeadingElement>(null);
  const historyPageButton = useRef<HTMLButtonElement>(null);
  const focusedHistory = useRef<number>();
  const task = state.selected;
  useLayoutEffect(() => {
    if (!reading) return;
    reading.history = showHistory ? positions : undefined;
    reading.taskId = task?.task_id ?? restore;
  }, [reading, task, positions, showHistory, restore]);
  const [pagingTask, setPagingTask] = useState<string>();
  const history = state.history;
  const editable = task?.application_type === "persistent_task" && task.configuration;
  const problem = editable ? configurationProblem(editable) : null;
  const terminal = Boolean(task && isTerminalTask(task));
  const detailOpen = Boolean(editor || task);
  const sessionGoalTask = sessionId ? state.items.find(item => item.goal?.session_id === sessionId) : undefined;
  const filters = ["active", "paused", "needs_attention", "complete", "terminated"];
  const kinds = [["task", t("tasks.type.persistentTask")], ["script", t("tasks.type.script")], ["model", t("tasks.type.model")]];
  if (!showHistory) kinds.unshift(["goal", "Goal"]);
  const listItems = showHistory ? state.catalog?.items ?? [] : state.items.filter(item => item !== sessionGoalTask
    && (!lifecycle || item.lifecycle === lifecycle)
    && (!kind || taskType(item) === kinds.find(([value]) => value === kind)?.[1]));
  const archiveCandidates = showHistory ? [] : listItems.filter(item => isSettledTask(item) && item.keep_visible);
  const archiveTargets = archiveCandidates.filter(item => archiveSelection.includes(item.task_id));
  const resetPage = () => { setPositions([]); setArchiveSelection([]); };
  const archiveSelected = async () => {
    setArchiving(true);
    try {
      for (const item of archiveTargets) {
        if (!await state.run(item, "archive", undefined, false)) return;
        setArchiveSelection(previous => previous.filter(id => id !== item.task_id));
      }
    } finally { setArchiving(false); }
  };
  const beginTemplate = async (template: TaskTemplate) => {
    setNavigationError(null); setPreparing(true);
    try {
      let targetUri: string | undefined;
      if (sessionId) {
        const [workspace, main] = await Promise.all([getWorkspace(apiPort, target), getSessionMainThread(apiPort, sessionId, target)]);
        targetUri = `backyard://workspace/${encodeURIComponent(workspace.workspace_id)}/resources/session/${encodeURIComponent(main.session_id)}/threads/${encodeURIComponent(main.thread_id)}`;
      }
      setEditor({ task: null, key: crypto.randomUUID(), template, targetUri });
    } catch (cause) { setNavigationError(errorMessage(cause)); }
    finally { setPreparing(false); }
  };
  const source = (value: PersistentTaskDTO): PersistentTaskActionSource => ({
    target: { ...target }, task: structuredClone(value),
    run: async (action, configuration) => {
      if (!state.isCurrent()) return false;
      if (action === "details" || action === "history" || action === "edit") {
        state.select(value.task_id, value);
        setEditor(action === "edit" ? { task: value, key: crypto.randomUUID(), template: "scheduled" } : null);
        return true;
      }
      return state.run(value, action, configuration);
    },
  });
  const dispatch = async (action: PersistentTaskAction, value: PersistentTaskDTO, configuration?: PersistentTaskConfigurationDTO) => {
    setNavigationError(null);
    try { return await onAction(action, source(value), configuration); }
    catch (cause) { setNavigationError(errorMessage(cause)); return false; }
  };
  const back = () => { setEditor(null); state.select(""); };
  const restoreId = !intent && !task && !editor && active && (!showHistory || state.catalog) ? restore : undefined;
  useEffect(() => { if (intent || task || editor) setRestore(undefined); }, [intent, task, editor]);
  useEffect(() => {
    if (!state.loaded || (!intent && !restoreId)) return;
    setNavigationError(null);
    if (intent?.action === "list") { back(); setShowHistory(false); setLifecycle(""); setKind(""); resetPage(); return; }
    const controller = new AbortController();
    const reveal = (current: PersistentTaskDTO) => {
      if (!intent) { state.select(current.task_id, current); return; }
      if (intent.action === "edit") {
        const problem = intent.task.configuration && configurationProblem(intent.task.configuration);
        if (problem || !availableTaskActions(current).includes("edit")) {
          setNavigationError(problem || t("tasks.action.unavailable", t("tasks.action.edit"), current.lifecycle));
          return;
        }
      }
      // 编辑保存仍使用用户选择时的原 revision，详情使用当前快照。
      void source(intent.action === "edit" ? intent.task : current).run(intent.action);
    };
    const taskId = intent ? ("taskId" in intent ? intent.taskId : intent.task.task_id) : restoreId;
    if (!taskId) return;
    // 任务可能已结算或移出原页，当前列表和分页都不能证明它已删除。
    const current = state.items.find(item => item.task_id === taskId) ?? state.catalog?.items.find(item => item.task_id === taskId);
    if (current) reveal(current);
    else void readPersistentTask(apiPort, target, taskId, controller.signal, scopedSession)
      .then(value => { if (!controller.signal.aborted) reveal(value); })
      .catch(cause => { if (!controller.signal.aborted) { setNavigationError(errorMessage(cause)); setRestore(undefined); } });
    return () => controller.abort();
  }, [intent?.sequence, state.loaded, scopedSession, restoreId]);
  useEffect(() => {
    if (intent?.action !== "history" || task?.task_id !== intent.task.task_id || focusedHistory.current === intent.sequence) return;
    focusedHistory.current = intent.sequence;
    historyHeading.current?.focus();
  }, [intent?.sequence, task?.task_id]);
  useLayoutEffect(() => {
    if (!pagingTask || history?.loading) return;
    if (pagingTask === task?.task_id && !history?.nextBefore && historyPageButton.current?.matches(":focus")) {
      historyHeading.current?.focus();
    }
    setPagingTask(undefined);
  }, [history?.loading, history?.nextBefore, pagingTask, task?.task_id]);

  const problemMessage = [hostError, navigationError, state.actionError].filter(Boolean).join("\n");
  const listLoading = showHistory ? !state.catalog : !state.loaded;
  const listError = showHistory ? state.catalog?.error : state.listError;
  return <section className={`persistent-tasks${sessionId ? " persistent-tasks-session" : ""}${detailOpen ? " has-detail" : ""}${listItems.length ? " has-rows" : ""}`} aria-label={sessionId ? t("tasks.list.sessionAria") : t("tasks.list.workspaceAria")}>
    <header className="persistent-task-heading">
      {detailOpen ? <TooltipButton className="persistent-task-back persistent-task-icon" type="button" disabled={preparing}
        aria-label={t("tasks.detail.back")} tooltip={t("tasks.detail.back")} onClick={back}>
        <span className="codicon codicon-arrow-left" aria-hidden="true" />
      </TooltipButton> : null}
      <h2>{sessionId ? t("tasks.list.sessionTitle") : t("tasks.list.title")}</h2>
      {!sessionId && !showHistory && listItems.length > 0 ? <span className="persistent-task-count">
        {t("tasks.list.count", formatNumber(listItems.length))}
      </span> : null}
      {problemMessage && <PanelFeedback message={problemMessage} />}
      <TaskRuntimeStatus runtime={state.runtime} />
      {state.loaded && state.listError && <PanelFeedback message={state.listError} retry={() => void state.refresh()} retrying={state.busy} />}
      <button className="persistent-task-primary" type="button" disabled={state.busy || preparing || editor?.template === null}
        onClick={() => { state.select(""); setEditor({ task: null, key: crypto.randomUUID(), template: null }); }}>
        <span className="codicon codicon-add" aria-hidden="true" />{t("tasks.list.create")}
      </button>
      <TooltipButton className="persistent-task-icon" type="button" disabled={state.busy}
        aria-label={t("tasks.list.refresh")} tooltip={t("tasks.list.refresh")} onClick={() => showHistory ? state.refreshCatalog() : void state.refresh()}>
        <span className="codicon codicon-refresh" aria-hidden="true" />
      </TooltipButton>
    </header>
    {!state.loaded && state.listError ? <ListFeedback kind="error" message={state.listError} retry={() => void state.refresh()} retrying={state.busy} /> : null}
    <div className="persistent-task-layout">
      <div className="persistent-task-list" aria-label={t("tasks.list.aria")}>
        <div className="persistent-task-views" role="group" aria-label={t("tasks.list.views")}>
          {[false, true].map(historical => <button key={String(historical)} type="button" disabled={archiving}
            aria-pressed={showHistory === historical} onClick={() => {
              if (showHistory === historical) return;
              back(); setShowHistory(historical); setKind(""); setLifecycle(""); resetPage();
            }}>{t(historical ? "tasks.list.historyView" : "tasks.list.currentView")}</button>)}
          {!sessionId && goalSessionId ? <label className="persistent-task-filter"><input type="checkbox" disabled={archiving}
            checked={Boolean(sessionFilter)} onChange={event => {
              back(); setSessionFilter(event.target.checked ? goalSessionId : undefined); resetPage();
            }} />{t("tasks.list.thisSession")}</label> : null}
          {!sessionId ? <>
            <select aria-label={t("tasks.list.filterStatus")} value={lifecycle} disabled={archiving}
              onChange={event => { setLifecycle(event.target.value); resetPage(); }}>
              <option value="">{t("tasks.list.filterStatus")}</option>
              {(showHistory ? filters.slice(-2) : filters).map(value => <option key={value} value={value}>{label(value)}</option>)}
            </select>
            <select aria-label={t("tasks.list.filterKind")} value={kind} disabled={archiving}
              onChange={event => { setKind(event.target.value); resetPage(); }}>
              <option value="">{t("tasks.list.filterKind")}</option>
              {kinds.map(([value, title]) => <option key={value} value={value}>{title}</option>)}
            </select>
          </> : null}
          {archiveTargets.length > 0 ? <button type="button" disabled={archiving || state.busy}
            onClick={() => void archiveSelected()}>{t("tasks.list.archiveSelected", formatNumber(archiveTargets.length))}</button> : null}
        </div>
        {listLoading ? <ListFeedback kind="loading" message={t(showHistory ? "tasks.list.loadingHistory" : sessionId ? "tasks.list.loadingSession" : "tasks.list.loadingWorkspace")} /> : null}
        {showHistory && listError ? <ListFeedback kind="error" message={listError} retry={state.refreshCatalog} /> : null}
        {sessionId && !showHistory && !detailOpen && state.sessionGoal ? <TaskGoalDetail apiPort={apiPort} workspaceId={target}
          sessionId={sessionId} snapshot={state.sessionGoal}
          onHistory={sessionGoalTask ? () => void dispatch("history", sessionGoalTask) : undefined} /> : null}
        {!listLoading && !listError && !listItems.length ? <ListFeedback kind="empty" icon="checklist"
          message={t(showHistory ? "tasks.list.emptyHistory" : "tasks.list.emptyCurrent")} /> : null}
        {listItems.map((item) => <div className="persistent-task-list-entry" key={item.task_id}>
          {!sessionId && !showHistory && item.keep_visible ? <input type="checkbox" disabled={archiving} aria-label={t("tasks.list.selectArchive", taskName(item))}
            checked={archiveSelection.includes(item.task_id)} onChange={event => {
              const checked = event.target.checked;
              setArchiveSelection(previous => checked ? [...previous, item.task_id] : previous.filter(id => id !== item.task_id));
            }} /> : null}
          <button className="persistent-task-row" type="button" aria-label={taskName(item)} aria-pressed={task?.task_id === item.task_id} onClick={() => void dispatch("details", item)}>
          <span className={`codicon codicon-${item.goal ? "target" : "checklist"}`} aria-hidden="true" />
          <strong>{taskName(item)}</strong>
          <span className="persistent-task-row-meta">{taskType(item)} · {isSettledTask(item) ? time(item.updated_at) : taskSchedule(item)}</span>
          <span className={`persistent-task-badge is-${item.lifecycle}`}>{item.recovering ? t("tasks.list.recovering") : label(item.terminal_pending ? item.phase : item.lifecycle)}</span>
          <span className="codicon codicon-chevron-right" aria-hidden="true" />
          </button>
        </div>)}
        {showHistory && (positions.length > 0 || state.catalog?.next) ? <div className="persistent-task-views">
          <button type="button" disabled={!positions.length || archiving} onClick={() => {
            setPositions(previous => previous.slice(0, -1)); setArchiveSelection([]);
          }}>{t("tasks.list.newerHistory")}</button>
          <button type="button" disabled={!state.catalog?.next || archiving} onClick={() => {
            if (state.catalog?.next) setPositions(previous => [...previous, state.catalog!.next!]);
            setArchiveSelection([]);
          }}>{t("tasks.list.olderHistory")}</button>
        </div> : null}
      </div>
      {detailOpen ? <div className="persistent-task-detail" aria-busy={Boolean(state.history?.loading)} aria-label={t("tasks.detail.aria")}>
        {editor?.template === null ? <section aria-label={t("tasks.template.aria")} aria-busy={preparing}>
          <h3>{t("tasks.template.title")}</h3>
          <div className="persistent-task-templates">
            {!sessionId ? <button type="button" aria-label="Goal" disabled={!goalSessionId || preparing}
              onClick={() => goalSessionId && setEditor({ ...editor, template: "goal", goalSessionId })}>
              <span className="codicon codicon-target" aria-hidden="true" />
              <strong>Goal</strong><span>{t(goalSessionId ? "tasks.template.goalHint" : "tasks.template.selectSession")}</span>
            </button> : null}
            {persistentTaskTemplates.map(([template, icon, title, hint]) => <button type="button" aria-label={t(title)} disabled={preparing} key={template}
              onClick={() => void beginTemplate(template)}>
              <span className={`codicon codicon-${icon}`} aria-hidden="true" /><strong>{t(title)}</strong><span>{t(hint)}</span>
            </button>)}
          </div>
        </section> : editor?.template === "goal" && editor.goalSessionId ? <TaskGoalDetail key={editor.goalSessionId} apiPort={apiPort}
          workspaceId={target} sessionId={editor.goalSessionId} goal={state.items.find((item) => item.goal?.session_id === editor.goalSessionId)?.goal ?? undefined} />
        : editor && editor.template && editor.template !== "goal" ? <TaskEditor apiPort={apiPort} target={target} key={editor.key} template={editor.template} initialTargetUri={editor.targetUri} configuration={editor.task?.configuration ?? editor.copy} creating={!editor.task} busy={state.busy}
          onCancel={() => setEditor(null)} onSave={async (configuration) => {
            // 首次提交冻结编辑开始时的版本；失败重读后，用户重试才采用最新版本，草稿不重建。
            const base = editor.task && editor.saveFailed
              ? state.items.find(item => item.task_id === editor.task!.task_id) ?? editor.task : editor.task;
            const saved = base ? await dispatch("update", base, configuration) : await state.create(configuration, editor.key);
            if (!saved) setEditor(current => current?.key === editor.key ? { ...current, saveFailed: true } : current);
            return saved;
          }} /> : task ? <>
          {!task.goal ? <>
            <h3>{taskName(task)}</h3>
            <p><span className={`persistent-task-badge is-${task.lifecycle}`}>{label(task.lifecycle)}</span> {label(task.phase)}</p>
          </> : null}

          {task.reason ? <p className="persistent-task-reason">{task.reason}</p> : null}
          {editable ? <>
            {terminal ? <div className="persistent-task-actions">
              {isSettledTask(task) ? <button type="button" disabled={state.busy} onClick={() => void dispatch(task.keep_visible ? "archive" : "keep_visible", task)}>
                {t(task.keep_visible ? "tasks.action.archive" : "tasks.action.keepVisible")}
              </button> : null}
              <button type="button" disabled={state.busy || Boolean(problem)} onClick={() => {
                setEditor({ task: null, copy: structuredClone(editable), key: crypto.randomUUID(), template: "scheduled" });
              }}>{t("tasks.action.copy")}</button>
            </div> : <>
            <div className="persistent-task-actions">
              {task.lifecycle === "active" ? <button disabled={state.busy} onClick={() => void dispatch("pause", task)}>{t("tasks.action.pause")}</button> : !terminal ? <button disabled={state.busy} onClick={() => void dispatch("resume", task)}>{t("tasks.action.resume")}</button> : null}
              <button disabled={state.busy || terminal || Boolean(problem)} onClick={() => void dispatch("edit", task)}>{t("tasks.action.edit")}</button>
              <button disabled={state.busy || task.lifecycle !== "active"} onClick={() => void dispatch("check", task)}>{t("tasks.action.check")}</button>
              <button disabled={state.busy || terminal} onClick={() => void dispatch("checkOnly", task)}>{t("tasks.action.checkOnly")}</button>
              <details key={task.task_id}><summary>{t("tasks.action.more")}</summary>
                <button disabled={state.busy || terminal} onClick={() => void dispatch("terminate", task)}>{t("tasks.action.terminate")}</button>
              </details>
              {problem && <PanelFeedback message={problem} />}
            </div>
            <p className="persistent-task-hint">{t("tasks.detail.dryRunHint")}</p>
            </>}
            <PropertyList entries={[
              [t("tasks.editor.trigger"), taskSchedule(task)],
              [t("tasks.detail.workTarget"), editable.action?.target_uri && <PathLabel path={editable.action.target_uri} />],
              [t(terminal ? "tasks.detail.lastUpdated" : "tasks.detail.nextRun"), time(terminal ? task.updated_at : task.next_run_at)],
            ]} />
            <StructuredDataDetails label={t("tasks.detail.content")} value={editable.context?.content} />
            <StructuredDataDetails label={t("tasks.detail.advanced")} value={editable}>
              <code>{t("tasks.detail.taskId", task.task_id)}</code>
            </StructuredDataDetails>
          </> : task.goal ? <>
            <TaskGoalDetail key={task.goal.session_id} apiPort={apiPort} workspaceId={target} sessionId={task.goal.session_id}
              snapshot={state.sessionGoal} goal={task.goal} />
            {!sessionId ? <button type="button" onClick={() => {
              setNavigationError(null);
              void onOpenSession(task.goal!.session_id).catch((cause: unknown) => setNavigationError(errorMessage(cause)));
            }}>{t("tasks.detail.openSession")}</button> : null}
          </> : <div className="bkyd-error-notice" role="alert">{t("tasks.detail.unsupported", task.application_type, task.application_version)}</div>}
          <h4 ref={historyHeading} tabIndex={-1}>{t("tasks.history.title")} {state.history?.error && <PanelFeedback message={state.history.error} />}</h4>
          {(history?.nextBefore || pagingTask === task.task_id) && <button ref={historyPageButton} type="button"
            className="persistent-task-history-page" aria-disabled={Boolean(history?.loading || !history?.nextBefore)}
            onClick={() => {
              if (history?.loading || !history?.nextBefore || pagingTask) return;
              setPagingTask(task.task_id);
              state.loadOlder();
            }}>{t("tasks.history.older")}</button>}
          {state.history?.runs.length ? <TaskRunHistory apiPort={apiPort} target={target} runs={state.history.runs} onOpenThread={onOpenThread} /> : !state.history?.loading && !state.history?.error ? <p className="persistent-task-hint">{t("tasks.history.empty")}</p> : null}

        </> : null}
      </div> : null}
    </div>
  </section>;
}
