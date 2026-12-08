import { t } from "../../../shared/core/i18n/index.js";
import type { ComposerDelivery } from "../types/backend";

/** 投递边界文案与顺序的唯一来源；Composer、待处理队列条与操作条共用。 */
export const QUEUE_DISPATCH_POLICY_LABELS: Record<ComposerDelivery, string> = {
  after_execution: t("queueDispatch.afterExecution"),
  after_execution_interrupt: t("queueDispatch.afterExecutionInterrupt"),
  supplement: t("composer.steer.action"),
};

export const QUEUE_DISPATCH_POLICIES = Object.keys(
  QUEUE_DISPATCH_POLICY_LABELS,
) as ComposerDelivery[];
