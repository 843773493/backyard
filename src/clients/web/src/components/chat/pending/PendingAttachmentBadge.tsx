import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import type { AttachmentRef } from "../../../types/backend";
import { TooltipText } from "../../overlays/TooltipButton";

export default function PendingAttachmentBadge({ attachments }: { attachments?: readonly AttachmentRef[] }) {
  if (!attachments?.length) return null;
  const count = formatNumber(attachments.length);
  const label = t("composer.submission.attachments", count);
  const names = attachments.map(attachment => attachment.name || t("composer.attachments.attachment"));
  return <TooltipText className="chat-pending-attachments" role="img" aria-label={label} tooltip={names.join("\n")}>
    <span className="codicon codicon-attach" aria-hidden="true" />
    <span aria-hidden="true">{count}</span>
  </TooltipText>;
}
