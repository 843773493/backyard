import { nodeKey, nodeAttributes } from "../../state/timeline/transcriptNodes";
import { t } from "../../../../shared/core/i18n/index.js";
import type { ReactNode } from "react";
import type { InternalExecutionDisplayItem, InternalDisplayProvenance } from "../../types/backend";

export default function InternalExecutionTranscriptItem({
  displayPart,
  sessionId,
  threadId,
  onOpenReport,
}: {
  displayPart: InternalExecutionDisplayItem;
  sessionId?: string | null;
  threadId?: string | null;
  onOpenReport?: (source: InternalDisplayProvenance) => void;
}): ReactNode {
  const source = displayPart.provenance;
  const canOpenReport = onOpenReport && source.source_session_id === sessionId
    && source.source_thread_id && source.source_thread_id !== threadId && source.source_turn_id;
  return (
    <article {...nodeAttributes(nodeKey({kind:"item",id:displayPart.item_id},"notice"))} className="chat-internal-execution-display" aria-label={t("chat.generatedSession")}>
      <span className="chat-internal-execution-label">{t("chat.generatedSession")}</span>
      <p className="chat-internal-execution-text">{displayPart.text}</p>
      {canOpenReport ? <button type="button" onClick={() => onOpenReport(source)}>{t("chat.sourceReport")}</button> : null}
    </article>
  );
}
