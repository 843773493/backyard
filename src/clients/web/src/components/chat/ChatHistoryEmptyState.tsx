import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";
import type { TurnProjectionState } from "../../state/session/turnTimeline";

export default function ChatHistoryEmptyState({
  historyLoading,
  projectionState,
}: {
  historyLoading: boolean;
  projectionState: TurnProjectionState;
}): React.ReactNode {
  return (
    <div className="chat-stream-empty-history" role="status">
      {historyLoading ? (
        <>
          <div className="chat-stream-empty-title">{t("chat.history.latest")}</div>
          <div className="chat-stream-empty-detail">
            {t("chat.history.usable")}
          </div>
        </>
      ) : projectionState === "partial" ? (
        <>
          <div className="chat-stream-empty-title">{t("chat.history.migrating")}</div>
          <div className="chat-stream-empty-detail">
            {t("chat.history.migratingDetail")}
          </div>
        </>
      ) : (
        <>
          <div className="chat-stream-empty-title">{t("chat.history.empty")}</div>
          <div className="chat-stream-empty-detail">
            {t("chat.history.emptyDetail")}
          </div>
        </>
      )}
    </div>
  );
}
