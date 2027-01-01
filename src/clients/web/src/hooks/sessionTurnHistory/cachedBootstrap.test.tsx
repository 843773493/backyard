import { afterEach, expect, test } from 'bun:test';
import React from 'react';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { useSessionTurnHistory } from './useSessionTurnHistory';
import { getSessionTurnBootstrap } from '../../api/session/sessionTurnHistory';
import { createSessionTurnTimeline, upsertTurns } from '../../state/session/turnTimeline';
import { appState, emptyPendingResponse, bootstrap, emptyHistoryPageResponse, installWindow, latestTurn, originalFetch,
  restoreTurnHistoryTestGlobals, SESSION_ID, SCOPE_KEY, THREAD_ID, WORKSPACE_KEY, WORKSPACE_OWNER, turnDetail, wait } from './testFixtures';

afterEach(restoreTurnHistoryTestGlobals);

test.each(['mounted', 'unmounted', 'revision', 'rapid'] as const)('恢复带 Item 锚点的阅读窗口（%s）', async change => {
  installWindow(9152);
  let state = appState();
  const previous = turnDetail(1);
  state.turnTimelinesByThreadScope.set(SCOPE_KEY, { ...upsertTurns(createSessionTurnTimeline(SCOPE_KEY), [previous]),
    threadId: THREAD_ID, phase: 'ready', projectionEpoch: 1, historyViewRevision: previous.source_view_revision });
  const historyReads: unknown[] = [];
  let bootstrapReads = 0;
  let finishCancelledBootstrap: (() => void) | undefined;
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), 'http://127.0.0.1:9152').pathname;
    if (path === '/api/gateway/auth/local-credential') return Response.json({ data: { token: 'resume-reading' } });
    if (path.endsWith('/pending-requests')) return emptyPendingResponse();
    if (path.endsWith('/bootstrap')) {
      const revision = previous.source_view_revision + Number(++bootstrapReads > 1 && change === 'revision');
      const response = Response.json({ code: 0, message: 'ok', request_id: 'resume-reading', data: {
        ...bootstrap('ready', 1), latest_turn: { ...latestTurn(), source_view_revision: revision },
      } });
      if (change === 'rapid' && bootstrapReads === 2) {
        return new Promise<Response>(resolve => { finishCancelledBootstrap = () => resolve(response); });
      }
      return response;
    }
    if (path.endsWith('/history')) {
      historyReads.push(JSON.parse(String(args[1]?.body)));
      return emptyHistoryPageResponse('around-item', 1);
    }
    throw new Error(`未声明的请求：${path}`);
  }, { preconnect: originalFetch.preconnect });
  const current = () => state.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
  function Harness({ visible, retained }: { visible: boolean; retained: boolean }) {
    useSessionTurnHistory({ apiPort: visible ? 9152 : null, sessionId: SESSION_ID, threadId: THREAD_ID,
      workspaceId: WORKSPACE_KEY, sessionCacheKey: SCOPE_KEY, getCurrentTimeline: current, reloadNonce: 0,
      resumeLoadedWindow: true, retainsReadingWindow: retained,
      readInitialAnchor: () => visible && bootstrapReads === 0 ? undefined : { anchor_item_id: 'reading-item' },
      setState: update => { state = typeof update === 'function' ? update(state) : update; } });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness visible retained />); await wait(20); });
    await act(async () => {
      renderer.update(<Harness visible={false} retained={change !== 'unmounted'} />);
      await wait(20);
    });
    await act(async () => { renderer.update(<Harness visible retained />); await wait(20); });
    if (change === 'rapid') {
      expect(current().phase).toBe('bootstrapping');
      await act(async () => { renderer.update(<Harness visible={false} retained />); await wait(20); });
      await act(async () => { renderer.update(<Harness visible retained />); await wait(20); });
    }
    expect(bootstrapReads).toBe(change === 'rapid' ? 3 : 2);
    if (change === 'mounted' || change === 'rapid') {
      expect(historyReads).toHaveLength(0);
      expect(current().turnsById.job_latest).toBe(previous);
    } else {
      expect(historyReads).toEqual([expect.objectContaining({ direction: 'around', anchor_item_id: 'reading-item' })]);
    }
  } finally {
    act(() => renderer.unmount());
    finishCancelledBootstrap?.();
  }
});

