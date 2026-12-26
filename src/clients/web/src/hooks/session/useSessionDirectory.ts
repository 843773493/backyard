import { useCallback, useSyncExternalStore } from "react";
import { HttpRequestError, onGatewayTokenInvalidated } from "../../api/http";
import { onConnectionInvalidated } from "../../api/gateway/connectionDirectory";
import { observeSessionControl, type DirectoryChange } from "../../api/session/sessions";
import { sharedObservation } from "../../api/stream/sharedObservation";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import { errorMessage } from "../../utils/errorMessage";
import { t } from "../../../../shared/core/i18n/index.js";

export type SessionSource = { port: number; workspaceId: string; sessionId: string };
export interface SessionDirectorySnapshot<T> {
  data: T | undefined;
  error: string | null;
  loading: boolean;
  refresh(): void;
}

type Version = { generation: string; revision: number };
type Topic = "child_threads" | "teams";
type Read<T> = (previous: T | undefined, ids: readonly string[] | null, signal: AbortSignal, position: Version,
  preview: (firstPage: T) => void) => Promise<T>;
type Listener = (event: DirectoryChange | undefined) => void;
const observe = sharedObservation<Listener, { head?: DirectoryChange }>(() => ({}), ({ head }, listener) => {
  if (head) listener({ ...head, previous_revision: null, resource_ids: null });
});

type Entry<T> = {
  owner: string;
  listeners: Set<() => void>;
  snapshot: SessionDirectorySnapshot<T>;
  rows: number;
  start(): void;
  stop(): void;
  revoke(message: string): void;
  dispose(): void;
};

const entries = new Map<string, Entry<Version>>();
const idle = new Map<string, Entry<Version>>();
const empty = { data: undefined, error: null, loading: true, refresh() {} };

function directoryOwner({ port, workspaceId, sessionId }: SessionSource) {
  return JSON.stringify([port, workspaceId, sessionId]);
}

export function revokeSessionDirectories(source: SessionSource, message: string) {
  const owner = directoryOwner(source);
  for (const entry of entries.values()) if (entry.owner === owner) entry.revoke(message);
}

function remove(key: string) {
  entries.get(key)?.dispose();
  entries.delete(key);
  idle.delete(key);
}

function retain(key: string, entry: Entry<Version>) {
  entry.stop();
  if (!entry.snapshot.data || entry.rows > 2048) return remove(key);
  idle.set(key, entry);
  let rows = 0;
  for (const value of idle.values()) rows += value.rows;
  for (const [oldest, value] of idle) {
    if (idle.size <= 32 && rows <= 2048) break;
    rows -= value.rows;
    remove(oldest);
  }
}

