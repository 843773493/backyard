import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import { truncateDisplayText } from "../../../utils/displayText";
import { resourceFileRootUri } from "../../../utils/workspaceFileReferences";
import WorkspaceFileReferenceLink from "../WorkspaceFileReferenceLink";

export const LARGE_USER_MESSAGE_RENDER_LIMIT = 20_000;

function ProgressiveUserMessage({
  content,
  internalLabel,
}: {
  content: string;
  internalLabel: string | null;
}): React.ReactNode {
  const [expanded, setExpanded] = React.useState(false);
  React.useEffect(() => setExpanded(false), [content]);
  const truncated = content.length > LARGE_USER_MESSAGE_RENDER_LIMIT && !expanded;
  const visibleContent = truncated
    ? `${truncateDisplayText(content, LARGE_USER_MESSAGE_RENDER_LIMIT)}\n\n…`
    : content;

  return (
    <div className="chat-user-text">
      {internalLabel ? (
        <span className="chat-internal-message-label">{internalLabel}</span>
      ) : null}
      {visibleContent.includes("backyard://") ? visibleContent.split(/(backyard:\/\/[^\s<>"`]+)(?=$|[\s<>"`])/u)
        .map((part, index) => part.startsWith("backyard://") && resourceFileRootUri(part) ? (
          <WorkspaceFileReferenceLink key={index} target={part} explicitLink exact>{part}</WorkspaceFileReferenceLink>
        ) : part) : visibleContent}
      {truncated ? (
        <button
          type="button"
          className="chat-user-show-full"
          onClick={() => setExpanded(true)}
        >
          {t("chat.user.full", formatNumber(content.length))}
        </button>
      ) : null}
    </div>
  );
}

export default React.memo(ProgressiveUserMessage);
