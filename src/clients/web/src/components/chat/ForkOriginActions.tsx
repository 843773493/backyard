import TooltipButton from "../overlays/TooltipButton";
import PanelFeedback from '../feedback/PanelFeedback.js';
import { createContext, useContext, useEffect, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { getSessionForkOrigin, retrySessionForkTasks } from "../../api/session/sessions";
import type { SessionForkOrigin } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";

export const OpenForkSourceContext = createContext<((uri: string, label?: string) => Promise<void>) | undefined>(undefined);

export function ForkOriginActions({ workspaceId, sessionId, threadId }: {
  workspaceId?: string | null; sessionId: string; threadId: string;
}) {
  const openSource = useContext(OpenForkSourceContext);
  const [origin, setOrigin] = useState<SessionForkOrigin | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [retrying, setRetrying] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setOrigin(null);
    setFailure(null);
    setRetrying(false);
    if (!openSource || !workspaceId) return;
    void getSessionForkOrigin(workspaceId, sessionId, threadId, controller.signal).then(result => {
      if (!controller.signal.aborted) setOrigin(result);
    }).catch(error => { if (!controller.signal.aborted) setFailure(error); });
    return () => controller.abort();
  }, [openSource, workspaceId, sessionId, threadId]);
  const pending = origin?.pending_persistent_tasks ?? [];
  const failureLabel = failure == null ? null : failureSummary(errorMessage(failure));
  return <>
    {origin && <TooltipButton type="button" className="button-with-icon" aria-label={t("navigation.fork.openSource")}
      tooltip={[t("navigation.fork.openSource"), origin.source_title, origin.anchor_preview].filter(Boolean).join(" · ")}
      onClick={() => {
        setFailure(null);
        void openSource?.(origin.source_uri, origin.source_title).catch(setFailure);
      }}>
      <span className="codicon codicon-repo-forked" aria-hidden="true" />
      <span className="button-label">{origin.source_title
        ? t("navigation.fork.sourceSummary", origin.source_title) : t("navigation.fork.openSource")}</span>
    </TooltipButton>}
    {workspaceId && pending.length > 0 && <TooltipButton type="button" className="button-with-icon" disabled={retrying}
      tooltip={pending.join(" · ")} onClick={() => {
        setFailure(null);
        setRetrying(true);
        void retrySessionForkTasks(workspaceId, sessionId, threadId).then(async errors => {
          setOrigin(await getSessionForkOrigin(workspaceId, sessionId, threadId));
          if (Object.keys(errors).length) setFailure(t("navigation.fork.taskCopyFailed", Object.values(errors).join(" · ")));
        }).catch(setFailure).finally(() => setRetrying(false));
      }}>
      <span className={`codicon codicon-refresh${retrying ? " codicon-modifier-spin" : ""}`} aria-hidden="true" />
      <span className="button-label">{t("navigation.fork.retryTaskCopy")}</span>
    </TooltipButton>}
    {failureLabel && <PanelFeedback summary={failureLabel} message={errorMessage(failure)} />}
  </>;
}
