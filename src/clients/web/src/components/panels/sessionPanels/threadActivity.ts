import { t } from "../../../../../shared/core/i18n/index.js";
import type { ThreadActivity } from "../../../types/protocol";

const labels = {
  idle: t("child.idle"),
  pending: t("child.pending"),
  running: t("child.running"),
  waiting_user: t("child.waitingUser"),
  paused: t("child.paused"),
  queued: t("child.queued"),
  completed: t("child.completed"),
  interrupted: t("child.status.interrupted"),
  cancelled: t("child.status.cancelled"),
  failed: t("child.failed"),
} satisfies Record<ThreadActivity["status"], string>;

export function threadActivityLabel({ status, paused }: Pick<ThreadActivity, "status" | "paused">) {
  return paused && status !== "paused" ? `${labels[status]} · ${t("child.queuePaused")}` : labels[status];
}

export function threadActivityClass(status: ThreadActivity["status"]) {
  return `child-thread-status-${status}`;
}
