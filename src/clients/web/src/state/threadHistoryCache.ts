import { browserViewKey, readBrowserView, updateBrowserViewCache } from "./browserViewStore";
import type { SessionTurnTimeline } from "./session/turnTimeline";
import { releaseProcessBodies, type ProcessEviction, type ProcessPart, type ProcessUsage } from "./session/turnBodyRetention";

export interface ThreadHistoryOwner {
  gatewayId: string;
  workspaceId: string;
  sessionId: string;
  threadId: string;
}

// 旧镜像保存过按首轮推断的标记位置，不能在校准期间继续展示为已封存的因果顺序。
const HISTORY_SNAPSHOT_VERSION = 5;
interface HistorySnapshot {
  version: typeof HISTORY_SNAPSHOT_VERSION;
  owner: ThreadHistoryOwner;
  timeline: SessionTurnTimeline;
  savedAt: number;
  bytes: number;
}
interface CacheWriteFailure { error: unknown }
const MAX_ENTRIES = 64;
const MAX_BYTES = 16 * 1024 * 1024;
export const TRANSCRIPT_COLLAPSE_GRACE_MS = 60_000;
const PROCESS_ITEM_LIMIT = 400;
const PROCESS_BYTE_LIMIT = 8 * 1024 * 1024;
const EXPIRED_PROCESS_LIMIT = 512;

type ExpireProcesses = (keys: ReadonlySet<string>, items?: ProcessEviction) => void;
type ReadingItems = () => ReadonlySet<string>;
type ProcessReaders = {
  views: Map<ExpireProcesses, ProcessUsage>;
  open: Map<string, Set<ReadingItems>>;
  deadlines: Map<string, number>;
  expired: Set<string>;
  overBudget: boolean;
  timer?: ReturnType<typeof setTimeout>;
};

function snapshotKey(owner: ThreadHistoryOwner): string {
  return browserViewKey(owner.gatewayId, "thread-history", owner.workspaceId, owner.sessionId, owner.threadId);
}
function indexKey(owner: ThreadHistoryOwner): string {
  return browserViewKey(owner.gatewayId, "thread-history-v1");
}
function isOlder(left: SessionTurnTimeline, right: SessionTurnTimeline): boolean {
  if (left.projectionEpoch !== right.projectionEpoch) return (left.projectionEpoch ?? -1) < (right.projectionEpoch ?? -1);
  return (left.historyViewRevision ?? -1) < (right.historyViewRevision ?? -1);
}

/** 与 EditorPane 生命周期分离的历史镜像；正文只保存服务端已经物化的窗口。 */
export class ThreadHistoryCache {
  private readonly memory = new Map<string, HistorySnapshot>();
  private readonly reads = new Map<string, { result: Promise<HistorySnapshot | undefined>; invalidated: boolean }>();
  private readonly pending = new Map<string, { snapshot: HistorySnapshot; timer: ReturnType<typeof setTimeout>; onError: (error: unknown) => void }>();
  private readonly writes = new Set<Promise<CacheWriteFailure | undefined>>();
  private readonly processes = new Map<string, ProcessReaders>();

  /** 同一传输范围内，各可见视图共同持有过程的宽限时钟。 */
  observeProcesses(scope: string, expire: ExpireProcesses): () => void {
    const readers = this.processReaders(scope);
    readers.views.set(expire, new Map());
    return () => {
      readers.views.delete(expire);
      if (readers.views.size) return;
      clearTimeout(readers.timer);
      this.processes.delete(scope);
    };
  }

  watchProcess(scope: string, key: string, open: boolean, reading: ReadingItems = () => new Set()): () => void {
    const readers = this.processReaders(scope);
    if (!open) {
      this.scheduleProcessExpiry(scope, readers, key);
      return () => {};
    }
    const holders = readers.open.get(key) ?? new Set();
    holders.add(reading);
    readers.open.set(key, holders);
    readers.expired.delete(key);
    if (readers.deadlines.delete(key)) this.scheduleProcessExpiry(scope, readers);
    return () => {
      holders.delete(reading);
      if (holders.size) return;
      readers.open.delete(key);
      this.scheduleProcessExpiry(scope, readers, key);
    };
  }

  measureProcesses(scope: string, view: ExpireProcesses, usage: ProcessUsage): void {
    const readers = this.processes.get(scope);
    if (!readers?.views.has(view)) return;
    readers.views.set(view, usage);
    // 仍不可补读的正文可能在宽限到期后才进入历史；仅回收本次确已交接的范围。
    const late = new Set([...usage.keys()].filter(key => readers.expired.has(key)));
    if (late.size) view(late);
    this.enforceProcessBudget(scope, readers);
  }

