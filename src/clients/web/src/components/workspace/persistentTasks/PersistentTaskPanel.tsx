import PropertyList from '../../feedback/PropertyList';
import StructuredDataDetails from '../../feedback/StructuredDataDetails';
import PathLabel from '../../feedback/PathLabel.js';
import PanelFeedback from '../../feedback/PanelFeedback.js';
import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import { formatLocalTimestamp } from "../../../utils/format";
import { useEffect, useRef, useState } from "react";
import type { PersistentTaskDTO, PersistentTaskConfigurationDTO, TaskThreadTargetDTO } from "../../../api/persistentTasks";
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
type Editor = { task: PersistentTaskDTO | null; key: string; template: TaskTemplate | "goal" | null; targetUri?: string; goalSessionId?: string; saveFailed?: boolean };
const persistentTaskTemplates = [
  ["scheduled", "calendar", "tasks.template.scheduled", "tasks.template.scheduledHint"],
  ["script", "terminal", "tasks.type.script", "tasks.template.scriptHint"],
  ["model", "sparkle", "tasks.type.model", "tasks.template.modelHint"],
  ["custom", "settings-gear", "tasks.template.custom", "tasks.template.customHint"],
] as const;
export type TaskViewIntent = { sequence: number } & (
  { action: "list" } | { action: Exclude<PersistentTaskAction, TaskMutation>; task: PersistentTaskDTO }
);
export default function PersistentTaskPanel({ apiPort, target, sessionId, goalSessionId, hostError, onOpenSession, onOpenThread, onAction, intent, active = true }: {
  apiPort: number; target: GatewayWorkspaceRequestTarget; sessionId?: string; goalSessionId: string | null;
  onOpenThread: (target: TaskThreadTargetDTO) => Promise<void>;
  hostError?: string; onOpenSession: (sessionId: string) => Promise<void>;
  active?: boolean;
  onAction: DispatchPersistentTaskAction;
  intent?: TaskViewIntent;
}) {
  const state = usePersistentTasks(apiPort, target, sessionId, active);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [preparing, setPreparing] = useState(false);
  const [navigationError, setNavigationError] = useState<string | null>(null);
  const historyHeading = useRef<HTMLHeadingElement>(null);
  const focusedHistory = useRef<number>();
  const task = state.selected;
  const editable = task?.application_type === "persistent_task" && task.configuration;
  const problem = editable ? configurationProblem(editable) : null;
  const terminal = task?.lifecycle === "terminated" || task?.lifecycle === "complete";
  const detailOpen = Boolean(editor || task);
  const sessionGoalTask = sessionId ? state.items.find(item => item.goal?.session_id === sessionId) : undefined;
  const listItems = sessionId ? state.items.filter(item => item !== sessionGoalTask) : state.items;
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
        state.select(value.task_id);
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
  useEffect(() => {
    if (!intent || !state.loaded) return;
    setNavigationError(null);
    if (intent.action === "list") { back(); return; }
    const current = state.items.find(item => item.task_id === intent.task.task_id);
    if (!current) { setNavigationError(t("tasks.list.missing")); return; }
    if (intent.action === "edit") {
      const problem = intent.task.configuration && configurationProblem(intent.task.configuration);
      if (problem || !availableTaskActions(current).includes("edit")) {
        setNavigationError(problem || t("tasks.action.unavailable", t("tasks.action.edit"), current.lifecycle));
        return;
      }
    }
    // 打开意图仅应用展示态；编辑保存仍使用用户接受时的原 revision。
    void source(intent.task).run(intent.action);
  }, [intent?.sequence, state.loaded]);
  useEffect(() => {
    if (intent?.action !== "history" || task?.task_id !== intent.task.task_id || focusedHistory.current === intent.sequence) return;
    focusedHistory.current = intent.sequence;
    historyHeading.current?.focus();
  }, [intent?.sequence, task?.task_id]);

  const problemMessage = [hostError, navigationError, state.actionError].filter(Boolean).join("\n");
  return <section className={`persistent-tasks${sessionId ? " persistent-tasks-session" : ""}${detailOpen ? " has-detail" : ""}${listItems.length ? " has-rows" : ""}`} aria-label={sessionId ? t("tasks.list.sessionAria") : t("tasks.list.workspaceAria")}>
    <header className="persistent-task-heading">
      {detailOpen ? <TooltipButton className="persistent-task-back persistent-task-icon" type="button" disabled={preparing}
        aria-label={t("tasks.detail.back")} tooltip={t("tasks.detail.back")} onClick={back}>
        <span className="codicon codicon-arrow-left" aria-hidden="true" />
      </TooltipButton> : null}
      <h2>{sessionId ? t("tasks.list.sessionTitle") : t("tasks.list.title")}</h2>
      {!sessionId && state.items.length > 0 ? <span className="persistent-task-count">
        {t("tasks.list.count", formatNumber(state.items.length))}
      </span> : null}
      {problemMessage && <PanelFeedback message={problemMessage} />}
      <TaskRuntimeStatus runtime={state.runtime} />
      {state.loaded && state.listError && <PanelFeedback message={state.listError} retry={() => void state.refresh()} retrying={state.busy} />}
      <button className="persistent-task-primary" type="button" disabled={state.busy || preparing || editor?.template === null}
        onClick={() => { state.select(""); setEditor({ task: null, key: crypto.randomUUID(), template: null }); }}>
        <span className="codicon codicon-add" aria-hidden="true" />{t("tasks.list.create")}
      </button>
      <TooltipButton className="persistent-task-icon" type="button" disabled={state.busy}
        aria-label={t("tasks.list.refresh")} tooltip={t("tasks.list.refresh")} onClick={() => void state.refresh()}>
        <span className="codicon codicon-refresh" aria-hidden="true" />
      </TooltipButton>
    </header>
    {!state.loaded && state.listError ? <ListFeedback kind="error" message={state.listError} retry={() => void state.refresh()} retrying={state.busy} /> : null}
    <div className="persistent-task-layout">
      <div className="persistent-task-list" aria-label={t("tasks.list.aria")}>
        {!state.loaded && !state.listError ? <ListFeedback kind="loading" message={t(sessionId ? "tasks.list.loadingSession" : "tasks.list.loadingWorkspace")} /> : null}
        {sessionId && !detailOpen && state.sessionGoal ? <TaskGoalDetail apiPort={apiPort} workspaceId={target}
          sessionId={sessionId} snapshot={state.sessionGoal}
          onHistory={sessionGoalTask ? () => void dispatch("history", sessionGoalTask) : undefined} /> : null}
        {sessionId && listItems.length > 0 ? <h3 className="persistent-task-list-label">{t("tasks.list.associated")}</h3> : null}
        {state.loaded && !state.listError && !listItems.length ? <ListFeedback kind="empty" icon="checklist"
          message={t(sessionId ? "tasks.list.sessionEmpty" : "tasks.list.empty")} /> : null}
        {listItems.map((item) => <button className="persistent-task-row" type="button" key={item.task_id} aria-label={taskName(item)} aria-pressed={task?.task_id === item.task_id} onClick={() => void dispatch("details", item)}>
          <span className={`codicon codicon-${item.goal ? "target" : "checklist"}`} aria-hidden="true" />
          <strong>{taskName(item)}</strong>
          <span className="persistent-task-row-meta">{taskType(item)} · {taskSchedule(item)}</span>
          <span className={`persistent-task-badge is-${item.lifecycle}`}>{item.recovering ? t("tasks.list.recovering") : label(item.lifecycle)}</span>
          <span className="codicon codicon-chevron-right" aria-hidden="true" />
        </button>)}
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
        : editor && editor.template && editor.template !== "goal" ? <TaskEditor apiPort={apiPort} target={target} key={editor.key} template={editor.template} initialTargetUri={editor.targetUri} configuration={editor.task?.configuration ?? undefined} busy={state.busy}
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
            <PropertyList entries={[
              [t("tasks.editor.trigger"), taskSchedule(task)],
              [t("tasks.detail.workTarget"), editable.action?.target_uri && <PathLabel path={editable.action.target_uri} />],
              [t("tasks.detail.nextRun"), time(task.next_run_at)],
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
          {state.history?.nextBefore ? <button disabled={state.history.loading} onClick={state.loadOlder}>{t("tasks.history.older")}</button> : null}
          {state.history?.runs.length ? <TaskRunHistory apiPort={apiPort} target={target} runs={state.history.runs} onOpenThread={onOpenThread} /> : !state.history?.loading && !state.history?.error ? <p className="persistent-task-hint">{t("tasks.history.empty")}</p> : null}

        </> : null}
      </div> : null}
    </div>
  </section>;
}
