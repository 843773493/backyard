import { createContext, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { failureDetails, failureSummary } from "../../../../shared/core/failurePresentation";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import type { TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import { copyTextToClipboard } from "../../utils/clipboard";
import { errorMessage } from "../../utils/errorMessage";
import { copyItemAction, useChatItemMenu } from "../chat/itemContextMenu";
import TooltipButton from "../overlays/TooltipButton";
import WarmActionDialog from "../overlays/WarmActionDialog";

/** 当前编辑器把历史失败交给同一会话状态栏呈现。 */
export const ThreadSystemNoticeContext = createContext<((notice: ThreadSystemNotice) => void) | null>(null);

const failureTitles = {
  submission: "thread.status.sendBlocked",
  execution: "chat.status.turnFailed",
  "execution-control": "thread.status.executionControlFailed",
  "composer-operation": "thread.status.composerOperationFailed",
  navigation: "thread.status.navigationFailed",
  activity: "thread.status.activityFailed",
  compaction: "thread.status.compactionFailed",
  "history-sync": "thread.status.historySyncFailed",
  "execution-sync": "thread.status.executionSyncFailed",
} as const;

function contextBudget(notice: ThreadSystemNotice) {
  const value = notice.details?.context_budget;
  return value && typeof value === "object" ? value as Record<string, unknown> : undefined;
}

export function noticeTitle(notice: ThreadSystemNotice) {
  if (notice.kind === "feedback") return notice.message;
  const budget = contextBudget(notice);
  return t(typeof budget?.input_tokens === "number" && typeof budget.input_budget_tokens === "number"
    ? "thread.status.contextBlocked" : failureTitles[notice.kind]);
}

function NoticeErrorDetails({ text, copyText }: { text: string; copyText: string }) {
  const [copyStatus, setCopyStatus] = useState("");
  const copy = async () => {
    try {
      await copyTextToClipboard(copyText);
      setCopyStatus(t("chat.actions.copied"));
    } catch (error) {
      setCopyStatus(t("child.copyFailed", errorMessage(error)));
    }
  };
  return <details className="thread-notice-error-details">
    <summary>{t("thread.status.errorDetails")}</summary>
    <div className="thread-system-notice-actions">
      <button className="thread-status-link" type="button" onClick={copy}>{t("thread.status.copyErrorDetails")}</button>
      <span role="status">{copyStatus}</span>
    </div>
    <pre>{text}</pre>
  </details>;
}

function NoticeMessage({ notice }: { notice: ThreadSystemNotice }) {
  const canCopy = notice.kind === "navigation" || notice.kind === "history-sync" || notice.kind === "execution-sync"
    || notice.kind === "composer-operation";
  const menu = useChatItemMenu(() => [copyItemAction(notice.diagnostic ?? notice.message)], canCopy);
  if (notice.kind === "compaction" && notice.message) return <p>{notice.message}</p>;
  const summary = notice.message ? failureSummary(notice.message) : t("chat.status.noDetails");
  const reason = notice.message ? failureDetails(notice.message, notice.details) : undefined;
  const jobReference = notice.jobId ? `job_id: ${notice.jobId}` : "";
  const details = [reason, jobReference].filter(Boolean).join("\n");
  const copyText = [reason ?? (notice.message ? summary : undefined), jobReference].filter(Boolean).join("\n");
  return <>
    <p {...menu}>{summary}</p>
    {details ? <NoticeErrorDetails key={copyText} text={details} copyText={copyText} /> : null}
  </>;
}

export function ThreadSystemNotices({ notices, onDismiss, historicalId, onLocate, onPickModel, onInspectContext, onRefreshExecution, retryExecution }: {
  notices: readonly ThreadSystemNotice[];
  onDismiss: (id: string) => void;
  historicalId?: string;
  onLocate?: (location: TranscriptNodeKey) => void;
  onPickModel?: (anchor: HTMLButtonElement) => void;
  onInspectContext?: () => void;
  onRefreshExecution?: () => void;
  retryExecution?: { noticeId: string; run: () => Promise<void> };
}) {
  const dismissLabel = t("child.dismiss");
  const [confirmRetry, setConfirmRetry] = useState<string>();
  const retry = retryExecution?.noticeId === confirmRetry ? retryExecution : undefined;
  if (confirmRetry && (!retry || !notices.some(notice => notice.id === confirmRetry))) setConfirmRetry(undefined);
  return <><ul className="thread-system-notices">
    {notices.map(notice => {
      const budget = contextBudget(notice);
      const input = budget?.input_tokens;
      const available = budget?.input_budget_tokens;
      const hasBudget = typeof input === "number" && typeof available === "number";
      const location = notice.location;
      const refresh = notice.onRetry ?? (notice.kind === "execution-control" ? onRefreshExecution : undefined);
      const canRetry = retryExecution?.noticeId === notice.id;
      return <li key={notice.id} className={`thread-system-notice${notice.kind === "feedback" ? "" : " needs-attention"}`}>
        <div className="thread-system-notice-heading">
          <strong>{noticeTitle(notice)}</strong>
          {historicalId !== notice.id && <TooltipButton type="button" className="composer-status-icon" aria-label={dismissLabel} tooltip={dismissLabel}
            onClick={() => onDismiss(notice.id)}><span className="codicon codicon-close" aria-hidden="true" /></TooltipButton>}
        </div>
        {notice.kind === "feedback" ? null : hasBudget
          ? <p>{t("thread.status.modelRequestBlocked")}</p> : <NoticeMessage notice={notice} />}
        {notice.hint ? <p>{notice.hint}</p> : null}
        {notice.recovery ? <p>{t("chat.status.stoppedLoop")}</p> : null}
        {(hasBudget && (onPickModel || onInspectContext) || location && onLocate || refresh || canRetry) ? <div className="thread-system-notice-actions">
          {hasBudget && onInspectContext ? <button className="thread-status-link" type="button" onClick={onInspectContext}>
            {t("thread.status.inspectContext")}</button> : null}
          {hasBudget && onPickModel ? <button className="thread-status-link" type="button" onClick={event => onPickModel(event.currentTarget)}>
            {t("thread.status.switchModelPlan")}</button> : null}
          {location && onLocate ? <button className="thread-status-link" type="button" onClick={() => onLocate(location)}>{t("thread.status.locateExecution")}</button> : null}
          {refresh ? <button className="thread-status-link" type="button" onClick={refresh}>{t("thread.status.refresh")}</button> : null}
          {canRetry ? <button className="thread-status-link" type="button" onClick={() => setConfirmRetry(notice.id)}>
            {t("chat.status.retryTurn")}</button> : null}
        </div> : null}
        {hasBudget ? <details className="thread-notice-budget">
          <summary>{t("thread.status.budgetDetails")}</summary>
          <dl>
            <div><dt>{t(budget?.scope === "retained" ? "thread.status.retainedInput" : "thread.status.requestInput")}</dt>
              <dd>{t(budget?.count_quality === "unknown" ? "thread.status.knownTokens" : "thread.status.estimatedTokens", formatNumber(input))}</dd></div>
            <div><dt>{t("thread.status.inputBudget")}</dt><dd>{t("thread.status.tokens", formatNumber(Math.max(available, 0)))}</dd></div>
            {typeof budget?.output_reservation_tokens === "number" ? <div><dt>{t("thread.status.outputReservation")}</dt>
              <dd>{t("thread.status.tokens", formatNumber(budget.output_reservation_tokens))}</dd></div> : null}
            {budget?.blocking_limit === "compaction" && typeof budget.apply_fraction === "number" ? <div>
              <dt>{t("thread.status.compactionLimit")}</dt><dd>{t("thread.status.tokens", formatNumber(Math.ceil(available * budget.apply_fraction)))}</dd></div> : null}
          </dl>
        </details> : null}
      </li>;
    })}
  </ul>
  {retry ? <WarmActionDialog open title={t("chat.status.retryTurn")} description={t("chat.turn.rewindWarning")}
    confirmText={t("chat.turn.retry")} onClose={() => setConfirmRetry(undefined)} onConfirm={retry.run} /> : null}</>;
}
