import { useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { HttpRequestError, isDefinitiveHttpRejection } from "../../api/http";
import {
  acknowledgeThreadNotices, readThreadNoticeState, watchThreadNoticeState,
  type ThreadNoticeOwner, type ThreadNoticeState,
} from "../../api/threadNotices";
import { errorMessage } from "../../utils/errorMessage";

interface Acknowledgement {
  target: ThreadNoticeOwner;
  attempt: symbol;
  pending: readonly string[];
  committed: readonly string[];
  error?: string;
}

export function useThreadNoticeState(owner: ThreadNoticeOwner | undefined, ids: readonly string[], observing: boolean) {
  const { port, workspaceKey, sessionId, threadId } = owner ?? {};
  const target = useMemo(() => port !== undefined && workspaceKey && sessionId && threadId
    ? { port, workspaceKey, sessionId, threadId } : undefined, [port, workspaceKey, sessionId, threadId]);
  const scopeKey = JSON.stringify([...new Set(ids)].sort());
  const scope = useMemo(() => ({ target, ids: JSON.parse(scopeKey) as string[] }), [target, scopeKey]);
  const [state, setState] = useState<{ scope: typeof scope; value: ThreadNoticeState }>();
  type Observation = { scope: typeof scope; controller: AbortController };
  const watching = useRef<{ established?: Observation; preparing?: Observation }>({});
  const latest = useRef(state);
  const [observationError, setObservationError] = useState<{ scope: typeof scope; message: string }>();
  const [retryCount, setRetryCount] = useState(0);
  const [mutation, setMutation] = useState<Acknowledgement>();
  const current = mutation?.target === target ? mutation : undefined;
  const active = useRef({ scope, observing });
  active.current = { scope, observing };

  useEffect(() => () => {
    watching.current.established?.controller.abort();
    watching.current.preparing?.controller.abort();
    watching.current = {};
    latest.current = undefined;
  }, [target, observing]);

  useEffect(() => {
    const previous = watching.current;
    previous.preparing?.controller.abort();
    delete previous.preparing;
    const established = previous.established;
    if (established && (!observing || !established.scope.ids.some(id => scope.ids.includes(id)))) {
      established.controller.abort();
      delete previous.established;
      latest.current = undefined;
      setState(undefined);
    }
    if (!observing || !scope.target || !scope.ids.length) {
      setState(undefined);
      return;
    }
    const controller = new AbortController();
    const observation = { scope, controller };
    previous.preparing = observation;
    const fail = (error: unknown) => {
      if (controller.signal.aborted) return;
      const accessDenied = error instanceof HttpRequestError && (error.status === 401 || error.status === 403);
      if (previous.established === observation || accessDenied) {
        latest.current = undefined;
        setState(undefined);
      }
      if (accessDenied) {
        previous.established?.controller.abort();
        previous.preparing?.controller.abort();
        watching.current = {};
      }
      if (accessDenied || active.current.scope === scope) {
        setObservationError({ scope: active.current.scope, message: errorMessage(error) });
      }
    };
    void watchThreadNoticeState(scope.target, scope.ids, controller.signal, value => {
      if (controller.signal.aborted) return;
      if (previous.preparing === observation) {
        if (active.current.scope !== scope) return;
        previous.established?.controller.abort();
        previous.established = observation;
        delete previous.preparing;
      }
      if (previous.established !== observation) return;
      const prior = latest.current;
      if (prior?.scope === scope && prior.value.revision > value.revision) return;
      // 确认只增加。交接的新基线可能先于旧订阅刚收到的确认快照读取。
      const covered = new Set(value.covered_ids);
      const acknowledged = new Set(value.acknowledged_ids);
      for (const id of prior?.value.acknowledged_ids ?? []) {
        if (covered.has(id)) acknowledged.add(id);
      }
      latest.current = { scope, value: { ...value, acknowledged_ids: [...acknowledged] } };
      setState(latest.current);
      if (active.current.scope === scope) setObservationError(undefined);
      setMutation(previous => {
        if (previous?.target !== scope.target || !previous) return previous;
        const pending = previous.pending.filter(id => !acknowledged.has(id));
        return {
          ...previous,
          pending,
          committed: previous.committed.filter(id => !acknowledged.has(id)),
          error: previous.pending.length && !pending.length ? undefined : previous.error,
        };
      });
    }, fail).catch(fail);
  }, [scope, retryCount, observing]);

  async function settle(attempt: Acknowledgement, canWrite: () => boolean, write: boolean) {
    const requested = attempt.pending;
    const update = (confirmed: readonly string[], rejected: readonly string[], message?: string) => {
      setMutation(previous => {
        if (previous?.attempt !== attempt.attempt) return previous;
        const pending = previous.pending.filter(id => !confirmed.includes(id) && !rejected.includes(id));
        const activeIds = active.current.scope.target === attempt.target ? active.current.scope.ids : [];
        const committed = [...new Set([...previous.committed, ...confirmed])].filter(id => activeIds.includes(id));
        const error = (pending.length || rejected.some(id => previous.pending.includes(id))) ? message : undefined;
        return { ...previous, pending, committed, error };
      });
    };
    const accept = (result: ThreadNoticeState, written: boolean) => {
      const observation = latest.current;
      const observedIds = observation?.scope.target === attempt.target ? observation.value.acknowledged_ids : [];
      const confirmed = requested.filter(id => result.acknowledged_ids.includes(id) || observedIds.includes(id));
      // 快照的版本会因其他提醒推进，覆盖只证明当前确认事实，不能撤销原写入的拒绝。
      const rejected = written ? result.rejected_ids.filter(id => !confirmed.includes(id)) : [];
      update(confirmed, rejected, rejected.length ? t("thread.status.noticeNotConfirmed") : t("thread.status.noticeUncertain"));
      return requested.every(id => confirmed.includes(id) || rejected.includes(id));
    };
    if (write) {
      if (!canWrite()) {
        update([], requested, t("thread.status.noticeNotSent"));
        return;
      }
      try {
        if (accept(await acknowledgeThreadNotices(attempt.target, requested), true)) return;
      } catch (error) {
        if (isDefinitiveHttpRejection(error)) {
          update([], requested, errorMessage(error));
          return;
        }
      }
    }
    if (active.current.observing && active.current.scope.target === attempt.target) {
      try {
        accept(await readThreadNoticeState(attempt.target, requested), false);
        return;
      } catch (error) {
        // 读取被拒绝只说明这次无法对账。原写入仍可能已经提交。
        update([], [], `${t("thread.status.noticeUncertain")} ${errorMessage(error)}`);
        return;
      }
    }
    update([], [], t("thread.status.noticeUncertain"));
  }

  const observed = observing && state?.scope.target === target ? state?.value : undefined;
  const ready = new Set(observed?.covered_ids);
  const acknowledged = new Set(observed?.acknowledged_ids);
  for (const id of current?.committed ?? []) acknowledged.add(id);
  for (const id of current?.pending ?? []) acknowledged.add(id);
  return {
    ready,
    acknowledged,
    error: observing ? current?.error ?? (observationError?.scope === scope ? observationError.message : undefined) : undefined,
    async dismiss(requested: readonly string[], canWrite: () => boolean) {
      if (!target || current?.pending.length || !requested.length || requested.some(id => !ready.has(id))) return;
      const attempt = { target, pending: requested, committed: current?.committed ?? [], attempt: Symbol() };
      setMutation(attempt);
      await settle(attempt, canWrite, true);
    },
    retry(canWrite: () => boolean) {
      if (current?.pending.length) {
        const attempt = { ...current, attempt: Symbol(), error: undefined };
        setMutation(attempt);
        void settle(attempt, canWrite, canWrite());
      } else {
        setMutation(previous => previous && previous.target === target ? { ...previous, error: undefined } : previous);
        setRetryCount(value => value + 1);
      }
    },
  };
}
