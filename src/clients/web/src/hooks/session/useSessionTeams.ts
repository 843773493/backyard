import { listSessionTeams } from "../../api/session/teams";
import { useSessionDirectory, type SessionSource } from "./useSessionDirectory";

function readTeams(source: SessionSource, details: boolean, signal: AbortSignal) {
  return listSessionTeams(source.port, source.workspaceId, source.sessionId, details, signal);
}

export function useSessionTeams(source: SessionSource, enabled: boolean, details: boolean) {
  return useSessionDirectory(source, enabled, "teams", details, readTeams);
}
