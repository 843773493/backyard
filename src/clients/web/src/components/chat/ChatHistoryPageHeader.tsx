import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";

export default function ChatHistoryPageHeader({
  loadingOlderMessages,
}: {
  loadingOlderMessages: boolean;
}): React.ReactNode {
  return (
    <div className="chat-history-page-header" aria-busy={loadingOlderMessages}>
      {loadingOlderMessages ? <span className="chat-history-page-progress codicon codicon-loading codicon-modifier-spin" role="status" aria-label={t("chat.history.loadingOlder")} /> : null}
    </div>
  );
}
