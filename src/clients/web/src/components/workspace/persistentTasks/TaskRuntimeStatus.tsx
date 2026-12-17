import PanelFeedback from '../../feedback/PanelFeedback.js';
import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import type { TaskRuntimeStatusDTO } from "../../../api/persistentTasks";

export default function TaskRuntimeStatus({ runtime }: { runtime: TaskRuntimeStatusDTO | null }) {
  if (!runtime || (runtime.state === "running" && !runtime.recovering_tasks)) return null;
  const remaining = formatNumber(runtime.recovering_tasks);
  if (runtime.state === "failed") return <PanelFeedback message={t("tasks.runtime.failed", runtime.error, remaining)} />;
  if (runtime.state === "running") return <PanelFeedback kind="info" message={t("tasks.runtime.runningRecovering", remaining)} />;
  const labels: Record<string, string> = { starting: t("tasks.runtime.starting"), stopping: t("tasks.runtime.stopping"), stopped: t("tasks.runtime.stopped") };
  return <PanelFeedback kind="warning" message={t("tasks.runtime.status", labels[runtime.state] ?? t("tasks.runtime.unknown", runtime.state), remaining)} />;
}
