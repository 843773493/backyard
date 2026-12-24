import ListFeedback from '../feedback/ListFeedback.js';
import PanelFeedback from '../feedback/PanelFeedback.js';
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from "../../../../shared/core/i18n/index.js";
import { useToolApprovals } from "../../hooks/sessionToolApprovals/useToolApprovals";
import type { ToolApproval } from "../../types/backend";
import ToolApprovalForm from "./approval/ToolApprovalForm";

export default function ToolApprovalPanel({ apiPort, workspaceId, sessionId, threadId, disabled = false }: {
  apiPort: number; workspaceId: string; sessionId: string; threadId: string; disabled?: boolean;
}) {
  const state = useToolApprovals(apiPort, workspaceId, sessionId, threadId, !disabled);
  const retry = disabled ? undefined : state.retry;
  const batches = new Map<string, ToolApproval[]>();
  for (const approval of state.approvals) {
    const key = `${approval.job_id}:${approval.checkpoint_id}`;
    batches.set(key, [...(batches.get(key) ?? []), approval]);
  }

  const acceptedCheckpoint = state.receipt?.status !== "rejected" ? state.receipt?.checkpoint_id : undefined;
  return <aside aria-label={t("chat.approval.panel")} className="composer-tool-approvals">
    {acceptedCheckpoint ? <p role="status">{t("chat.approval.accepted")}</p> : null}
    {!state.error && !acceptedCheckpoint && batches.size === 0 ? <p role="status">{t("chat.approval.waiting")}</p> : null}
    {state.error && (batches.size
      ? <span className="feedback-corner"><PanelFeedback message={state.error} summary={failureSummary(state.error)} retry={retry} /></span>
      : <ListFeedback kind="error" message={failureSummary(state.error)} retry={retry} />)}
    {[...batches].map(([key, approvals]) => <ToolApprovalForm key={key} approvals={approvals}
      disabled={disabled || state.busy || acceptedCheckpoint === approvals[0].checkpoint_id} onSubmit={state.submit} />)}
  </aside>;
}