  readingChanged(scope: string): void {
    const readers = this.processes.get(scope);
    if (readers?.overBudget) this.enforceProcessBudget(scope, readers);
  }

  private enforceProcessBudget(scope: string, readers: ProcessReaders): void {
    const retained = new Map<string, Map<string, ProcessPart>>();
    for (const projection of readers.views.values()) {
      for (const [key, parts] of projection) {
        if (readers.expired.has(key)) continue;
        let process = retained.get(key);
        if (!process) retained.set(key, process = new Map());
        for (const [id, part] of parts) {
          const identity = JSON.stringify([part.item, id]);
          if ((process.get(identity)?.bytes ?? -1) < part.bytes) process.set(identity, part);
        }
      }
    }
    const items = new Map<string, number>();
    let bytes = 0;
    for (const process of retained.values()) for (const part of process.values()) {
      items.set(part.item, (items.get(part.item) ?? 0) + 1);
      bytes += part.bytes;
    }
    const overBudget = () => items.size > PROCESS_ITEM_LIMIT || bytes > PROCESS_BYTE_LIMIT;
    const expired = new Set<string>();
    const remove = (item: string, size: number) => {
      const refs = items.get(item)!;
      if (refs > 1) items.set(item, refs - 1);
      else items.delete(item);
      bytes -= size;
    };
    for (const [key, process] of retained) {
      if (!overBudget()) break;
      if (key === "fixed" || readers.open.has(key)) continue;
      for (const { item, bytes: size } of process.values()) remove(item, size);
      expired.add(key);
      this.markExpired(readers, key);
      readers.deadlines.delete(key);
    }
    const eviction = new Map<string, Set<string>>();
    if (overBudget()) {
      const candidates = [...retained].flatMap(([key, process]) => {
        if (key === "fixed" || expired.has(key)) return [];
        const protectedIds = new Set([...readers.open.get(key) ?? []].flatMap(reading => [...reading()]));
        const parts = [...process.values()];
        const ordinals = parts.flatMap(part => part.itemId && protectedIds.has(part.itemId) && part.ordinal != null ? [part.ordinal] : []);
        const tail = Math.max(0, ...parts.map(part => part.ordinal ?? 0));
        return parts.flatMap(part => {
          if (!part.itemId || protectedIds.has(part.itemId)) return [];
          const ordinal = part.ordinal ?? 0;
          const distance = ordinals.length ? Math.min(...ordinals.map(point => Math.abs(point - ordinal))) : tail - ordinal;
          return [{ key, part, distance }];
        });
      }).sort((left, right) => right.distance - left.distance || right.part.bytes - left.part.bytes);
      for (const { key, part } of candidates) {
        if (!overBudget()) break;
        let selected = eviction.get(key);
        if (!selected) eviction.set(key, selected = new Set());
        selected.add(part.item);
        remove(part.item, part.bytes);
      }
    }
    if (expired.size) this.scheduleProcessExpiry(scope, readers);
    readers.overBudget = overBudget();
    if (expired.size || eviction.size) for (const expire of readers.views.keys()) expire(expired, eviction);
  }

  private processReaders(scope: string): ProcessReaders {
    let readers = this.processes.get(scope);
    if (!readers) {
      readers = { views: new Map(), open: new Map(), deadlines: new Map(), expired: new Set(), overBudget: false };
      this.processes.set(scope, readers);
    }
    return readers;
  }

  private markExpired(readers: ProcessReaders, key: string): void {
    readers.expired.add(key);
    if (readers.expired.size > EXPIRED_PROCESS_LIMIT) readers.expired.delete(readers.expired.values().next().value!);
  }

  private scheduleProcessExpiry(scope: string, readers: ProcessReaders, key?: string): void {
    if (this.processes.get(scope) !== readers) return;
    if (key && !readers.open.has(key) && !readers.deadlines.has(key) && !readers.expired.has(key)) {
      readers.deadlines.set(key, performance.now() + TRANSCRIPT_COLLAPSE_GRACE_MS);
    }
    clearTimeout(readers.timer);
    if (!readers.deadlines.size) return;
    const deadline = Math.min(...readers.deadlines.values());
    readers.timer = setTimeout(() => {
      const expired = new Set<string>();
      const now = performance.now();
      for (const [id, time] of readers.deadlines) {
        if (time > now) continue;
        readers.deadlines.delete(id);
        this.markExpired(readers, id);
        expired.add(id);
      }
      if (expired.size) for (const view of readers.views.keys()) view(expired);
      this.scheduleProcessExpiry(scope, readers);
    }, Math.max(0, deadline - performance.now()));
  }

