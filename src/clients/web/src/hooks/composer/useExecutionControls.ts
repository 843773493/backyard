import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { controlThreadExecution, getThreadExecutionControl, observeThreadExecution, type ExecutionControlAction } from "../../api/jobs";
import type { ThreadExecutionControlDTO } from "../../types/backend";
import { observationFailure, type ObservationFailure } from "../../api/stream/realtime";

/** 控制镜像仅来自后端；每次挂载归属独立，迟到回执不得进入另一 Thread。 */
export function useExecutionControls({ apiPort, workspaceId, sessionId, threadId, active, requireWrite }: {
  apiPort: number; workspaceId: string | null; sessionId: string | null; threadId: string | null;
  active: boolean;
  requireWrite?: () => void;
}) {
  // 同一个 Thread 恢复访问时也须等待本次观察，旧快照和错误随原观察失效。
  const owner = useMemo(() => ({ apiPort, workspaceId, sessionId, threadId, active }), [apiPort, workspaceId, sessionId, threadId, active]);
  const ownerRef = useRef(owner); ownerRef.current = owner;
  const activeRef = useRef(active); activeRef.current = active;
  const [value, setValue] = useState<{
    owner: typeof owner; snapshot: ThreadExecutionControlDTO | null; pending: boolean;
    command?: ObservationFailure; query?: ObservationFailure; subscription?: ObservationFailure;
  }>({ owner, snapshot: null, pending: false });
  const controllerRef = useRef<AbortController | null>(null);
  const requestVersion = useRef(0);
  const pendingRef = useRef(false);
  const reading = useRef<Promise<void>>();
  const refresh = useCallback(function refresh(): Promise<void> {
    const controller = controllerRef.current;
    if (!workspaceId || !sessionId || !threadId || !activeRef.current || pendingRef.current
      || ownerRef.current !== owner || !controller || controller.signal.aborted) return Promise.resolve();
    if (reading.current) return reading.current;
    const version = ++requestVersion.current;
    const valid = () => ownerRef.current === owner && !controller.signal.aborted && requestVersion.current === version;
    const request = getThreadExecutionControl(apiPort, workspaceId, sessionId, threadId, controller.signal)
      .then(snapshot => {
        if (valid()) setValue(previous => ({ ...previous, owner, snapshot, query: undefined }));
      }, cause => {
        if (!valid()) return;
        const query = observationFailure(cause, () => { if (valid()) void refresh(); });
        setValue(previous => ({ ...previous, owner, snapshot: null, query }));
      }).finally(() => { if (reading.current === request) reading.current = undefined; });
    return reading.current = request;
  }, [apiPort, workspaceId, sessionId, threadId, owner]);
  const current = value.owner === owner ? value : undefined;
  const snapshot = current?.snapshot ?? null;
  const pending = Boolean(current?.pending);

  useEffect(() => {
    if (!active || !workspaceId || !sessionId || !threadId) return;
    const controller = new AbortController();
    controllerRef.current = controller;
    pendingRef.current = false;
    reading.current = undefined;
    setValue({ owner, snapshot: null, pending: false });
    void observeThreadExecution(apiPort, workspaceId, sessionId, threadId, {
      disconnected: () => {
        if (controller.signal.aborted || ownerRef.current !== owner) return;
        ++requestVersion.current;
        reading.current = undefined;
        setValue(previous => ({ ...previous, snapshot: null }));
      },
      failure: subscription => {
        if (!controller.signal.aborted && ownerRef.current === owner) setValue(previous => ({ ...previous, subscription }));
      },
      control: snapshot => {
        if (controller.signal.aborted || ownerRef.current !== owner) return;
        ++requestVersion.current;
        reading.current = undefined;
        setValue(previous => ({ ...previous, snapshot, query: undefined }));
      },
    }, controller.signal).catch(cause => {
      if (!controller.signal.aborted && ownerRef.current === owner) {
        const subscription = observationFailure(cause);
        setValue(previous => ({ ...previous, snapshot: null, subscription }));
      }
    });
    return () => controller.abort();
  }, [active, apiPort, workspaceId, sessionId, threadId, owner]);

  const control = useCallback(async (action: ExecutionControlAction) => {
    requireWrite?.();
    const controller = controllerRef.current;
    if (!snapshot || !workspaceId || !activeRef.current || pendingRef.current || ownerRef.current !== owner || !controller || controller.signal.aborted) return;
    pendingRef.current = true;
    const version = ++requestVersion.current;
    reading.current = undefined;
    setValue(previous => ({ ...previous, pending: true, command: undefined }));
    try {
      const next = await controlThreadExecution(apiPort, workspaceId, snapshot, action, controller.signal);
      if (ownerRef.current === owner && !controller.signal.aborted) setValue(previous => ({ ...previous, snapshot: requestVersion.current === version ? next : previous.snapshot, pending: false }));
    } catch (cause) {
      if (ownerRef.current !== owner || controller.signal.aborted) return;
      const command = observationFailure(cause);
      pendingRef.current = false;
      setValue(previous => ({ ...previous, pending: false, command }));
      await refresh();
    } finally {
      if (ownerRef.current === owner) pendingRef.current = false;
    }
  }, [snapshot, workspaceId, owner, apiPort, refresh, requireWrite]);

  return { snapshot, pending, command: current?.command, query: current?.query, subscription: current?.subscription, control, refresh };
}
