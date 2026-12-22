import { useEffect, useState } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { listTeamMembershipChanges } from "../../../api/session/teams";
import type { TeamThreadDTO } from "../../../types/protocol_generated/backyard/workspace/v2/public";
import { formatDateTime } from "../../../utils/format";
import { errorMessage } from "../../../utils/errorMessage";
import TooltipButton from "../../overlays/TooltipButton";
import ListFeedback from "../../feedback/ListFeedback";
import PanelFeedback from "../../feedback/PanelFeedback";

export default function TeamMembershipHistory({ workspaceId, sessionId, teamId, version, threads, onClose }: {
  workspaceId: string; sessionId: string; teamId: string; version: number; threads: TeamThreadDTO[]; onClose: () => void;
}) {
  const [changes, setChanges] = useState<Awaited<ReturnType<typeof listTeamMembershipChanges>>>();
  const [error, setError] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const retry = () => setAttempt(n => n + 1);
  useEffect(() => {
    const controller = new AbortController();
    setError(undefined);
    void listTeamMembershipChanges(0, workspaceId, sessionId, teamId, controller.signal).then(result => {
      if (!controller.signal.aborted) setChanges(result);
    }, cause => {
      if (!controller.signal.aborted) setError(t("teams.historyFailed", errorMessage(cause)));
    });
    return () => controller.abort();
  }, [workspaceId, sessionId, teamId, version, attempt]);
  const titles = new Map(threads.map(thread => [thread.thread_id, thread.title]));
  return <section className="team-history">
    <header><strong>{t("teams.membershipHistory")}</strong>
      {changes && error && <PanelFeedback message={error} retry={retry} />}
      <TooltipButton type="button" className="resource-icon-button" aria-label={t("teams.closeHistory")}
        tooltip={t("teams.closeHistory")} onClick={onClose}><span className="codicon codicon-close" aria-hidden="true" /></TooltipButton>
    </header>
    {!changes ? error ? <ListFeedback kind="error" message={error} retry={retry} />
      : <ListFeedback kind="loading" message={t("teams.loadingMembershipHistory")} />
      : !changes.length ? <ListFeedback kind="empty" icon="history" message={t("teams.emptyMembershipHistory")} />
      : <ul>{changes.map(({ id, threadId, joined, at }) => (
        <li key={id}>{t(joined ? "teams.memberJoined" : "teams.memberLeft", titles.get(threadId) || t("teams.formerMember"))} · <time dateTime={at}>{formatDateTime(at)}</time></li>
      ))}</ul>}
  </section>;
}
