import { onConnectionInvalidated, type ConnectionTarget } from "../gateway/connectionDirectory";
import { onGatewayTokenInvalidated } from "../http";

/** 原登记失效时所有关联读取一起终止，由所属视图展示一次访问状态。 */
export class ObservationInvalidatedError extends Error {
  constructor() { super("实时观察目标或授权已变化"); }
}

type Listener<T> = { value: T; finish(error?: unknown): void };
type Source<T, S> = { controller: AbortController; listeners: Set<Listener<T>>; state: S };

/** 仅共享同页逻辑观察。游标、回放内容和暂时断线的处理由各事件源决定。 */
export function sharedObservation<T, S>(initial: () => S, replay: (state: S, listener: T) => void) {
  const sources = new Map<string, Source<T, S>>();
  const observe = (key: string, listener: T, signal: AbortSignal,
    start: (signal: AbortSignal, state: S, notify: (deliver: (listener: T) => void) => void) => Promise<void>,
    scope?: { port: number; target: ConnectionTarget },
  ): Promise<void> => {
    if (signal.aborted) return Promise.resolve();
    const existing = sources.get(key);
    const source = existing ?? { controller: new AbortController(), listeners: new Set<Listener<T>>(), state: initial() };
    if (!existing) sources.set(key, source);
    const { controller, listeners, state } = source;
    const deliver = (entry: Listener<T>, callback: (value: T) => void) => {
      if (!listeners.has(entry)) return;
      try { callback(entry.value); } catch (error) { entry.finish(error); }
    };
    const notify = (callback: (value: T) => void) => {
      for (const entry of [...listeners]) deliver(entry, callback);
    };
    const done = new Promise<void>((resolve, reject) => {
      const abort = () => entry.finish();
      const entry: Listener<T> = { value: listener, finish(error) {
        if (!listeners.delete(entry)) return;
        signal.removeEventListener("abort", abort);
        if (!listeners.size && sources.get(key) === source) {
          sources.delete(key);
          controller.abort();
        }
        if (error === undefined) resolve(); else reject(error);
      } };
      listeners.add(entry);
      signal.addEventListener("abort", abort, { once: true });
      if (existing) deliver(entry, value => replay(state, value));
    });
    if (!existing) {
      const finish = (error?: unknown) => {
        if (sources.get(key) === source) sources.delete(key);
        for (const entry of listeners) entry.finish(error);
        controller.abort();
      };
      // 在撤权回调中同步摘除旧源，避免同一调用栈重新订阅时拿到旧快照。
      if (scope) {
        const revoke = () => finish(new ObservationInvalidatedError());
        const releaseRoute = onConnectionInvalidated(scope.port, scope.target, revoke, { read: true });
        if (controller.signal.aborted) return done;
        const releaseToken = onGatewayTokenInvalidated(scope.port, reason => { if (reason !== "refresh") revoke(); });
        controller.signal.addEventListener("abort", () => { releaseRoute(); releaseToken(); }, { once: true });
      }
      try { void start(controller.signal, state, notify).then(() => finish(), finish); }
      catch (error) { finish(error); }
    }
    return done;
  };
  // 写入回执可使领域基线失效，查询不创建观察或延长其寿命。
  return Object.assign(observe, { activeState: (key: string) => sources.get(key)?.state });
}