  /** 只读原有界索引和当前内存元数据，不为查看用量加载历史正文。 */
  async inspect(owner: ThreadHistoryOwner) {
    const key = snapshotKey(owner);
    const index = await readBrowserView<Record<string, { bytes: number; savedAt: number }>>(indexKey(owner));
    const memory = this.memory.get(key);
    return {
      persisted: index?.[key] ?? null,
      memory: memory ? { bytes: memory.bytes, savedAt: memory.savedAt } : null,
      pending: this.pending.has(key),
      maximumEntries: MAX_ENTRIES,
      maximumBytes: MAX_BYTES,
    };
  }

  async read(owner: ThreadHistoryOwner, scopeKey: string): Promise<SessionTurnTimeline | null> {
    const key = snapshotKey(owner);
    let cached = this.memory.get(key);
    const source = cached ? "memory" : "indexeddb";
    if (!cached) {
      let reading = this.reads.get(key);
      if (!reading) {
        reading = { result: readBrowserView<HistorySnapshot>(key), invalidated: false };
        this.reads.set(key, reading);
      }
      try {
        cached = await reading.result;
        if (reading.invalidated) return null;
      } finally {
        if (this.reads.get(key) === reading) this.reads.delete(key);
      }
    }
    // 读取数据库期间可能已有更晚的后端快照到达，不能用迟到读取覆盖它。
    const snapshot = this.memory.get(key) ?? cached;
    if (!snapshot) {
      console.debug("会话历史展示缓存未命中", { owner, source });
      return null;
    }
    if (snapshot.version !== HISTORY_SNAPSHOT_VERSION) {
      // 镜像可由 canonical history 重建；只失效此条，草稿及其它恢复记录不参与淘汰。
      await this.remove(owner);
      console.warn("会话历史展示缓存格式已失效，将重新同步", { owner, version: snapshot.version });
      return null;
    }
    if (snapshotKey(snapshot.owner) !== key || snapshot.timeline.threadId !== owner.threadId) {
      throw new Error("浏览器历史缓存版本或 Thread 归属不一致");
    }
    this.rememberSnapshot(key, snapshot);
    console.debug("会话历史展示缓存命中，等待权威同步", { owner, source, savedAt: snapshot.savedAt,
      bytes: snapshot.bytes, projectionEpoch: snapshot.timeline.projectionEpoch, historyViewRevision: snapshot.timeline.historyViewRevision });
    return this.asPersistedTimeline(snapshot, scopeKey);
  }

  /** 同一页面内返回已加载的窗口，仍由后端校准它的版本。 */
  readLoadedWindow(owner: ThreadHistoryOwner, scopeKey: string): SessionTurnTimeline | undefined {
    const key = snapshotKey(owner);
    const snapshot = this.memory.get(key);
    if (snapshot?.timeline.phase !== "ready") return undefined;
    return { ...snapshot.timeline, scopeKey };
  }

  remember(owner: ThreadHistoryOwner, timeline: SessionTurnTimeline, onError: (error: unknown) => void): void {
    if (timeline.phase !== "ready" || timeline.projectionState !== "ready" || timeline.restoredFromCache || timeline.error || timeline.loadingBefore || timeline.loadingAfter) return;
    if (timeline.threadId !== owner.threadId) throw new Error("保存历史缓存时 Thread 归属不一致");
    // 阅读正文由可见视图保留，IndexedDB 镜像只缓存输入、最终回复和定位范围。
    timeline = releaseProcessBodies(timeline);
    const key = snapshotKey(owner);
    const previous = this.memory.get(key);
    if (previous && isOlder(timeline, previous.timeline)) return;
    if (previous?.timeline.phase === "ready" && previous.timeline.turnsById === timeline.turnsById
      && previous.timeline.internalExecutions === timeline.internalExecutions
      && previous.timeline.beforeCursor === timeline.beforeCursor && previous.timeline.afterCursor === timeline.afterCursor
      && previous.timeline.historyViewRevision === timeline.historyViewRevision && previous.timeline.projectionEpoch === timeline.projectionEpoch
      && previous.timeline.eventCursor === timeline.eventCursor) return;
    const snapshot: HistorySnapshot = { version: HISTORY_SNAPSHOT_VERSION, owner, savedAt: Date.now(), bytes: 0,
      timeline: { ...timeline, generation: 0,
        bodyWindowTurnIds: undefined,
        activeJobs: [], loadingDetailIds: [] } };
    snapshot.bytes = new TextEncoder().encode(JSON.stringify(snapshot)).byteLength;
    this.rememberSnapshot(key, snapshot);
    const pending = this.pending.get(key);
    if (pending) clearTimeout(pending.timer);
    this.pending.set(key, { snapshot, onError, timer: setTimeout(() => { void this.flush(owner); }, 500) });
  }