function directory<T extends Version>(key: string, owner: string, { port, workspaceId, sessionId }: SessionSource,
  topic: Topic, report: boolean, read: Read<T>, count: (data: T) => number): Entry<T> {
  let controller: AbortController | undefined;
  let base: T | undefined;
  let refresh: () => void;
  let releaseRoute: (() => void) | undefined;
  let releaseToken: (() => void) | undefined;
  const publish = (data: T | undefined, loading: boolean, error: string | null = null) => {
    entry.snapshot = { data, loading, error, refresh: () => refresh() };
    for (const notify of [...entry.listeners]) notify();
  };
  const entry: Entry<T> = {
    owner, snapshot: empty, listeners: new Set(), rows: 0,
    stop() {
      refresh = entry.start;
      controller?.abort();
      controller = undefined;
      if (entry.snapshot.data) publish(base, true);
    },
    dispose() { entry.stop(); releaseRoute?.(); releaseToken?.(); },
    revoke(message) {
      if (!entry.listeners.size) return remove(key);
      controller?.abort();
      releaseRoute?.(); releaseToken?.();
      releaseRoute = releaseToken = undefined;
      refresh = entry.start;
      base = undefined;
      publish(undefined, false, message);
    },
    start() {
      if (!entry.listeners.size || controller && !controller.signal.aborted) return;
      const local = controller = new AbortController();
      const { signal } = local;
      if (!releaseRoute) {
        const revoke = () => entry.revoke(t("gateway.connections.accessChanged"));
        releaseToken = onGatewayTokenInvalidated(port, reason => { if (reason === "invalidated") revoke(); });
        releaseRoute = onConnectionInvalidated(port, workspaceRequestTargetFromKey(workspaceId), revoke);
        if (signal.aborted) { releaseRoute = undefined; return; }
      }
      let reading = false;
      let head: DirectoryChange | undefined;
      let pending: Set<string> | null | undefined;
      const fail = (error: unknown) => {
        if (signal.aborted) return;
        const message = errorMessage(error);
        if (error instanceof HttpRequestError) {
          if (error.status === 401 || error.status === 403 || error.status === 410 ||
            (error.status === 404 && topic === "child_threads" && !report)) {
            revokeSessionDirectories({ port, workspaceId, sessionId }, message);
            return;
          }
          if (error.status === 404 || topic === "teams") base = undefined;
        }
        if (base) entry.rows = count(base);
        publish(base, false, message);
      };
      // 只有连续通知才能推进局部读取的水位。HTTP 响应可能已看到尚未送达的其它行提交。
      const drain = async () => {
        if (reading || signal.aborted || !head) return;
        reading = true;
        publish(entry.snapshot.data, true);
        try {
          while (pending !== undefined && head) {
            const ids = pending;
            const target: DirectoryChange = head;
            pending = undefined;
            // 首次打开可提前操作第一页，只有完整结果才能用于补读、同版跳过与闲置保留。
            const next = await read(base, ids ? [...ids] : null, signal, target, page => {
              if (!signal.aborted && !entry.snapshot.data && head?.generation === page.generation
                  && page.revision >= target.revision) publish(page, true);
            });
            if (signal.aborted) return;
            if (!head || target.generation !== head.generation) continue;
            if (next !== base && (next.generation !== target.generation || next.revision < target.revision)) {
              throw new Error("目录读取与订阅代次或版本不一致");
            }
            base = ids ? { ...next, revision: target.revision } : next;
            if (base.revision >= head.revision) pending = undefined;
          }
          if (head && base) {
            entry.rows = count(base);
            publish(base, false);
          }
        } catch (error) {
          pending = null;
          fail(error);
        } finally { reading = false; }
      };
      refresh = () => { pending = null; void drain(); };
      const changed: Listener = event => {
        if (signal.aborted) return;
        if (!event) {
          head = undefined;
          publish(entry.snapshot.data, true);
          return;
        }
        const previous = head ?? base;
        if (head?.generation === event.generation && head.revision >= event.revision) return;
        head = event;
        if (base?.generation === event.generation && base.revision >= event.revision && !reading && pending === undefined) {
          publish(base, false);
          return;
        }
        if (!previous || previous.generation !== event.generation || previous.revision !== event.previous_revision
            || !event.resource_ids || topic === "teams") pending = null;
        else if (pending !== null) {
          pending ??= new Set();
          for (const id of event.resource_ids) pending.add(id);
          if (pending.size > 128) pending = null;
        }
        void drain();
      };
      publish(base, true);
      void observe(JSON.stringify([owner, topic]), changed, signal, (sharedSignal, state, notify) =>
        observeSessionControl(port, workspaceId, sessionId, sharedSignal, event => {
          state.head = event;
          notify(listener => listener(event));
        }, topic, () => {
          state.head = undefined;
          notify(listener => listener(undefined));
        })).catch(error => {
          if (signal.aborted) return;
          refresh = entry.start;
          fail(error);
          local.abort();
        });
    },
  };
  return entry;
}

export function useSessionDirectory<T extends Version>(
  source: SessionSource, enabled: boolean, topic: Topic, scope: string | string[] | boolean | undefined,
  read: Read<T>, count: (data: T) => number,
): SessionDirectorySnapshot<T> {
  const owner = directoryOwner(source);
  const key = JSON.stringify([owner, topic, scope]);
  const subscribe = useCallback((notify: () => void) => {
    if (!enabled) return () => {};
    const entry = entries.get(key) ?? directory(key, owner, source, topic, typeof scope === "string", read, count);
    entries.set(key, entry);
    idle.delete(key);
    entry.listeners.add(notify);
    if (entry.listeners.size === 1) entry.start();
    return () => {
      entry.listeners.delete(notify);
      if (!entry.listeners.size) retain(key, entry);
    };
  }, [key, enabled]);
  const snapshot = () => (enabled && entries.get(key)?.snapshot || empty) as SessionDirectorySnapshot<T>;
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}