test.each(['unchanged', 'revision', 'epoch'] as const)('失败操作校准按权威版本决定是否保留窗口（%s）', async change => {
  installWindow(9151);
  const original = bootstrap('ready', 1);
  const previous = turnDetail(1);
  const epoch = change === 'epoch' ? 2 : 1;
  const nextTurn = change === 'revision' ? { ...latestTurn(),
    source_view_revision: previous.source_view_revision + 1 } : null;
  let state = appState();
  state.turnTimelinesByThreadScope.set(SCOPE_KEY, { ...upsertTurns(createSessionTurnTimeline(SCOPE_KEY), [previous]),
    threadId: THREAD_ID, phase: 'ready', projectionEpoch: 1, historyViewRevision: previous.source_view_revision });
  let answer!: (value: Response) => void;
  const delayed = new Promise<Response>(resolve => { answer = resolve; });
  let calls = 0, pageReads = 0;
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), 'http://127.0.0.1:9151').pathname;
    if (path === '/api/gateway/auth/local-credential') return Response.json({ data: { token: 'reconcile-failure' } });
    if (path.endsWith('/pending-requests')) return emptyPendingResponse();
    if (path.endsWith('/bootstrap')) return ++calls === 1
      ? Response.json({ code: 0, message: 'ok', request_id: 'initial', data: original }) : delayed;
    if (path.endsWith('/history')) {
      pageReads++;
      const page = await emptyHistoryPageResponse('reconciled', epoch).json();
      if (nextTurn) {
        page.data.source_view_revision = nextTurn.source_view_revision;
        page.data.items = [nextTurn];
      }
      return Response.json(page);
    }
    throw new Error(`未声明的请求：${path}`);
  }, { preconnect: originalFetch.preconnect });
  const current = () => state.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
  function Harness({ reloadNonce }: { reloadNonce: number }) {
    useSessionTurnHistory({ apiPort: 9151, sessionId: SESSION_ID, threadId: THREAD_ID, workspaceId: WORKSPACE_KEY,
      sessionCacheKey: SCOPE_KEY, getCurrentTimeline: current, reloadNonce, reconcileOnReload: reloadNonce === 1,
      setState: update => { state = typeof update === 'function' ? update(state) : update; } });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness reloadNonce={0} />); await wait(20); });
    const oldTurn = current().turnsById.job_latest;
    await act(async () => { renderer.update(<Harness reloadNonce={1} />); await wait(20); });
    expect(calls).toBe(2);
    expect(current().turnsById.job_latest).toBe(oldTurn);
    expect(current().phase).toBe('bootstrapping');
    await act(async () => {
      answer(Response.json({ code: 0, message: 'ok', request_id: 'after-failure',
        data: change === 'unchanged' ? original : { ...bootstrap('ready', epoch), latest_turn: nextTurn } }));
      await wait(20);
    });
    expect(current().phase).toBe('ready');
    expect(pageReads).toBe(change === 'unchanged' ? 0 : 1);
    expect(current().projectionEpoch).toBe(epoch);
    if (change === 'epoch') {
      expect(current().orderedTurnIds).toEqual([]);
    } else if (nextTurn) {
      expect(current().historyViewRevision).toBe(nextTurn.source_view_revision);
      expect(current().turnsById.job_latest.items_view).toBe('summary');
    } else {
      expect(current().turnsById.job_latest).toBe(oldTurn);
    }
  } finally { act(() => renderer.unmount()); }
});

