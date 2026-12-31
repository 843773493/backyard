import PanelFeedback from '../../feedback/PanelFeedback.js';
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { t } from "../../../../../shared/core/i18n/index.js";
import { useRef, useState } from "react";
import type { ToolApproval, ToolApprovalAction, ToolApprovalDecision, ToolApprovalDecisionType, ToolApprovalSubmitRequest } from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";

const labels: Record<ToolApprovalDecisionType, string> = {
  approve: t("chat.approval.approve"), edit: t("chat.approval.edit"), reject: t("chat.approval.reject"), respond: t("chat.approval.respond"),
};

const settingsFields = [
  ["target", t("chat.approval.settings.target")],
  ["scope", t("chat.approval.settings.scope")],
  ["source_diff", t("chat.approval.settings.sourceDiff")],
  ["effective_diff", t("chat.approval.settings.effectiveDiff")],
  ["outbound", t("chat.approval.settings.outbound")],
  ["activation", t("chat.approval.settings.activation")],
] as const;

function presentAction(action: ToolApprovalAction) {
  if (action.review_presentation !== "settings") return {
    choices: action.allowed_decisions, details: <pre>{JSON.stringify(action.args, null, 2)}</pre>,
  };
  // 只展示审批 owner 冻结的预览，绝不从模型提供的参数推断变更。
  let preview: unknown;
  try {
    preview = JSON.parse(action.description ?? "null");
  } catch {
    preview = null;
  }
  const fields = settingsFields.map(([key, label]) => {
    const value: unknown = preview && typeof preview === "object" ? Reflect.get(preview, key) : null;
    return typeof value === "string" && value.trim() ? <div key={key}><dt>{label}</dt><dd>{value}</dd></div> : null;
  });
  const valid = fields.every(Boolean);
  return {
    choices: action.allowed_decisions.filter(type => type === "reject" || (valid && type === "approve")),
    details: valid ? <>
      <dl className="settings-approval">{fields}</dl>
      <p>{t("chat.approval.settings.revise")}</p>
    </> : <p role="alert">{t("chat.approval.settings.invalid")}</p>,
  };
}

export default function ToolApprovalForm({ approvals, disabled, onSubmit }: {
  approvals: ToolApproval[]; disabled: boolean;
  onSubmit: (jobId: string, request: ToolApprovalSubmitRequest) => Promise<void>;
}) {
  const [error, setError] = useState<string | null>(null);
  const command = useRef<{ fingerprint: string; id: string } | null>(null);
  const [decisions, setDecisions] = useState<Record<string, string>>({});
  const batches = approvals.map(approval => ({
    ...approval, actions: approval.actions.map(action => ({ ...action, ...presentAction(action) })),
  }));
  return <form aria-label={t("chat.approval.title")} onSubmit={async (event) => {
    event.preventDefault();
    if (disabled) return;
    const data = new FormData(event.currentTarget);
    try {
      const responses = batches.map((approval) => ({ approval_id: approval.approval_id,
        decisions: approval.actions.map((action, index): ToolApprovalDecision => {
          const key = `${approval.approval_id}:${index}`;
          const selected = action.choices.find((type) => type === data.get(`${key}:type`));
          if (!selected) throw new Error(t("chat.approval.missing", action.name));
          const result: ToolApprovalDecision = { tool_call_id: action.tool_call_id, type: selected };
          if (selected === "edit") {
            const args: unknown = JSON.parse(String(data.get(`${key}:args`)));
            if (!args || Array.isArray(args) || typeof args !== "object") throw new Error(t("chat.approval.invalidArgs"));
            result.edited_action = { name: String(data.get(`${key}:name`)), args: args as Record<string, unknown> };
          }
          if (selected === "reject" || selected === "respond") result.message = String(data.get(`${key}:message`) ?? "");
          return result;
        }),
      }));
      const fingerprint = JSON.stringify(responses);
      if (command.current?.fingerprint !== fingerprint) command.current = { fingerprint, id: crypto.randomUUID() };
      setError(null);
      await onSubmit(approvals[0].job_id, { command_id: command.current.id,
        checkpoint_id: approvals[0].checkpoint_id, responses });
    } catch (failure) { setError(errorMessage(failure)); }
  }}>
    <h3>{t("chat.approval.confirm")}</h3>
    {batches.flatMap((approval) => approval.actions.map((action, index) => {
      const key = `${approval.approval_id}:${index}`;
      const selected = decisions[key];
      return <fieldset key={key} disabled={disabled} data-tool-call-id={action.tool_call_id}>
        <legend>{action.name}</legend>
        {action.details}
        <label>{t("chat.approval.decision")}<select required name={`${key}:type`} value={selected ?? ""}
          onChange={(event) => setDecisions((previous) => ({ ...previous, [key]: event.target.value }))}>
          <option value="" disabled>{t("chat.approval.choose")}</option>
          {action.choices.map((type) => <option key={type} value={type}>{labels[type]}</option>)}
        </select></label>
        {selected === "edit" ? <>
          <label>{t("chat.approval.toolName")}<input required name={`${key}:name`} defaultValue={action.name} /></label>
          <label>{t("chat.approval.args")}<textarea required name={`${key}:args`} defaultValue={JSON.stringify(action.args, null, 2)} rows={5} /></label>
        </> : null}
        {selected === "reject" || selected === "respond" ? <label>{selected === "respond" ? t("chat.approval.result") : t("chat.approval.reason")}
          <textarea name={`${key}:message`} required={selected === "respond"} rows={2} />
        </label> : null}
      </fieldset>;
    }))}
    <div className="feedback-actions">
      <button type="submit" disabled={disabled}>{t("chat.approval.submit")}</button>
      {error && <PanelFeedback message={error} summary={failureSummary(error)} />}
    </div>
  </form>;
}
