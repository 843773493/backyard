import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { observeSessionControl } from "../../api/session/sessions";
import { errorMessage } from "../../utils/errorMessage";

// 同一编辑器共享会话控制库的失效通知，各目录独立读取、取消和报告错误。
export function useSessionControl(port: number, workspaceId: string, sessionId: string, enabled: boolean) {
  const source = useMemo(() => enabled ? { port, workspaceId, sessionId } : null, [port, workspaceId, sessionId, enabled]);
  const [event, setEvent] = useState<{ source: SessionSource; error?: string }>();
  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    void observeSessionControl(source.port, source.workspaceId, source.sessionId, controller.signal, () => {
      if (!controller.signal.aborted) setEvent({ source });
    }).catch(error => {
      if (!controller.signal.aborted) setEvent({ source, error: errorMessage(error) });
    });
    return () => controller.abort();
  }, [source]);
  return source && event?.source === source ? event : null;
}

export type SessionDirectoryInvalidation = ReturnType<typeof useSessionControl>;
export type SessionSource = { port: number; workspaceId: string; sessionId: string };

export function useSessionDirectory<T, S>(event: SessionDirectoryInvalidation, scope: S,
  read: (source: SessionSource, scope: S, signal: AbortSignal) => Promise<T>) {
  const source = event?.source;
  const [snapshot, setSnapshot] = useState<{ source: SessionSource; scope: S; data?: T; error?: string }>();
  const refresh = useRef<() => void>(() => {});
  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    let reading = false, dirty = false;
    refresh.current = async () => {
      if (reading) { dirty = true; return; }
      reading = true;
      do {
        dirty = false;
        try {
          const data = await read(source, scope, controller.signal);
          if (!controller.signal.aborted) setSnapshot({ source, scope, data });
        } catch (error) {
          if (!controller.signal.aborted) setSnapshot(previous => ({
            source, scope, data: previous?.source === source && previous.scope === scope ? previous.data : undefined, error: errorMessage(error),
          }));
        }
      } while (dirty && !controller.signal.aborted);
      reading = false;
    };
    return () => { controller.abort(); refresh.current = () => {}; };
  }, [source, scope, read]);
  const retry = useCallback(() => refresh.current(), []);
  useEffect(() => { if (event) retry(); }, [event, scope, read, retry]);
  const current = snapshot && snapshot.source === source && snapshot.scope === scope ? snapshot : null;
  const error = current?.error ?? event?.error ?? null;
  return { data: current?.data, error, loading: !current && !error, refresh: retry };
}
