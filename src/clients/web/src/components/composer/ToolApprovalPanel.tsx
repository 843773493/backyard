import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from "../../../../shared/core/i18n/index.js";
import { useToolApprovals } from "../../hooks/sessionToolApprovals/useToolApprovals";
import type { ToolApproval } from "../../types/backend";
import ToolApprovalForm from "../chat/approval/ToolApprovalForm";

export default function ToolApprovalPanel({ apiPort, workspaceId, sessionId, threadId, disabled }: {
  apiPort: number; workspaceId: string; sessionId: string; threadId: string; disabled?: boolean;
}) {
  const state = useToolApprovals(apiPort, workspaceId, sessionId, threadId);
  const batches = new Map<string, ToolApproval[]>();
  for (const approval of state.approvals) {
    const key = `${approval.job_id}:${approval.checkpoint_id}`;
    batches.set(key, [...(batches.get(key) ?? []), approval]);
  }

  const acceptedCheckpoint = state.receipt?.status !== "rejected" ? state.receipt?.checkpoint_id : undefined;
  return <aside aria-label={t("chat.approval.panel")} className="composer-tool-approvals">
    {acceptedCheckpoint ? <p role="status">{t("chat.approval.accepted")}</p> : null}
    {!state.error && !acceptedCheckpoint && batches.size === 0 ? <p role="status">{t("chat.approval.waiting")}</p> : null}
    {state.error ? <div className="bt-error-notice" role="alert"><span className="failure-summary">{failureSummary(state.error)}</span><button type="button" className="bt-error-action" disabled={disabled} onClick={() => void state.retry()}>{t("chat.approval.reload")}</button></div> : null}
    {[...batches].map(([key, approvals]) => <ToolApprovalForm key={key} approvals={approvals}
      disabled={disabled || state.busy || acceptedCheckpoint === approvals[0].checkpoint_id} onSubmit={state.submit} />)}
  </aside>;
}
