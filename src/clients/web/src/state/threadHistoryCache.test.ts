import 'fake-indexeddb/auto';
import { describe, expect, spyOn, test } from 'bun:test';
import { ThreadHistoryCache, type ThreadHistoryOwner } from './threadHistoryCache';
import { browserViewKey, readBrowserView, updateBrowserView } from './browserViewStore';
import { applyTurnBootstrap, applyTurnHistoryPage, beginTurnBootstrap, createSessionTurnTimeline, upsertTurns } from './session/turnTimeline';
import { bootstrap, HISTORY_SOURCE_BINDING, SESSION_ID, THREAD_ID, WORKSPACE_ID, turnDetail } from '../hooks/sessionTurnHistory/testFixtures';

const owner = (gatewayId: string): ThreadHistoryOwner => ({ gatewayId, workspaceId: WORKSPACE_ID, sessionId: SESSION_ID, threadId: THREAD_ID });
const failure = (error: unknown) => { throw error; };
function history(scopeKey = 'scope-a') {
  return { ...upsertTurns(createSessionTurnTimeline(scopeKey), [turnDetail(1)]),
    threadId: THREAD_ID, phase: 'ready' as const, projectionEpoch: 1, historyViewRevision: 1,
    beforeCursor: 'real-before-cursor', hasBefore: true, eventCursor: 'old-live-cursor' };
}

