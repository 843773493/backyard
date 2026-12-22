import { listChildThreads } from "../../api/session/sessions";
import { useSessionDirectory, type SessionSource } from "./useSessionDirectory";

function readThreads(source: SessionSource, reportThreadId: string | undefined, signal: AbortSignal) {
  return listChildThreads(source.port, source.sessionId, source.workspaceId, reportThreadId, signal);
}

export function useChildThreadLoader(source: SessionSource, enabled: boolean, reportThreadId?: string) {
  const { data, ...state } = useSessionDirectory(source, enabled, "child_threads", reportThreadId, readThreads);
  return { ...state, threads: data?.items ?? [], loaded: Boolean(data) };
}