  /** Tab 释放及 pagehide 时提交；不依赖卸载时仍能发起网络请求。 */
  async flush(owner: ThreadHistoryOwner): Promise<void> {
    // 普通页面生命周期由 onError 展示失败；原生退出通过 flushAll 等待并阻止错误退出。
    await this.writePending(snapshotKey(owner));
  }

  async flushAll(): Promise<void> {
    while (this.pending.size || this.writes.size) {
      const writes = [...this.pending.keys()].map(key => this.writePending(key));
      const results = await Promise.allSettled([...writes, ...this.writes]);
      const errors = results.flatMap(result => result.status === 'rejected' ? [result.reason] : result.value ? [result.value.error] : []);
      if (errors.length) throw new AggregateError(errors, '会话历史缓存尚未保存，请重试关闭窗口');
    }
  }

  private writePending(key: string): Promise<CacheWriteFailure | undefined> {
    const pending = this.pending.get(key);
    if (!pending) return Promise.resolve(undefined);
    clearTimeout(pending.timer);
    this.pending.delete(key);
    let write!: Promise<CacheWriteFailure | undefined>;
    write = (async () => {
      try {
        await updateBrowserViewCache<HistorySnapshot>(key, indexKey(pending.snapshot.owner), previous => {
          if (previous && (isOlder(pending.snapshot.timeline, previous.timeline)
            || (!isOlder(previous.timeline, pending.snapshot.timeline) && previous.savedAt > pending.snapshot.savedAt))) return previous;
          return { ...pending.snapshot, timeline: this.asPersistedTimeline(pending.snapshot, pending.snapshot.timeline.scopeKey) };
        }, { entries: MAX_ENTRIES, bytes: MAX_BYTES });
      } catch (error) {
        // 保留失败快照，允许用户在原生窗口中重试关闭，而不是把失败伪装成已持久化。
        if (this.memory.get(key) === pending.snapshot && !this.pending.has(key)) this.pending.set(key, pending);
        console.error("保存会话历史缓存失败", pending.snapshot.owner, error);
        pending.onError(error);
        return { error };
      } finally {
        this.writes.delete(write);
      }
    })();
    this.writes.add(write);
    return write;
  }

  private asPersistedTimeline(snapshot: HistorySnapshot, scopeKey: string): SessionTurnTimeline {
    return { ...snapshot.timeline, scopeKey, phase: "bootstrapping", restoredFromCache: true, eventCursor: null };
  }

  async remove(owner: ThreadHistoryOwner): Promise<void> {
    const key = snapshotKey(owner);
    // 撤销本次清除之前的读取；迟到完成不能复活旧镜像或进入新调用方的 scope。
    const reading = this.reads.get(key);
    if (reading) { reading.invalidated = true; this.reads.delete(key); }
    const pending = this.pending.get(key);
    if (pending) clearTimeout(pending.timer);
    this.pending.delete(key);
    this.memory.delete(key);
    await updateBrowserViewCache<HistorySnapshot>(key, indexKey(owner), () => undefined, { entries: MAX_ENTRIES, bytes: MAX_BYTES });
    console.debug("已清除会话历史展示缓存", { owner });
  }

  private rememberSnapshot(key: string, snapshot: HistorySnapshot): void {
    this.memory.delete(key);
    this.memory.set(key, snapshot);
    let bytes = [...this.memory.values()].reduce((sum, entry) => sum + entry.bytes, 0);
    for (const [entryKey, entry] of this.memory) {
      if (this.memory.size <= MAX_ENTRIES && bytes <= MAX_BYTES) break;
      this.memory.delete(entryKey);
      bytes -= entry.bytes;
    }
  }
}

export const threadHistoryCache = new ThreadHistoryCache();
