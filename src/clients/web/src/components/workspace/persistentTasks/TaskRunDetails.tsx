import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import { taskLabel as label } from "./taskPresentation";
import { formatLocalTimestamp } from "../../../utils/format";
import { useEffect, useState } from "react";
import { inspectPersistentTaskRun, type PersistentTaskRunSummaryDTO, type PersistentTaskRunDetailDTO, type TaskThreadTargetDTO } from "../../../api/persistentTasks";
import type { GatewayWorkspaceRequestTarget } from "../../../api/workspaceIdentity";
import { errorMessage } from "../../../utils/errorMessage";

import PanelFeedback from '../../feedback/PanelFeedback';
import ListFeedback from '../../feedback/ListFeedback';
import PropertyList from '../../feedback/PropertyList';
import StructuredDataDetails from '../../feedback/StructuredDataDetails';

const time = (value: string | undefined) => value ? formatLocalTimestamp(value) : "—";

export default function TaskRunDetails({ apiPort, target, run, onOpenThread }: {
  apiPort: number; target: GatewayWorkspaceRequestTarget; run: PersistentTaskRunSummaryDTO;
  onOpenThread: (target: TaskThreadTargetDTO) => Promise<void>;
}) {
  const [version, setVersion] = useState(0);
  const [detail, setDetail] = useState<PersistentTaskRunDetailDTO | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [navigationError, setNavigationError] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();

    void inspectPersistentTaskRun(apiPort, target, run.task_id, run.run_id, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setDetail(value); setError(null); }
    }, (cause: unknown) => { if (!controller.signal.aborted) setError(errorMessage(cause)); });
    return () => controller.abort();
  }, [apiPort, target.gateway_id, target.workspace_id, run.task_id, run.run_id, run.updated_at, version]);
  const open = async (thread: TaskThreadTargetDTO) => {
    setNavigationError(undefined);
    try { await onOpenThread(thread); }
    catch (cause) { setNavigationError(errorMessage(cause)); }
  };
  const consumption = detail?.consumption;
  const receipt = detail?.input_receipt;
  const evaluation = run.evaluation;
  return <section aria-label={t("tasks.history.aria", run.run_id)}>
    <div className="persistent-task-actions">
      <button onClick={() => setVersion(value => value + 1)}>{t("tasks.history.refresh")}</button>
      {detail && error && <PanelFeedback message={error} summary={t("tasks.history.stale")} retry={() => setVersion(value => value + 1)} />}
      {detail?.evaluation_target && <button onClick={() => void open(detail.evaluation_target!)}>{t("tasks.history.openEvaluation")}</button>}
      {detail?.work_target && <button onClick={() => void open(detail.work_target!)}>{t("tasks.history.openWork")}</button>}
      {navigationError && <PanelFeedback message={navigationError} />}
    </div>
    {!detail && (error ? <ListFeedback kind="error" message={error} /> : <ListFeedback kind="loading" message={t("tasks.history.loadingDetail")} />)}
    {detail && <>
      <p>{t("tasks.history.triggered", time(run.scheduled_for ?? run.created_at), label(run.trigger_type), formatNumber(run.definition_revision))}</p>
      <p>{t(detail.run?.delivery?.mailbox_message_id ? "tasks.history.mailboxReceived"
        : consumption ? "tasks.history.consumed" : "tasks.history.notConsumed")}</p>
      {receipt && <p>{t("tasks.history.inputReceipt", label(receipt.disposition))}</p>}
      {receipt?.model_dispatch_state && <p>{t("tasks.history.dispatch", label(receipt.model_dispatch_state))}</p>}
      {detail.execution_outcome && <p>{t("tasks.history.outcome", label(detail.execution_outcome))}</p>}
      <StructuredDataDetails label={t("tasks.history.content")} value={detail.action_content} />
      <StructuredDataDetails label={t("tasks.history.decision")} value={detail.run?.decision?.result} />
      <StructuredDataDetails label={t("tasks.history.input")} value={detail.check_input} />
      <StructuredDataDetails label={t("tasks.history.configuration")} value={detail.configuration} />
    </>}
    <PropertyList entries={[
      [t("tasks.history.source"), run.delivery?.source_id],
      [t("tasks.history.execution"), receipt?.execution_id ?? run.delivery?.execution_id],
      [t("tasks.history.evaluationThread"), evaluation?.thread_uri ?? detail?.evaluation_target?.uri],
      [t("tasks.history.workThread"), detail?.work_target?.uri],
      [t("tasks.history.evaluationTask"), evaluation?.derived_task_id],
      [t("tasks.history.evaluationExecution"), evaluation?.execution_id],
      [t("tasks.history.modelCall"), receipt?.model_call_id ?? consumption?.model_call_id],
      [t("tasks.history.assembly"), receipt?.assembly_id ?? consumption?.assembly_id],
      [t("tasks.history.hash"), consumption?.request_hash],
    ]} />
  </section>;
}
