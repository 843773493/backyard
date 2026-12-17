import { listSessionTeams } from "../../api/session/teams";
import { useSessionDirectory, type SessionDirectoryInvalidation, type SessionSource } from "./useSessionDirectory";

function readTeams(source: SessionSource, details: boolean, signal: AbortSignal) {
  return listSessionTeams(source.port, source.workspaceId, source.sessionId, details, signal);
}

export function useSessionTeams(event: SessionDirectoryInvalidation, details: boolean) {
  return useSessionDirectory(event, details, readTeams);
}
