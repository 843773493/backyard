import { useMemo } from "react";
import { listSessionTeams } from "../../api/session/teams";
import type { SessionTeamDirectoryDTO } from "@backyard/protocol/json/workspace/v2/public";
import { useChildThreadLoader } from "./useChildThreadLoader";
import { useSessionDirectory, type SessionSource } from "./useSessionDirectory";

export function useSessionTeams(source: SessionSource, enabled: boolean, details: boolean, teamId?: string) {
  const teams = useSessionDirectory<SessionTeamDirectoryDTO>(source, enabled, "teams", details,
    (_, __, signal) => listSessionTeams(source.port, source.workspaceId, source.sessionId, details, signal),
    page => page.threads.length + page.items.reduce((n, team) => n + 1 + team.members.length + team.tasks.length, 0));
  const team = teamId ? teams.data?.items.find(item => item.team_id === teamId) : teams.data?.items[0];
  const members = team?.members.map(member => member.thread_id);
  const showActivity = enabled && details && Boolean(members?.length);
  const activity = useChildThreadLoader(source, showActivity, undefined, members);
  const activities = useMemo(() => {
    const items = new Map(activity.threads.map(row => [row.thread_id, row.activity]));
    if (activity.mainActivity) items.set(activity.mainActivity.thread_id, activity.mainActivity);
    return items;
  }, [activity.threads, activity.mainActivity]);
  return { ...teams, activities, error: teams.error ?? activity.error, loading: teams.loading || showActivity && activity.loading,
    refresh: activity.error && !teams.error ? activity.refresh : teams.refresh };
}
