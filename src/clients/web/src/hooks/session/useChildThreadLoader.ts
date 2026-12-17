import { listChildThreads } from "../../api/session/sessions";
import { useSessionDirectory, type SessionDirectoryInvalidation, type SessionSource } from "./useSessionDirectory";

function readThreads(source: SessionSource, reportThreadId: string | undefined, signal: AbortSignal) {
  return listChildThreads(source.port, source.sessionId, source.workspaceId, reportThreadId, signal);
}

export function useChildThreadLoader(event: SessionDirectoryInvalidation, reportThreadId?: string) {
  const { data, ...state } = useSessionDirectory(event, reportThreadId, readThreads);
  return { ...state, threads: data?.items ?? [], loaded: Boolean(data) };
}
