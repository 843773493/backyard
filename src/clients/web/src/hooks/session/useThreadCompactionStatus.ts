import { useEffect, useMemo, useState } from "react";
import { observeThreadCompaction } from "../../api/session/sessions";
import type { ThreadNoticeOwner } from "../../api/threadNotices";
import type { ThreadCompactionStatusDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";

export function useThreadCompactionStatus(owner: ThreadNoticeOwner | undefined, report: (message: string) => void) {
  const { port, workspaceKey, sessionId, threadId } = owner ?? {};
  const target = useMemo(() => port !== undefined && workspaceKey && sessionId && threadId
    ? { port, workspaceKey, sessionId, threadId } : undefined, [port, workspaceKey, sessionId, threadId]);
  const [observation, setObservation] = useState<{ target: ThreadNoticeOwner; status: ThreadCompactionStatusDTO }>();
  useEffect(() => {
    setObservation(undefined);
    if (!target) return;
    const controller = new AbortController();
    void observeThreadCompaction(target.port, target.workspaceKey, target.sessionId, target.threadId, controller.signal, status => {
      if (!controller.signal.aborted) {
        setObservation(["failed", "recompressing", "preparing_idle"].includes(status.status) ? { target, status } : undefined);
      }
    }).catch(error => {
      if (controller.signal.aborted) return;
      setObservation(undefined);
      report(errorMessage(error));
    });
    return () => controller.abort();
  }, [target, report]);
  return observation?.target === target ? observation?.status : undefined;
}
