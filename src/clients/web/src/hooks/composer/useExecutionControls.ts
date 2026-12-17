import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { controlThreadExecution, getThreadExecutionControl, observeThreadExecution, type ExecutionControlAction } from "../../api/jobs";
import type { ThreadExecutionControlDTO } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";
import { t } from "../../../../shared/core/i18n/index.js";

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
    owner: typeof owner; snapshot: ThreadExecutionControlDTO | null; pending: boolean; error: string;
  }>({ owner, snapshot: null, pending: false, error: "" });
  const controllerRef = useRef<AbortController | null>(null);
  const requestVersion = useRef(0);
  const pendingRef = useRef(false);
  const refresh = useCallback(async () => {
    const controller = controllerRef.current;
    if (!workspaceId || !sessionId || !threadId || !activeRef.current || pendingRef.current || ownerRef.current !== owner || !controller || controller.signal.aborted) return;
    const version = ++requestVersion.current;
    try {
      const snapshot = await getThreadExecutionControl(apiPort, workspaceId, sessionId, threadId, controller.signal);
      if (ownerRef.current === owner && !controller.signal.aborted && requestVersion.current === version) {
        setValue(previous => ({ owner, snapshot, pending: previous.owner === owner && previous.pending, error: "" }));
      }
    } catch (cause) {
      if (ownerRef.current === owner && !controller.signal.aborted && requestVersion.current === version) {
        setValue({ owner, snapshot: null, pending: false, error: errorMessage(cause) });
        throw cause;
      }
    }
  }, [apiPort, workspaceId, sessionId, threadId, owner]);
  const snapshot = value.owner === owner ? value.snapshot : null;
  const pending = value.owner === owner && value.pending;
  const error = value.owner === owner ? value.error : "";

  useEffect(() => {
    if (!active || !workspaceId || !sessionId || !threadId) return;
    const controller = new AbortController();
    controllerRef.current = controller;
    pendingRef.current = false;
    void observeThreadExecution(apiPort, workspaceId, sessionId, threadId, {
      control: snapshot => {
        if (controller.signal.aborted || ownerRef.current !== owner) return;
        ++requestVersion.current;
        setValue(previous => ({ owner, snapshot, pending: previous.owner === owner && previous.pending, error: '' }));
      },
    }, controller.signal).catch(cause => {
      if (!controller.signal.aborted && ownerRef.current === owner)
        setValue({ owner, snapshot: null, pending: false, error: errorMessage(cause) });
    });
    return () => controller.abort();
  }, [active, apiPort, workspaceId, sessionId, threadId, owner]);

  const control = useCallback(async (action: ExecutionControlAction) => {
    requireWrite?.();
    const controller = controllerRef.current;
    if (!snapshot || !workspaceId || !activeRef.current || pendingRef.current || ownerRef.current !== owner || !controller || controller.signal.aborted) return;
    pendingRef.current = true;
    const version = ++requestVersion.current;
    setValue({ owner, snapshot, pending: true, error: "" });
    try {
      const next = await controlThreadExecution(apiPort, workspaceId, snapshot, action, controller.signal);
      if (ownerRef.current === owner && !controller.signal.aborted) setValue(previous => ({ owner, snapshot: requestVersion.current === version ? next : previous.snapshot, pending: false, error: "" }));
    } catch (cause) {
      let message = errorMessage(cause);
      if (ownerRef.current === owner) pendingRef.current = false;
      try { await refresh(); }
      catch (recoveryError) { message = t("composer.execution.recoveryFailed", message, errorMessage(recoveryError)); }
      if (ownerRef.current === owner && !controller.signal.aborted) {
        setValue(previous => ({ owner, snapshot: previous.owner === owner ? previous.snapshot : null, pending: false, error: message }));
      }
    } finally {
      if (ownerRef.current === owner) pendingRef.current = false;
    }
  }, [snapshot, workspaceId, owner, apiPort, refresh, requireWrite]);

  return { snapshot, pending, error, control, refresh };
}