describe('独立于 Tab 的会话历史镜像', () => {
  test('两个视图最后一次收起才开始宽限，到期后记住待交接过程', () => {
    const cache = new ThreadHistoryCache();
    const onExpiry = [[], []] as string[][];
    const expireViews = onExpiry.map(items => (keys: ReadonlySet<string>) => { items.push(...keys); });
    const releaseViews = expireViews.map(expire => cache.observeProcesses('route', expire));
    let now = 0;
    let scheduled: (() => void) | undefined;
    const time = spyOn(performance, 'now').mockImplementation(() => now);
    const timer = spyOn(globalThis, 'setTimeout').mockImplementation(((callback: () => void) => {
      scheduled = callback;
      return 1;
    }) as typeof setTimeout);
    try {
      const key = 'turn:1';
      const closeFirst = cache.watchProcess('route', key, true);
      const closeSecond = cache.watchProcess('route', key, true);
      closeFirst();
      expect(scheduled).toBeUndefined();
      now = 30_000;
      closeSecond();
      const reopen = cache.watchProcess('route', key, true);
      now = 90_000;
      scheduled?.();
      expect(onExpiry).toEqual([[], []]);
      reopen();
      now = 149_999;
      scheduled?.();
      expect(onExpiry).toEqual([[], []]);
      now = 150_000;
      scheduled?.();
      expect(onExpiry).toEqual([[key], [key]]);
      const lateBody = new Map([[key, new Map([['part', { item: 'canonical', bytes: 20 }]])]]);
      cache.measureProcesses('route', expireViews[0], lateBody);
      expect(onExpiry).toEqual([[key, key], [key]]);
      cache.watchProcess('route', key, true)();
      cache.measureProcesses('route', expireViews[0], lateBody);
      expect(onExpiry).toEqual([[key, key], [key]]);
    } finally {
      for (const release of releaseViews) release();
      timer.mockRestore();
      time.mockRestore();
    }
  });

  test('查看固定 Thread 的用量只读取原索引，不加载正文、不提交待写镜像', async () => {
    const target = owner('history-inspect'), other = { ...target, threadId: 'other-thread' };
    const cache = new ThreadHistoryCache();
    cache.remember(target, history(), failure);
    cache.remember(other, { ...history(), threadId: other.threadId }, failure);
    await cache.flush(other);
    const get = spyOn(IDBObjectStore.prototype, 'get');
    try {
      const pending = await cache.inspect(target);
      expect(pending.persisted).toBeNull();
      expect(pending.memory?.bytes).toBeGreaterThan(0);
      expect(pending.pending).toBe(true);
      expect(get.mock.calls.map(([key]) => key)).toEqual([browserViewKey(target.gatewayId, 'thread-history-v1')]);
      get.mockClear();
      await cache.flush(target);
      const saved = await new ThreadHistoryCache().inspect(target);
      expect(saved.persisted?.bytes).toBe(pending.memory?.bytes);
      expect(saved.memory).toBeNull();
      expect(saved.pending).toBe(false);
      await cache.remove(target);
      expect((await cache.inspect(target)).persisted).toBeNull();
      expect((await cache.inspect(other)).persisted?.bytes).toBeGreaterThan(0);
      expect(await cache.read(other, 'unchanged')).not.toBeNull();
    } finally { get.mockRestore(); }
  });

  test('分屏合并正文预算，先回收折叠过程，再淘汰离两个阅读位置最远的正文', () => {
    const cache = new ThreadHistoryCache();
    const evictFirst = (() => {}) as Parameters<typeof cache.observeProcesses>[1];
    const evictSecond = (keys: ReadonlySet<string>, items?: ReadonlyMap<string, ReadonlySet<string>>) => {
      expect([...keys]).toEqual(['turn:folded']);
      expect([...items?.get('turn:open') ?? []]).toEqual(['far']);
      evicted = true;
    };
    let evicted = false;
    const stopFirst = cache.observeProcesses('route', evictFirst);
    const stopSecond = cache.observeProcesses('route', evictSecond);
    const dismissFirst = cache.watchProcess('route', 'turn:open', true, () => new Set(['first']));
    const dismissSecond = cache.watchProcess('route', 'turn:open', true, () => new Set(['second']));
    const part = (item: string, ordinal: number, mib: number) => ({item, itemId: item, ordinal, bytes: mib * 1024 * 1024});
    try {
      cache.measureProcesses('route', evictFirst, new Map([['turn:open', new Map([
        ['first', part('first', 20, 3)], ['far', part('far', 0, 2)],
      ])], ['turn:folded', new Map([['folded', part('folded', 0, 1)]])]]));
      cache.measureProcesses('route', evictSecond, new Map([['turn:open', new Map([
        ['first', part('first', 20, 3)], ['second', part('second', 23, 3)], ['near', part('near', 22, 2)],
      ])]]));
      expect(evicted).toBe(true);
    } finally {
      dismissFirst(); dismissSecond(); stopFirst(); stopSecond();
    }
  });

  test('释放后可从数据库恢复正文、详情与真实分页窗口，但不能复活实时游标和活动 Job', async () => {
    const target = owner('history-reopen');
    const cache = new ThreadHistoryCache();
    cache.remember(target, history(), failure);
    const loaded = cache.readLoadedWindow(target, 'new-scope');
    expect(loaded?.turnsById.job_latest).toEqual(turnDetail(1));
    expect(loaded?.phase).toBe('ready');
    await cache.flush(target);
    const reloaded = new ThreadHistoryCache();
    const restored = await reloaded.read(target, 'reloaded-scope');
    expect(reloaded.readLoadedWindow(target, 'reloaded-scope')).toBeUndefined();
    expect(restored?.turnsById.job_latest).toEqual(turnDetail(1));
    expect(restored?.beforeCursor).toBe('real-before-cursor');
    expect(restored?.restoredFromCache).toBe(true);
    expect(restored?.phase).toBe('bootstrapping');
    expect(restored?.activeJobs).toEqual([]);
    expect(restored?.eventCursor).toBeNull();
    expect(restored?.loadingDetailIds).toEqual([]);
  });

  test('原生退出会同时提交多个待写快照并等待已经开始的事务', async () => {
    const cache = new ThreadHistoryCache();
    const first = owner('history-native-close-a'), second = owner('history-native-close-b');
    cache.remember(first, history(), failure);
    const started = cache.flush(first);
    cache.remember(second, history(), failure);
    await cache.flushAll();
    const restored = new ThreadHistoryCache();
    expect((await restored.read(first, 'fresh'))?.turnsById.job_latest).toEqual(turnDetail(1));
    expect((await restored.read(second, 'fresh'))?.turnsById.job_latest).toEqual(turnDetail(1));
    await started;
  });

  test('关闭提交失败会拒绝退出，并保留待写快照供重试', async () => {
    const cache = new ThreadHistoryCache(), target = owner('history-native-retry');
    const errors: unknown[] = [];
    cache.remember(target, history(), error => errors.push(error));
    const fault = spyOn(IDBDatabase.prototype, 'transaction').mockImplementationOnce(() => {
      throw new Error('测试磁盘写入失败');
    });
    try {
      await expect(cache.flushAll()).rejects.toThrow('会话历史缓存尚未保存');
      expect(errors).toHaveLength(1);
    } finally { fault.mockRestore(); }
    expect(await new ThreadHistoryCache().read(target, 'fresh')).toBeNull();
    await cache.flushAll();
    expect((await new ThreadHistoryCache().read(target, 'fresh'))?.turnsById.job_latest).toEqual(turnDetail(1));
  });

  test('不同 Gateway、工作区、Session 和 Thread 均不能读取彼此正文', async () => {
    const target = owner('history-isolation');
    const cache = new ThreadHistoryCache();
    cache.remember(target, history(), failure);
    await cache.flush(target);
    for (const other of [{ ...target, gatewayId: 'other' }, { ...target, workspaceId: '00000000-0000-4000-8000-000000000002' },
      { ...target, sessionId: 'other' }, { ...target, threadId: 'other' }]) {
      expect(await cache.read(other, 'same-scope')).toBeNull();
    }
  });

  test('跨实例的迟到低版本写入不能覆盖已经保存的较新历史', async () => {
    const target = owner('history-revision');
    const newer = new ThreadHistoryCache(), older = new ThreadHistoryCache();
    newer.remember(target, { ...history(), projectionEpoch: 2, historyViewRevision: 8 }, failure);
    older.remember(target, history(), failure);
    await newer.flush(target);
    await older.flush(target);
    const restored = await new ThreadHistoryCache().read(target, 'scope');
    expect(restored?.projectionEpoch).toBe(2);
    expect(restored?.historyViewRevision).toBe(8);
  });

  test('删除会话会清除内存、待提交写入和数据库镜像', async () => {
    const target = owner('history-delete');
    const cache = new ThreadHistoryCache();
    cache.remember(target, history(), failure);
    await cache.flush(target);
    cache.remember(target, { ...history(), historyViewRevision: 2 }, failure);
    await cache.remove(target);
    await cache.flush(target);
    expect(await cache.read(target, 'scope')).toBeNull();
    expect(await new ThreadHistoryCache().read(target, 'scope')).toBeNull();
  });

  test.each([2, 3])('旧镜像 v%s 只失效当前条目，保留其它历史和草稿，并允许权威快照重建', async version => {
    const target = owner(`history-format-upgrade-${version}`), other = { ...target, threadId: 'other-thread' };
    const writer = new ThreadHistoryCache();
    writer.remember(target, history(), failure);
    writer.remember(other, { ...history(), threadId: other.threadId }, failure);
    await writer.flushAll();
    const key = browserViewKey(target.gatewayId, 'thread-history', target.workspaceId, target.sessionId, target.threadId);
    const index = browserViewKey(target.gatewayId, 'thread-history-v1');
    await updateBrowserView(key, current => ({ ...current as object, version }));
    await updateBrowserView(`draft:${key}`, () => '保留草稿');
    const diagnostics = spyOn(console, 'warn');
    try {
      const reader = new ThreadHistoryCache();
      expect(await reader.read(target, 'scope')).toBeNull();
      expect(await readBrowserView(key)).toBeUndefined();
      expect(await readBrowserView<Record<string, unknown>>(index)).not.toHaveProperty(key);
      expect(await readBrowserView<string>(`draft:${key}`)).toBe('保留草稿');
      expect((await reader.read(other, 'other-scope'))?.threadId).toBe(other.threadId);
      expect(diagnostics).toHaveBeenCalledWith('会话历史展示缓存格式已失效，将重新同步', { owner: target, version });
      reader.remember(target, history(), failure);
      await reader.flushAll();
      expect((await new ThreadHistoryCache().read(target, 'rebuilt'))?.turnsById).toEqual(history().turnsById);
    } finally { diagnostics.mockRestore(); }
  });

  test('清除期间尚未完成的磁盘读取不能重新交付或恢复旧镜像，其它 Thread 不受影响', async () => {
    const target = owner('history-delete-reading'), other = { ...target, threadId: 'other-thread' };
    const writer = new ThreadHistoryCache();
    writer.remember(target, history(), failure);
    writer.remember(other, { ...history(), threadId: other.threadId }, failure);
    await writer.flushAll();
    const cache = new ThreadHistoryCache();
    // 读取仍在原 IndexedDB 事务中；删除不能只清空此刻尚为空的内存。
    const first = cache.read(target, 'first-scope'), second = cache.read(target, 'second-scope');
    const unaffected = cache.read(other, 'other-scope');
    await cache.remove(target);
    expect(await first).toBeNull();
    expect(await second).toBeNull();
    expect((await unaffected)?.scopeKey).toBe('other-scope');
    expect(await cache.read(target, 'after-delete')).toBeNull();
    expect(await new ThreadHistoryCache().read(target, 'cold-after-delete')).toBeNull();
  });

  test('清除前的迟到读取不能替换随后取得的新快照或其持久化结果', async () => {
    const target = owner('history-delete-then-remember'), writer = new ThreadHistoryCache();
    writer.remember(target, history(), failure);
    await writer.flushAll();
    const cache = new ThreadHistoryCache(), stale = cache.read(target, 'old-scope');
    const removing = cache.remove(target);
    const current = { ...history(), historyViewRevision: 2,
      turnsById: { job_latest: { ...turnDetail(1), revision: 2, final_response: '新快照正文' } } };
    cache.remember(target, current, failure);
    await removing;
    expect(await stale).toBeNull();
    expect((await cache.read(target, 'new-scope'))?.historyViewRevision).toBe(2);
    await cache.flushAll();
    const cold = await new ThreadHistoryCache().read(target, 'cold');
    expect(cold?.historyViewRevision).toBe(2);
    expect(cold?.turnsById).toEqual(current.turnsById);
  });

  test('同 Thread 的并发冷读取共用一次磁盘读取，但各自保留 scope', async () => {
    const target = owner('history-shared-read'), writer = new ThreadHistoryCache();
    writer.remember(target, history(), failure);
    await writer.flushAll();
    const cache = new ThreadHistoryCache(), transaction = spyOn(IDBDatabase.prototype, 'transaction');
    try {
      const [first, second] = await Promise.all([cache.read(target, 'first'), cache.read(target, 'second')]);
      expect(first?.scopeKey).toBe('first');
      expect(second?.scopeKey).toBe('second');
      expect(first?.turnsById).toEqual(second?.turnsById);
      expect(transaction.mock.calls.filter(([, mode]) => mode === 'readonly')).toHaveLength(1);
    } finally { transaction.mockRestore(); }
  });

  test('共享冷读取失败向每个调用方保留原错误，并允许明确重试', async () => {
    const cache = new ThreadHistoryCache(), target = owner('history-shared-read-failure');
    const error = new Error('历史镜像磁盘拒读');
    const transaction = spyOn(IDBDatabase.prototype, 'transaction').mockImplementationOnce(() => { throw error; });
    try {
      const first = cache.read(target, 'first'), second = cache.read(target, 'second');
      const outcomes = await Promise.allSettled([first, second]);
      expect(outcomes).toEqual([{ status: 'rejected', reason: error }, { status: 'rejected', reason: error }]);
    } finally { transaction.mockRestore(); }
    expect(await cache.read(target, 'retry')).toBeNull();
  });

  test('有限保留最近 64 个 Thread，不无限堆积正文', async () => {
    const cache = new ThreadHistoryCache();
    // 淘汰按保存时间排序；明确各快照的年龄，不依赖循环恰好跨过毫秒边界。
    const clock = spyOn(Date, 'now');
    try {
      for (let index = 0; index < 66; index++) {
        clock.mockReturnValue(index + 1);
        const target = { ...owner('history-limit'), sessionId: `session-${index}` };
        cache.remember(target, history(), failure);
        await cache.flush(target);
      }
      const reload = new ThreadHistoryCache();
      expect(await reload.read({ ...owner('history-limit'), sessionId: 'session-0' }, 'scope')).toBeNull();
      expect(await reload.read({ ...owner('history-limit'), sessionId: 'session-65' }, 'scope')).not.toBeNull();
    } finally { clock.mockRestore(); }
  });

  test('恢复镜像保持可见；bootstrap 不把它标记为已同步，权威空历史清除所有旧 Turn', async () => {
    const target = owner('history-authoritative');
    const cache = new ThreadHistoryCache();
    cache.remember(target, history(), failure);
    await cache.flush(target);
    const restored = beginTurnBootstrap((await cache.read(target, 'scope'))!, 1);
    const syncedMetadata = applyTurnBootstrap(restored, 1, { ...bootstrap('ready', 1), latest_turn: null });
    expect(syncedMetadata.orderedTurnIds).toEqual(['job_latest']);
    expect(syncedMetadata.phase).toBe('bootstrapping');
    const synced = applyTurnHistoryPage(syncedMetadata, { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING,
      projection_epoch: 1, items: [], internal_executions: [], has_before: false, before_cursor: null });
    expect(synced.orderedTurnIds).toEqual([]);
    expect(synced.restoredFromCache).toBeUndefined();
    expect(synced.phase).toBe('ready');
    expect(synced.eventCursor).toBe('event-1');
  });
  test('新代际 bootstrap 只同步元数据，保留旧只读窗口直到新代际历史整体替换', () => {
    const cached = beginTurnBootstrap({ ...history(), restoredFromCache: true as const, historyViewRevision: 8 }, 1);
    const metadata = bootstrap('ready', 2);
    const next = applyTurnBootstrap(cached, 1, { ...metadata,
      latest_turn: { ...metadata.latest_turn!, turn_id: 'metadata-only', source_view_revision: 1 } });
    expect(next.projectionEpoch).toBe(2);
    expect(next.restoredFromCache).toBe(true);
    expect(next.phase).toBe('bootstrapping');
    expect(next.orderedTurnIds).toEqual(cached.orderedTurnIds);
    expect(next.turnsById).toEqual(cached.turnsById);
    expect(next.eventCursor).toBe('event-2');
    const synced = applyTurnHistoryPage(next, { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING,
      source_view_revision: 1, projection_epoch: 2, items: [], internal_executions: [] });
    expect(synced.orderedTurnIds).toEqual([]);
    expect(synced.restoredFromCache).toBeUndefined();
    expect(synced.phase).toBe('ready');
    expect(synced.historyViewRevision).toBe(1);
  });

  test('迟到的较低历史版本不能把已恢复的较新正文清空或标记为已同步', () => {
    const cached = { ...history(), restoredFromCache: true as const, historyViewRevision: 8 };
    const stale = applyTurnHistoryPage(cached, { thread_id: THREAD_ID, ...HISTORY_SOURCE_BINDING,
      source_view_revision: 7, projection_epoch: 1, items: [], internal_executions: [] });
    expect(stale.orderedTurnIds).toEqual(['job_latest']);
    expect(stale.restoredFromCache).toBe(true);
    expect(stale.error).toContain('版本落后');
  });
});