test.each([{ epoch: 1, cachedRevision: 1 }, { epoch: 2, cachedRevision: 8 }])(
  '真实历史入口保留恢复镜像直到代际 $epoch 的权威历史页返回', async ({ epoch, cachedRevision }) => {
  installWindow(9149);
  let state = appState();
  state.turnTimelinesByThreadScope.set(SCOPE_KEY, { ...upsertTurns(createSessionTurnTimeline(SCOPE_KEY), [turnDetail(1)]),
    threadId: THREAD_ID, phase: 'bootstrapping', restoredFromCache: true, projectionEpoch: 1, historyViewRevision: cachedRevision });
  let finishBootstrap!: (value: Response) => void, finishHistory!: (value: Response) => void;
  const pendingBootstrap = new Promise<Response>(resolve => { finishBootstrap = resolve; });
  const pendingHistory = new Promise<Response>(resolve => { finishHistory = resolve; });
  const paths: string[] = [];
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), 'http://127.0.0.1:9149').pathname;
    if (path === '/api/gateway/auth/local-credential') return Response.json({ data: { token: 'cached-bootstrap' } });
    paths.push(path);
    if (path.endsWith("/pending-requests")) return emptyPendingResponse();
    if (path.endsWith('/bootstrap')) return pendingBootstrap;
    if (path.endsWith('/history')) return pendingHistory;
    throw new Error(`未声明的请求：${path}`);
  }, { preconnect: originalFetch.preconnect });
  const current = () => state.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
  function Harness() {
    useSessionTurnHistory({ apiPort: 9149, sessionId: SESSION_ID, threadId: THREAD_ID, workspaceId: WORKSPACE_KEY,
      sessionCacheKey: SCOPE_KEY, getCurrentTimeline: current, reloadNonce: 0,
      setState: update => { state = typeof update === 'function' ? update(state) : update; } });
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Harness />); await wait(20); });
    expect(current().orderedTurnIds).toEqual(['job_latest']);
    expect(current().phase).toBe('bootstrapping');
    await act(async () => {
      finishBootstrap(Response.json({ code: 0, message: 'ok', request_id: 'cached-bootstrap', data: { ...bootstrap('ready', epoch), latest_turn: null } }));
      await wait(20);
    });
    expect(paths.some(path => path.endsWith('/history'))).toBe(true);
    expect(current().orderedTurnIds).toEqual(['job_latest']);
    expect(current().phase).toBe('bootstrapping');
    expect(current().restoredFromCache).toBe(true);
    await act(async () => { finishHistory(emptyHistoryPageResponse('cached-history', epoch)); await wait(20); });
    expect(current().orderedTurnIds).toEqual([]);
    expect(current().restoredFromCache).toBeUndefined();
    expect(current().phase).toBe('ready');
  } finally { act(() => renderer.unmount()); }
});

test.each(['bootstrap', 'history', 'supplied-bootstrap'] as const)(
  '%s 失败后保留只读镜像和原错误，明确重试取得权威历史后才退出预览', async failureStage => {
    installWindow(9150);
    let state = appState(), recovering = false;
    state.turnTimelinesByThreadScope.set(SCOPE_KEY, { ...upsertTurns(createSessionTurnTimeline(SCOPE_KEY), [turnDetail(1)]),
      threadId: THREAD_ID, phase: 'bootstrapping', restoredFromCache: true, projectionEpoch: 1, historyViewRevision: 8 });
    const paths: string[] = [];
    globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
      const path = new URL(String(args[0]), 'http://127.0.0.1:9150').pathname;
      if (path === '/api/gateway/auth/local-credential') return Response.json({ data: { token: 'cached-retry' } });
      paths.push(path);
      const headers = new Headers(args[1]?.headers);
      expect(headers.get('X-Backyard-Target-Gateway-Id')).toBe(WORKSPACE_OWNER.gateway_id);
      expect(headers.get('X-Backyard-Workspace-Id')).toBe(WORKSPACE_OWNER.workspace_id);
      if (!recovering && path.endsWith('/' + (failureStage === 'supplied-bootstrap' ? 'bootstrap' : failureStage))) {
        return Response.json({ detail: '历史来源暂不可用，请保留原镜像' }, { status: 503 });
      }
      if (path.endsWith("/pending-requests")) return emptyPendingResponse();
      if (path.endsWith('/bootstrap')) return Response.json({ code: 0, message: 'ok', request_id: 'metadata-2',
        data: { ...bootstrap('ready', 2), latest_turn: null } });
      if (path.endsWith('/history')) return emptyHistoryPageResponse('history-2', 2);
      throw new Error(`未声明的请求：${path}`);
    }, { preconnect: originalFetch.preconnect });
    // 与宿主一致，在挂载前启动真实 reader；原 Promise 的拒绝仍交历史 owner 呈现。
    const initialBootstrap = failureStage === 'supplied-bootstrap'
      ? getSessionTurnBootstrap(9150, SESSION_ID, WORKSPACE_KEY, undefined, THREAD_ID) : undefined;
    const current = () => state.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
    function Harness({ reloadNonce }: { reloadNonce: number }) {
      useSessionTurnHistory({ initialBootstrap, apiPort: 9150, sessionId: SESSION_ID, threadId: THREAD_ID, workspaceId: WORKSPACE_KEY,
        sessionCacheKey: SCOPE_KEY, getCurrentTimeline: current, reloadNonce,
        setState: update => { state = typeof update === 'function' ? update(state) : update; } });
      return null;
    }
    let renderer!: ReactTestRenderer;
    try {
      await initialBootstrap?.catch(() => undefined);
      await act(async () => { renderer = create(<Harness reloadNonce={0} />); await wait(20); });
      expect(current().orderedTurnIds).toEqual(['job_latest']);
      expect(current().restoredFromCache).toBe(true);
      expect(current().phase).not.toBe('ready');
      expect(current().error).toContain('历史来源暂不可用');
      expect(current().loadingBefore).toBe(false);
      expect(current().loadingAfter).toBe(false);
      expect(paths.filter(path => path.endsWith('/bootstrap'))).toHaveLength(1);
      expect(paths.filter(path => path.endsWith('/history'))).toHaveLength(failureStage === 'history' ? 1 : 0);
      recovering = true;
      await act(async () => { renderer.update(<Harness reloadNonce={1} />); await wait(20); });
      expect(current().orderedTurnIds).toEqual([]);
      expect(current().restoredFromCache).toBeUndefined();
      expect(current().phase).toBe('ready');
      expect(current().projectionEpoch).toBe(2);
      expect(current().error).toBeNull();
    } finally { act(() => renderer.unmount()); }
  });

