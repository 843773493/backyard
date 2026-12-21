import type { ReactNode } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import CopyButton from "./CopyButton";

export default function DiagnosticDetails({ summary, label, text, children }: {
  summary: string; label: string; text: string; children?: ReactNode;
}) {
  return <div className="diagnostic-details bkyd-error-notice">
    <div className="failure-summary" role="alert">{summary}</div>
    <details>
      <summary className="bkyd-error-action">{label}</summary>
      <pre tabIndex={0}>{text}</pre>
      <CopyButton label={t("shell.copyDiagnostic")} text={text} />
      {children}
    </details>
  </div>;
}
