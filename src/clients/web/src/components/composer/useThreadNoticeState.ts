import { useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { HttpRequestError } from "../../api/http";
import { requestThreadNoticeState, watchThreadNotices, type ThreadNoticeOwner, type ThreadNoticeState } from "../../api/threadNotices";
import { errorMessage } from "../../utils/errorMessage";

export function useThreadNoticeState(owner: ThreadNoticeOwner | undefined, ids: readonly string[]) {
  const { port, workspaceKey, sessionId, threadId } = owner ?? {};
  const target = useMemo(() => port !== undefined && workspaceKey && sessionId && threadId
    ? { port, workspaceKey, sessionId, threadId } : undefined, [port, workspaceKey, sessionId, threadId]);
  const scopeKey = JSON.stringify([...new Set(ids)].sort());
  const scope = useMemo(() => ({ target, ids: JSON.parse(scopeKey) as string[] }), [target, scopeKey]);
  const [state, setState] = useState<{ scope: typeof scope; value: ThreadNoticeState }>();
  const [observationError, setObservationError] = useState<{ scope: typeof scope; message: string }>();
  const [retryCount, setRetryCount] = useState(0);
  const [mutation, setMutation] = useState<{
    target: ThreadNoticeOwner; pending: readonly string[]; committed: readonly string[]; error?: string;
  }>();
  const current = mutation?.target === target ? mutation : undefined;
  const activeScope = useRef(scope);
  activeScope.current = scope;

  useEffect(() => {
    if (!scope.target || !scope.ids.length) return;
    const controller = new AbortController();
    const fail = (error: unknown) => {
      if (controller.signal.aborted || activeScope.current !== scope) return;
      setState(previous => previous?.scope === scope ? undefined : previous);
      setObservationError({ scope, message: errorMessage(error) });
    };
    void watchThreadNotices(scope.target, scope.ids, controller.signal, value => {
      if (controller.signal.aborted || activeScope.current !== scope) return;
      setState(previous => previous?.scope === scope && previous.value.revision > value.revision ? previous : { scope, value });
      setObservationError(undefined);
      setMutation(previous => previous && previous.target === scope.target ? {
        ...previous,
        pending: previous.pending.filter(id => !value.acknowledged_ids.includes(id)),
        committed: previous.committed.filter(id => !value.acknowledged_ids.includes(id)),
      } : previous);
    }, fail).catch(fail);
    return () => controller.abort();
  }, [scope, retryCount]);

  const settle = async (requested: readonly string[], write: boolean) => {
    if (!target || !requested.length) return;
    const finish = (confirmed: readonly string[], failure?: string) => {
      if (activeScope.current.target !== target) return;
      setMutation(previous => previous?.target !== target ? previous : {
        ...previous, pending: previous.pending.filter(id => !requested.includes(id)),
        committed: [...new Set([...previous.committed, ...confirmed])].filter(id => activeScope.current.ids.includes(id)),
        error: failure,
      });
    };
    try {
      const result = await requestThreadNoticeState(target, requested, write);
      finish(result.acknowledged_ids, result.acknowledged_ids.length === requested.length ? undefined : t("thread.status.noticeNotConfirmed"));
    } catch (error) {
      if (activeScope.current.target !== target) return;
      if (write && !(error instanceof HttpRequestError && error.status >= 400 && error.status < 500)) {
        await settle(requested, false);
      } else if (write) {
        finish([], errorMessage(error));
      } else {
        setMutation(previous => previous?.target === target ? { ...previous, error: errorMessage(error) } : previous);
      }
    }
  };

  const ready = state?.scope === scope && observationError?.scope !== scope;
  const acknowledged = new Set(ready ? state.value.acknowledged_ids : []);
  for (const id of current?.committed ?? []) acknowledged.add(id);
  for (const id of current?.pending ?? []) acknowledged.add(id);
  return {
    ready,
    acknowledged,
    error: current?.error ?? (observationError?.scope === scope ? observationError.message : undefined),
    dismiss(requested: readonly string[]) {
      if (!target || !ready || current?.pending.length || !requested.length) return;
      setMutation({ target, pending: requested, committed: current?.committed ?? [] });
      void settle(requested, true);
    },
    retry() {
      if (current?.pending.length) void settle(current.pending, false);
      else {
        setMutation(previous => previous?.target === target ? undefined : previous);
        setRetryCount(value => value + 1);
      }
    },
  };
}