test.each(["skipped", "lost", "accepted"] as const)("后台恢复 %s 后复读失败，旧按钮与只读重试都不再提交", async outcome => {
  installWindow(9154);
  let state = appState(), writes = 0, reads = 0;
  const current = () => state.turnTimelinesByThreadScope.get(SCOPE_KEY)!;
  globalThis.fetch = Object.assign(async (...args: Parameters<typeof fetch>) => {
    const path = new URL(String(args[0]), "http://127.0.0.1:9154").pathname;
    if (path.endsWith("/local-credential")) return Response.json({ data: { token: "recovery" } });
    if (path.endsWith("/bootstrap")) {
      reads++;
      if (reads === 1) return Response.json({ detail: { owner: "thread_recovery", code: "thread_recovery_failed", message: "未结工作" } }, { status: 503 });
      if (reads === 2) return Response.json({ detail: "复读失败" }, { status: 500 });
      return Response.json({ request_id: "rechecked", code: 0, message: "ok", data: { ...bootstrap("ready", 1), latest_turn: null } });
    }
    if (path.endsWith("/recovery/retry")) {
      writes++;
      if (outcome === "lost") throw new TypeError("Failed to fetch");
      return Response.json({ request_id: "write", code: 0, message: "ok", data: { retried: outcome === "accepted" } });
    }
    if (path.endsWith("/pending-requests")) return emptyPendingResponse();
    if (path.endsWith("/history")) return emptyHistoryPageResponse("read", 1);
    throw new Error(path);
  }, { preconnect: originalFetch.preconnect });
  let history!: ReturnType<typeof useSessionTurnHistory>;
  function Harness() {
    history = useSessionTurnHistory({ apiPort: 9154, sessionId: SESSION_ID, threadId: THREAD_ID, workspaceId: WORKSPACE_KEY,
      sessionCacheKey: SCOPE_KEY, getCurrentTimeline: current, reloadNonce: 0,
      setState: update => { state = typeof update === "function" ? update(state) : update; } });
    return null;
  }
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<Harness />); await wait(20); });
  try {
    expect(current().recoveryError).toBe("未结工作");
    const generation = current().generation;
    const retry = history.retryRecovery;
    await expect(retry(generation, () => { throw new Error("权限已变化"); })).rejects.toThrow("权限已变化");
    expect(writes).toBe(0);
    await act(async () => {
      const first = retry(generation, () => {});
      await retry(generation, () => {});
      if (outcome === "lost") await expect(first).rejects.toThrow();
      else expect(await first).toBe(outcome === "accepted");
    });
    await act(async () => { await wait(20); });
    expect(current().recoveryError).toBeNull();
    expect(current().error).toContain("复读失败");
    await retry(generation, () => {});
    await act(async () => { history.refreshTurnHistory(); });
    await act(async () => { await wait(20); });
    expect(writes).toBe(1);
    expect(reads).toBe(3);
    expect(current().error).toBeNull();
  } finally { act(() => renderer.unmount()); }
});
