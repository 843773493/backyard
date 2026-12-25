import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import { taskLabel as label } from "./taskPresentation";
import { formatLocalTimestamp } from "../../../utils/format";
import { useState } from "react";
import { type PersistentTaskRunSummaryDTO, type TaskThreadTargetDTO } from "../../../api/persistentTasks";
import type { GatewayWorkspaceRequestTarget } from "../../../api/workspaceIdentity";
import TaskRunDetails from './TaskRunDetails';
import PanelFeedback from '../../feedback/PanelFeedback';

const time = (value: string | undefined) => value ? formatLocalTimestamp(value) : "—";
const deliveryLabels = new Map([
  ["saved", t("tasks.history.saved")],
  ["accepted", t("tasks.history.accepted")],
  ["mailbox_received", t("tasks.history.mailboxReceived")],
]);

function RunRow({ apiPort, target, run, onOpenThread }: {
  apiPort: number; target: GatewayWorkspaceRequestTarget; run: PersistentTaskRunSummaryDTO;
  onOpenThread: (target: TaskThreadTargetDTO) => Promise<void>;
}) {
  const [expanded, setExpanded] = useState(false);
  return <li>
    <strong>{run.check_only ? t("tasks.action.checkOnly") : label(run.trigger_type)} · {label(run.phase)}</strong>
    <div>{t("tasks.history.revision", time(run.scheduled_for ?? run.created_at), formatNumber(run.definition_revision))}</div>
    {run.decision ? <div className="task-decision">{label(run.decision.decision)} · {run.decision.reason}</div> : null}
    {run.delivery ? <p>{deliveryLabels.get(run.delivery.state) ?? t("tasks.history.unknownDelivery", run.delivery.state)}</p> : null}
    {run.error && <PanelFeedback message={run.error} />}
    <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? t("tasks.history.collapse") : t("tasks.history.expand")}</button>
    {expanded ? <TaskRunDetails apiPort={apiPort} target={target} run={run} onOpenThread={onOpenThread} /> : null}
  </li>;
}

export default function TaskRunHistory(props: {
  apiPort: number; target: GatewayWorkspaceRequestTarget; runs: PersistentTaskRunSummaryDTO[];
  onOpenThread: (target: TaskThreadTargetDTO) => Promise<void>;
}) {
  return <ol className="persistent-task-runs">{props.runs.map((run) => <RunRow key={JSON.stringify([props.apiPort, props.target.gateway_id, props.target.workspace_id, run.task_id, run.run_id])} {...props} run={run} />)}</ol>;
}
