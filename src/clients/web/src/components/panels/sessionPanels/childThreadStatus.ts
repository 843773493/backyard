import { t } from "../../../../../shared/core/i18n/index.js";
import type { ChildThreadStatus } from "../../../types/protocol";

const STATUS_LABELS: Record<ChildThreadStatus, string> = {
  idle: t("child.idle"),
  pending: t("child.pending"),
  running: t("child.running"),
  completed: t("child.completed"),
  failed: t("child.failed"),
};

export function childThreadStatusLabel(status: ChildThreadStatus): string {
  return STATUS_LABELS[status];
}

/** 状态徽标的配色类名；与 styles/session/childThreadPanel.css 中的状态变量对应。 */
const STATUS_CLASSES: Record<ChildThreadStatus, string> = {
  idle: "child-thread-status-idle",
  pending: "child-thread-status-pending",
  running: "child-thread-status-running",
  completed: "child-thread-status-completed",
  failed: "child-thread-status-failed",
};

export function childThreadStatusClass(status: ChildThreadStatus): string {
  return STATUS_CLASSES[status];
}
