import { useEffect } from "react";
import type { ConversationContentView } from "../../types/frontend";

export function useContentViewEffects({
  contentView,
  sessionId,
  refreshLLMRequestLogs,
}: {
  contentView: ConversationContentView;
  sessionId: string | null;
  refreshLLMRequestLogs: (sessionId: string) => Promise<void>;
}) {
  useEffect(() => {
    if (contentView !== "requests" || !sessionId) {
      return;
    }

    const timerId = window.setTimeout(() => {
      void refreshLLMRequestLogs(sessionId);
    }, 120);
    return () => window.clearTimeout(timerId);
  }, [
    contentView,
    refreshLLMRequestLogs,
    sessionId,
  ]);
}
