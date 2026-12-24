import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { HttpRequestError } from "../../api/http";
import { observeSessionControl } from "../../api/session/sessions";
import { errorMessage } from "../../utils/errorMessage";

function invalidatesDirectory(error: unknown) {
  return error instanceof HttpRequestError && [401, 403, 404, 410].includes(error.status);
}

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
  const source = useMemo(() => ({ port, workspaceId, sessionId }), [port, workspaceId, sessionId]);
  const [observation, setObservation] = useState<{ source: SessionSource; signal: AbortSignal; error?: string }>();
  const [snapshot, setSnapshot] = useState<{ source: SessionSource; scope: S; data?: T; error?: string }>();
  const [attempt, setAttempt] = useState(0);
  const pendingRead = useRef<AbortController>();
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    void observeSessionControl(source.port, source.workspaceId, source.sessionId, controller.signal, () => {
      if (!controller.signal.aborted) setObservation({ source, signal: controller.signal });
    }, directory).catch(error => {
      if (controller.signal.aborted) return;
      if (invalidatesDirectory(error)) {
        pendingRead.current?.abort();
        setSnapshot(previous => previous?.source === source ? undefined : previous);
      }
      setObservation({ source, signal: controller.signal, error: errorMessage(error) });
    });
    return () => controller.abort();
  }, [source, directory, enabled, attempt]);
  const fetchSnapshot = useRef<() => void>(() => {});
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    pendingRead.current = controller;
    let reading = false, dirty = false;
    fetchSnapshot.current = async () => {
      if (controller.signal.aborted) return;
      if (reading) { dirty = true; return; }
      reading = true;
      do {
        dirty = false;
        try {
          const data = await read(source, scope, controller.signal);
          if (!controller.signal.aborted) setSnapshot({ source, scope, data });
        } catch (error) {
          if (!controller.signal.aborted) setSnapshot(previous => ({
            source, scope, data: !invalidatesDirectory(error) && previous?.source === source && previous.scope === scope ? previous.data : undefined,
            error: errorMessage(error),
          }));
        }
      } while (dirty && !controller.signal.aborted);
      reading = false;
    };
    return () => { controller.abort(); fetchSnapshot.current = () => {}; };
  }, [source, scope, read, enabled, attempt]);

  const observed = observation?.source === source ? observation : null;
  useEffect(() => {
    if (enabled && observed && !observed.signal.aborted && !observed.error) fetchSnapshot.current();
  }, [enabled, observed, scope, read]);
  const refresh = useCallback(() => {
    if (observed?.error) setAttempt(value => value + 1);
    else fetchSnapshot.current();
  }, [observed]);
  const current = snapshot && snapshot.source === source && snapshot.scope === scope ? snapshot : null;
  const error = current?.error ?? observed?.error ?? null;
  return { data: current?.data, error, loading: !current && !error, refresh };
}
