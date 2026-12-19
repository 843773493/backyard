import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { observeSessionControl } from "../../api/session/sessions";
import { errorMessage } from "../../utils/errorMessage";

export type SessionSource = { port: number; workspaceId: string; sessionId: string };

export interface SessionDirectorySnapshot<T> {
  data: T | undefined;
  error: string | null;
  loading: boolean;
  refresh(): void;
}

export function useSessionDirectory<T, S>(
  { port, workspaceId, sessionId }: SessionSource,
  enabled: boolean,
  directory: "child_threads" | "teams",
  scope: S,
  read: (source: SessionSource, scope: S, signal: AbortSignal) => Promise<T>,
): SessionDirectorySnapshot<T> {
  const source = useMemo(() => enabled ? { port, workspaceId, sessionId } : null, [port, workspaceId, sessionId, enabled]);
  const [observation, setObservation] = useState<{ source: SessionSource; error?: string }>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    void observeSessionControl(source.port, source.workspaceId, source.sessionId, controller.signal, () => {
      if (!controller.signal.aborted) setObservation({ source });
    }, directory).catch(error => {
      if (!controller.signal.aborted) setObservation({ source, error: errorMessage(error) });
    });
    return () => controller.abort();
  }, [source, directory, attempt]);

  const [snapshot, setSnapshot] = useState<{ source: SessionSource; scope: S; data?: T; error?: string }>();
  const fetchSnapshot = useRef<() => void>(() => {});
  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    let reading = false, dirty = false;
    fetchSnapshot.current = async () => {
      if (reading) { dirty = true; return; }
      reading = true;
      do {
        dirty = false;
        try {
          const data = await read(source, scope, controller.signal);
          if (!controller.signal.aborted) setSnapshot({ source, scope, data });
        } catch (error) {
          if (!controller.signal.aborted) setSnapshot(previous => ({
            source, scope, data: previous?.source === source && previous.scope === scope ? previous.data : undefined,
            error: errorMessage(error),
          }));
        }
      } while (dirty && !controller.signal.aborted);
      reading = false;
    };
    return () => { controller.abort(); fetchSnapshot.current = () => {}; };
  }, [source, scope, read]);

  const observed = source && observation?.source === source ? observation : null;
  useEffect(() => { if (observed) fetchSnapshot.current(); }, [observed, scope, read]);
  const refresh = useCallback(() => {
    if (observed?.error) setAttempt(value => value + 1);
    else fetchSnapshot.current();
  }, [observed]);
  const current = snapshot && snapshot.source === source && snapshot.scope === scope ? snapshot : null;
  const error = current?.error ?? observed?.error ?? null;
  return { data: current?.data, error, loading: !current && !error, refresh };
}
