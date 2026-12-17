import { t } from "../../../../../shared/core/i18n/index.js";

/** 执行和回合状态仅在展示时翻译，未识别的新状态保留原值。 */
export function executionStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    completed: t('child.status.completed'), completed_empty: t('child.status.completed_empty'),
    failed: t('child.status.failed'), interrupted: t('child.status.interrupted'),
    cancelled: t('child.status.cancelled'), execution_lost: t('child.status.execution_lost'),
    unknown: t('child.status.unknown'), pending: t('child.status.pending'), running: t('child.status.running'),
    truncated: t('chat.status.forkTruncated'),
  };
  return labels[status] ?? status;
}
