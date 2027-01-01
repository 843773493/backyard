import { afterEach, expect, test, jest } from 'bun:test';
import type { GatewayManagementDirectoryDTO } from '@backyard/protocol/json/gateway/v2/public';
import { RealtimeTestSocket, useRealtimeSocket } from '../../../../../../tests/harness/js/realtime-socket';
import { consumeRealtimeSubscription, RealtimeConnectionExhaustedError, sharedRealtimeSnapshot } from './realtime';
import { HttpRequestError, installWorkspaceStartupWait, invalidateGatewayToken, workspaceHeader } from '../http';
import { observeConnectionDirectory, onConnectionInvalidated } from '../gateway/connectionDirectory';
import { watchGatewayUserDataStatus } from '../../gatewayApi';
import { watchThreadNoticeState } from '../threadNotices';
import {
  consumeRealtimeEvents,
  defineRealtimeEvent,
  REALTIME_IDLE_TIMEOUT_MS,
  RealtimeDisconnectedError,
  RealtimeTransportError,
  runWithRealtimeReconnect,
} from '../../../../../shared/realtime.js';
import { gatewayWorkspaceKey, workspaceRequestKey } from '../workspaceIdentity';
import { observeWorkspaceResources } from '../workspaceResources';
import { controlSessionResource, getSessionResources, observeSessionResources } from "../session/sessionResources";
import { observeThreadExecution } from '../jobs';
import { openRealtimeSubscription } from '../../../../../shared/realtime.js';
import type { RealtimeEventDefinition } from '../../../../../shared/realtime.js';

useRealtimeSocket();
const originalFetch = globalThis.fetch;
afterEach(() => { jest.useRealTimers(); globalThis.fetch = originalFetch; });
async function until(check: () => boolean): Promise<void> {
  for (let i = 0; i < 100; i++) { if (check()) return; await new Promise(resolve => setTimeout(resolve, 1)); }
  throw new Error('测试条件未收敛');
}
async function flushMicrotasks(rounds = 150): Promise<void> {
  for (let index = 0; index < rounds; index += 1) await Promise.resolve();
}
function backend(handler: (url: URL, init?: RequestInit) => Response | Promise<Response>): void {
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    return url.pathname.endsWith('/local-credential') ? Response.json({ data: { token: 'token' } }) : handler(url, init);
  }, { preconnect: originalFetch.preconnect });
}

test('已取消的订阅不创建物理连接，也不占用后续订阅的认证身份', async () => {
  const cancelled = new AbortController();
  cancelled.abort(new DOMException('视图已关闭', 'AbortError'));
  const url = 'ws://127.0.0.1:49958/api/gateway/realtime';
  await expect(openRealtimeSubscription(url, 'old-token', { path: '/cancelled' }, cancelled.signal)).rejects.toThrow('视图已关闭');
  await Promise.resolve();
  expect(RealtimeTestSocket.sockets).toHaveLength(0);
  backend(() => new Response(new ReadableStream()));
  const response = await openRealtimeSubscription(url, 'new-token', { path: '/active' });
  expect(RealtimeTestSocket.sockets).toHaveLength(1);
  expect(RealtimeTestSocket.sockets[0]!.commands.find(command => command.type === 'auth')!.token).toBe('new-token');
  await response.events.cancel();
});

test('跨工作区动态订阅只建一个 WS，独立取消、最后关闭并回收 reader', async () => {
  const streams = new Map<string, ReadableStreamDefaultController<Uint8Array>>(), closed: string[] = [];
  backend(url => new Response(new ReadableStream<Uint8Array>({ start(c) { streams.set(url.pathname, c); }, cancel() { closed.push(url.pathname); } }), { headers: { "Content-Type": "application/x-ndjson" } }));
  const a = new AbortController(), b = new AbortController();
  const values: string[] = [];
  const options = (signal: AbortSignal) => ({ signal, events: { changed: defineRealtimeEvent(data => data, value => values.push(String(value))) } });
  const first = consumeRealtimeSubscription(49951, () => ({ path: '/first', headers: { 'X-Backyard-Workspace-ID': 'one' } }), options(a.signal));
  const second = consumeRealtimeSubscription(49951, () => ({ path: '/second', headers: { 'X-Backyard-Workspace-ID': 'two' } }), options(b.signal));
  await until(() => streams.size === 2);
  const socket = RealtimeTestSocket.sockets[0]!;
  expect(RealtimeTestSocket.sockets).toHaveLength(1);
  expect(socket.commands.filter(c => c.type === 'subscribe').map(c => c.headers)).toEqual([
    { 'X-Backyard-Workspace-ID': 'one' }, { 'X-Backyard-Workspace-ID': 'two' },
  ]);
  a.abort(); await first;
  await until(() => closed.includes('/first'));
  expect(socket.readyState).toBe(1);
  socket.event(Number(socket.commands.find(c => c.type === 'subscribe')!.subscription_id), JSON.parse(JSON.stringify({ type: "event", event: "changed", id: null, data: "late" }) + "\n"));
  streams.get('/second')!.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "changed", id: null, data: "alive" }) + "\n"));
  await until(() => values.length === 1);
  expect(values).toEqual(['alive']);
  b.abort(); await second;
  expect(socket.readyState).toBe(3);
  await until(() => closed.length === 2);
});

test('HTTP 410 保留 request_id 与 owner detail，协议错误只结束本订阅', async () => {
  let requests = 0;
  backend(() => Response.json({ detail: { code: 'cursor_gone' } }, { status: 410, headers: { 'X-Request-ID': 'request-test' } }));
  await expect(consumeRealtimeSubscription(49952, () => ({ path: ++requests === 1 ? '/gone' : '/different-cursor' }), { events: {} }))
    .rejects.toMatchObject({ status: 410, path: '/gone', requestId: 'request-test', detail: { code: 'cursor_gone' } } satisfies Partial<HttpRequestError>);
  expect(requests).toBe(1);
});

test('重连重新读取已消费游标，不重放历史且仍只共享一个连接', async () => {
  let after = 0, requests = 0;
  backend(() => { requests++; return new Response(new ReadableStream<Uint8Array>({ start(c) {
    c.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "changed", id: String(requests), data: requests }) + "\n"));
  } }), { headers: { "Content-Type": "application/x-ndjson" } }); });
  const controller = new AbortController();
  const pending = consumeRealtimeSubscription(49953, () => ({ path: `/events?after=${after}` }), {
    signal: controller.signal, events: { changed: defineRealtimeEvent(Number, value => { after = value; }) },
  });
  await until(() => after === 1);
  RealtimeTestSocket.sockets[0]!.close();
  await new Promise(resolve => setTimeout(resolve, 1050));
  await until(() => after === 2);
  expect(RealtimeTestSocket.sockets[1]!.commands.find(c => c.type === 'subscribe')!.path).toBe('/events?after=1');
  controller.abort(); await pending;
});

test('半开连接会关闭底层 WS 并结束所有订阅，即使有订阅未设置读超时', async () => {
  jest.useFakeTimers();
  backend(() => new Response(new ReadableStream()));
  const url = 'ws://127.0.0.1:49963/api/gateway/realtime';
  const [first, second] = await Promise.all(['/first', '/second'].map(path =>
    openRealtimeSubscription(url, 'token', { path })));
  const firstRead = consumeRealtimeEvents(first!, { events: {} }).catch(error => error);
  const secondRead = consumeRealtimeEvents(second!, { events: {} }).catch(error => error);
  const socket = RealtimeTestSocket.sockets[0]!;
  jest.advanceTimersByTime(REALTIME_IDLE_TIMEOUT_MS - 1);
  expect(socket.readyState).toBe(1);
  jest.advanceTimersByTime(1);
  expect(socket.readyState).toBe(3);
  for (const [path, result] of [['/first', firstRead], ['/second', secondRead]] as const) {
    expect(await result).toMatchObject({ path, stableWindowEligible: false });
  }
  const replacement = await openRealtimeSubscription(url, 'token', { path: '/resume' });
  expect(RealtimeTestSocket.sockets).toHaveLength(2);
  await replacement.events.cancel();
});

test('终端同路由共享观察，不同连接独立订阅且共用页面实时连接', async () => {
  const requests: string[] = [], cancelled: string[] = [];
  backend((_, init) => {
    const connection = new Headers(init?.headers).get("x-backyard-gateway-connection-id")!;
    requests.push(connection);
    return new Response(new ReadableStream<Uint8Array>({ start(c) {
      c.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "resources_changed", id: null, data: { resource_ids: null } }) + "\n"));
    }, cancel() { cancelled.push(connection); } }), { headers: { "Content-Type": "application/x-ndjson" } });
  });
  const a = new AbortController(), b = new AbortController(), alternate = new AbortController();
  const route = { gateway_id: 'gateway-test', workspace_id: '00000000-0000-4000-8000-000000000001', gateway_connection_id: 'direct' };
  const seen: unknown[] = [];
  const first = observeWorkspaceResources(49954, route, value => seen.push(value), a.signal);
  try {
    await until(() => seen.length === 1);
    const second = observeWorkspaceResources(49954, { ...route }, value => seen.push(value), b.signal);
    expect(seen).toEqual([null, null]);
    expect(requests).toEqual(['direct']);
    const relay = observeWorkspaceResources(49954, { ...route, gateway_connection_id: 'relay' }, value => seen.push(value), alternate.signal);
    await until(() => seen.length === 3);
    expect(requests).toEqual(['direct', 'relay']);
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
    a.abort(); await first; expect(cancelled).toEqual([]);
    b.abort(); await second; await until(() => cancelled.length === 1);
    expect(cancelled).toEqual(['direct']);
    alternate.abort(); await relay; await until(() => cancelled.length === 2);
    expect(cancelled).toEqual(['direct', 'relay']);
  } finally { a.abort(); b.abort(); alternate.abort(); }
});

test('执行观察的迟到视图回放失败会释放自身，最后正常视图关闭后回收数据源', async () => {
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  let requests = 0, cancelled = 0;
  const snapshot = { session_id: 'session', thread_id: 'thread', active_job_id: null, requests: [], snapshot_version: 1 };
  backend(() => {
    requests++;
    return new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        stream = controller;
        controller.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "pending", id: null, data: snapshot }) + "\n"));
      }, cancel() { cancelled++; },
    }), { headers: { 'Content-Type': 'application/x-ndjson' } });
  });
  const a = new AbortController(), b = new AbortController();
  const versions: number[] = [];
  const workspace = gatewayWorkspaceKey({ gatewayId: 'gateway-test', workspaceId: '00000000-0000-4000-8000-000000000001' });
  const first = observeThreadExecution(49962, workspace, 'session', 'thread', {
    pending: value => { versions.push(value.snapshot_version!); },
  }, a.signal);
  try {
    await until(() => versions.length === 1);
    await expect(observeThreadExecution(49962, workspace, 'session', 'thread', {
      pending: () => { throw new Error('迟到视图渲染失败'); },
    }, b.signal)).rejects.toThrow('迟到视图渲染失败');
    stream.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "pending", id: null, data: { ...snapshot, snapshot_version: 2 } }) + "\n"));
    await until(() => versions.length === 2);
    expect(versions).toEqual([1, 2]);
    expect(requests).toBe(1);
    a.abort(); await first;
    await until(() => cancelled === 1);
    expect(RealtimeTestSocket.sockets[0]!.readyState).toBe(3);
  } finally { a.abort(); b.abort(); await first; }
});

test('其它订阅持续心跳不会掩盖一个 source 的空闲超时', async () => {
  jest.useFakeTimers();
  let heartbeat: ReturnType<typeof setInterval> | undefined;
  let active = 0, silentAttempts = 0;
  backend(url => new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      if (url.pathname === '/healthy') heartbeat = setInterval(() => {
        active++;
        controller.enqueue(new TextEncoder().encode('{"type":"heartbeat"}\n'));
      }, 500);
      else silentAttempts += 1;
    }, cancel() { if (url.pathname === '/healthy') clearInterval(heartbeat); },
  }), { headers: { 'Content-Type': 'application/x-ndjson' } }));
  const controller = new AbortController();
  const healthy = consumeRealtimeSubscription(49955, () => ({ path: '/healthy' }), {
    signal: controller.signal, idleTimeoutMs: 100_000, events: {},
  });
  try {
    const silent = consumeRealtimeSubscription(49955, () => ({ path: '/silent' }), {
      idleTimeoutMs: 35, events: {}, idleTimeoutError: () => new Error('silent-source-idle'),
    }).catch((error: unknown) => error);
    await flushMicrotasks();
    for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000]) {
      jest.advanceTimersByTime(35);
      await flushMicrotasks();
      jest.advanceTimersByTime(delay);
      await flushMicrotasks();
    }
    jest.advanceTimersByTime(35);
    await flushMicrotasks();
    const failure = await silent;
    expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
    expect(failure).toMatchObject({
      cause: {
        path: '/silent',
        cause: expect.objectContaining({ message: 'silent-source-idle' }),
      },
    });
    expect(silentAttempts).toBe(7);
    expect(active).toBeGreaterThan(1);
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
    expect(RealtimeTestSocket.sockets[0]!.readyState).toBe(1);
  } finally { controller.abort(); await healthy; clearInterval(heartbeat); }
});

test('首帧认证拒绝沿唯一凭据缓存刷新一次，不在 URL 暴露 token', async () => {
  let credentials = 0;
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    return url.pathname.endsWith('/local-credential')
      ? Response.json({ data: { token: `credential-${++credentials}` } })
      : new Response(new ReadableStream(), { headers: { 'Content-Type': 'application/x-ndjson' } });
  }, { preconnect: originalFetch.preconnect });
  const socketClass = globalThis.WebSocket;
  class AuthSocket extends RealtimeTestSocket {
    override send(raw: string): void {
      const command = JSON.parse(raw);
      if (command.type === 'auth' && command.token === 'credential-1') {
        this.commands.push(command);
        this.control({ type: 'error', status: 401, message: '401: invalid local token', request_id: 'auth-rejected' });
      } else super.send(raw);
    }
  }
  globalThis.WebSocket = AuthSocket as unknown as typeof WebSocket;
  const controller = new AbortController();
  try {
    await consumeRealtimeSubscription(49956, () => ({ path: '/events' }), {
      signal: controller.signal, events: {}, onConnected: () => controller.abort(),
    });
    expect(credentials).toBe(2);
    expect(RealtimeTestSocket.sockets).toHaveLength(2);
    expect(RealtimeTestSocket.sockets.map(socket => new URL(socket.url).search)).toEqual(['', '']);
    expect(RealtimeTestSocket.sockets[1]!.commands.find(command => command.type === 'auth')!.token).toBe('credential-2');
  } finally { controller.abort(); globalThis.WebSocket = socketClass; }
});

test('刷新后的凭据仍被拒绝时保留 401，不进入传输重试预算', async () => {
  let credentials = 0;
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    return url.pathname.endsWith('/local-credential')
      ? Response.json({ data: { token: `credential-${++credentials}` } })
      : new Response(new ReadableStream(), { headers: { 'Content-Type': 'application/x-ndjson' } });
  }, { preconnect: originalFetch.preconnect });
  const socketClass = globalThis.WebSocket;
  class RejectedAuthSocket extends RealtimeTestSocket {
    override send(raw: string): void {
      const command = JSON.parse(raw);
      if (command.type === 'auth') {
        this.commands.push(command);
        this.control({ type: 'error', status: 401, message: '401: invalid local token', request_id: `auth-${command.token}` });
      } else super.send(raw);
    }
  }
  globalThis.WebSocket = RejectedAuthSocket as unknown as typeof WebSocket;
  try {
    await expect(consumeRealtimeSubscription(49970, () => ({ path: '/events' }), { events: {} }))
      .rejects.toMatchObject({ status: 401, path: '/events' });
    expect(credentials).toBe(2);
    expect(RealtimeTestSocket.sockets).toHaveLength(2);
  } finally {
    globalThis.WebSocket = socketClass;
  }
});

test('同一 WS 中各订阅保留自己的响应头期限', async () => {
  backend(async () => {
    await new Promise(resolve => setTimeout(resolve, 25));
    return new Response(new ReadableStream(), { headers: { 'Content-Type': 'application/x-ndjson' } });
  });
  const url = 'ws://127.0.0.1:49957/api/gateway/realtime';
  const first = openRealtimeSubscription(url, 'token', { path: '/short' }, undefined, 10);
  const second = openRealtimeSubscription(url, 'token', { path: '/long' }, undefined, 100);
  await expect(first).rejects.toThrow('/short');
  const response = await second;
  expect(response.status).toBe(200);
  expect(RealtimeTestSocket.sockets).toHaveLength(1);
  await response.events.cancel();
});

test('六个订阅同时认证失败只刷新一次，不互相撤销新凭据连接', async () => {
  let credentials = 0, connected = 0;
  const ready = Promise.withResolvers<void>();
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
    return new URL(String(input)).pathname.endsWith('/local-credential')
      ? Response.json({ data: { token: `credential-${++credentials}` } })
      : new Response(new ReadableStream(), { headers: { 'Content-Type': 'application/x-ndjson' } });
  }, { preconnect: originalFetch.preconnect });
  const originalSocket = globalThis.WebSocket;
  class AuthSocket extends RealtimeTestSocket {
    override send(raw: string): void {
      const command = JSON.parse(raw);
      if (command.type === 'auth' && command.token === 'credential-1') {
        this.commands.push(command);
        this.control({ type: 'error', status: 401, message: '401: invalid local token', request_id: 'shared-auth-rejected' });
      } else super.send(raw);
    }
  }
  globalThis.WebSocket = AuthSocket as unknown as typeof WebSocket;
  const controllers = Array.from({ length: 6 }, () => new AbortController());
  const streams = controllers.map((controller, index) => consumeRealtimeSubscription(49959, () => ({ path: `/events/${index}` }), {
    signal: controller.signal, events: {}, onConnected: () => { if (++connected === 6) ready.resolve(); },
  }).catch(error => { ready.reject(error); throw error; }));
  const finished = Promise.all(streams);
  try {
    await ready.promise;
    expect(credentials).toBe(2);
    expect(RealtimeTestSocket.sockets).toHaveLength(2);
    expect(RealtimeTestSocket.sockets.filter(socket => socket.readyState === 1)).toHaveLength(1);
  } finally {
    for (const controller of controllers) controller.abort();
    try { await finished; } finally { globalThis.WebSocket = originalSocket; }
  }
});

test('响应开始后的订阅失败保留安全原因和自身关联，不中断共享连接的其它订阅', async () => {
  const streams = new Map<string, ReadableStreamDefaultController<Uint8Array>>();
  backend(url => new Response(new ReadableStream<Uint8Array>({ start(controller) { streams.set(url.pathname, controller); } }),
    { headers: { 'Content-Type': 'application/x-ndjson' } }));
  const controller = new AbortController(), received: string[] = [];
  const first = consumeRealtimeSubscription(49960, () => ({ path: '/failed-owner' }), { events: {} });
  const rejected = first.catch(error => error);
  const second = consumeRealtimeSubscription(49960, () => ({ path: '/healthy-owner' }), {
    signal: controller.signal, events: { changed: defineRealtimeEvent(value => value, value => received.push(String(value))) },
  });
  try {
    await until(() => streams.size === 2);
    const socket = RealtimeTestSocket.sockets[0]!;
    const identity = Number(socket.commands.find(command => command.path === '/failed-owner')!.subscription_id);
    socket.control({ type: 'error', subscription_id: identity, request_id: 'failed-request',
      message: '原owner拒绝操作', detail: { code: 'unknown_error', message: '原owner拒绝操作', details: { stage: 'realtime-subscription' } } });
    const error = await rejected;
    expect(error).toBeInstanceOf(HttpRequestError);
    expect(error).toMatchObject({ message: '原owner拒绝操作', path: '/failed-owner', requestId: 'failed-request',
      cause: { subscriptionId: identity, path: '/failed-owner', requestId: 'failed-request' } });
    expect(error.message).not.toContain('failed-request');
    expect(socket.readyState).toBe(1);
    streams.get('/healthy-owner')!.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "changed", id: null, data: "alive" }) + "\n"));
    await until(() => received.length === 1);
    expect(received).toEqual(['alive']);
  } finally { controller.abort(); await second; }
});

test('共享连接错误按各自订阅包装，不变异共享异常或交错目标路径', async () => {
  backend(() => new Response(new ReadableStream(), { headers: { 'Content-Type': 'application/x-ndjson' } }));
  const first = consumeRealtimeSubscription(49961, () => ({ path: '/owner-a' }), { events: {} }).catch(error => error);
  const second = consumeRealtimeSubscription(49961, () => ({ path: '/owner-b' }), { events: {} }).catch(error => error);
  await until(() => RealtimeTestSocket.sockets[0]?.commands.filter(command => command.type === 'subscribe').length === 2);
  RealtimeTestSocket.sockets[0]!.control({ type: 'error', status: 403, request_id: 'connection-request',
    message: '共享入口拒绝', detail: { code: 'access_denied', message: '共享入口拒绝' } });
  const [a, b] = await Promise.all([first, second]);
  expect(a).not.toBe(b);
  expect(a).toMatchObject({ path: '/owner-a', requestId: 'connection-request', cause: { path: '/owner-a' } });
  expect(b).toMatchObject({ path: '/owner-b', requestId: 'connection-request', cause: { path: '/owner-b' } });
  expect(a.cause).not.toBe(b.cause);
  expect(a.cause.cause).toBe(b.cause.cause);
  expect(a.cause.cause.path).toBeUndefined();
  expect(a.cause.cause.subscriptionId).toBeUndefined();
});


test('结构化事件按完整文本帧的 UTF8 字节确认，中文与换行不再经过 SSE', async () => {
  let source!: ReadableStreamDefaultController<Uint8Array>;
  backend(() => new Response(new ReadableStream<Uint8Array>({ start(controller) { source = controller; } }),
    { headers: { 'Content-Type': 'application/x-ndjson' } }));
  const controller = new AbortController(), values: unknown[] = [];
  const pending = consumeRealtimeSubscription(49963, () => ({ path: '/unicode' }), {
    signal: controller.signal, events: { changed: defineRealtimeEvent(value => value, value => values.push(value)) },
  });
  try {
    await until(() => source !== undefined);
    const socket = RealtimeTestSocket.sockets[0]!;
    const subscriptionId = Number(socket.commands.find(command => command.type === 'subscribe')!.subscription_id);
    const event = { type: 'event', event: 'changed', id: '23', data: { text: '中文\n下一行' } };
    source.enqueue(new TextEncoder().encode(JSON.stringify(event) + '\n'));
    await until(() => socket.commands.some(command => command.type === 'ack'));
    expect(values).toEqual([event.data]);
    const wire = JSON.stringify({ ...event, subscription_id: subscriptionId });
    expect(socket.commands.find(command => command.type === 'ack')!.consumed_bytes).toBe(new TextEncoder().encode(wire).byteLength);
    expect(new TextEncoder().encode(wire).byteLength).toBeGreaterThan(wire.length);
  } finally { controller.abort(); await pending; }
});

test('常驻源正常 EOF 后恢复自己的最新游标，兄弟订阅仍使用原连接', async () => {
  const paths: string[] = [], received: number[] = [];
  let attempts = 0, cursor = 0;
  backend(url => {
    paths.push(url.pathname + url.search);
    return new Response(new ReadableStream<Uint8Array>({ start(controller) {
      if (url.pathname !== '/recover') return;
      const current = ++attempts;
      controller.enqueue(new TextEncoder().encode(JSON.stringify({type:'event',event:'changed',id:String(current),data:current})+'\n'));
      if (current === 1) controller.close();
    } }), {headers:{'content-type':'application/x-ndjson'}});
  });
  const controller = new AbortController();
  const sibling = consumeRealtimeSubscription(49964, () => ({path:'/sibling'}), {signal:controller.signal,events:{}});
  const recovering = consumeRealtimeSubscription(49964, () => ({path:`/recover?after=${cursor}`}), {
    signal:controller.signal,events:{changed:defineRealtimeEvent(Number,value=>{
      cursor=value; received.push(value);
    })},
  });
  try {
    for (let i=0;i<150 && received.length<2;i++) await new Promise(resolve=>setTimeout(resolve,10));
    expect(received).toEqual([1,2]);
    expect(paths).toEqual(['/sibling','/recover?after=0','/recover?after=1']);
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
  } finally {controller.abort(); await Promise.all([sibling,recovering]);}
});

test.each(['invalid-event','invalid-headers','unknown-type','missing-type'])('单订阅 %s 协议错误不关闭兄弟订阅，且取消原 source', async failure => {
  const sources = new Map<string, ReadableStreamDefaultController<Uint8Array>>();
  const cancelled: string[] = [], received: unknown[] = [];
  backend(url=>new Response(new ReadableStream<Uint8Array>({start(controller){sources.set(url.pathname,controller);},
    cancel(){cancelled.push(url.pathname);}}),{headers:{'content-type':'application/x-ndjson'}}));
  const controller = new AbortController();
  const failed = consumeRealtimeSubscription(49965,()=>({path:'/broken'}),{events:{}}).catch(error=>error);
  const healthy = consumeRealtimeSubscription(49965,()=>({path:'/healthy'}),{signal:controller.signal,
    events:{changed:defineRealtimeEvent(data=>data,value=>received.push(value))}});
  try {
    await until(()=>sources.size===2);
    const socket=RealtimeTestSocket.sockets[0]!;
    const identity=Number(socket.commands.find(command=>command.path==='/broken')!.subscription_id);
    if(failure==='invalid-event') socket.control({type:'event',subscription_id:identity,event:'changed',id:42,data:{}});
    else if(failure==='invalid-headers') socket.control({type:'headers',subscription_id:identity,status:'bad',headers:{}});
    else if(failure==='unknown-type') socket.control({type:'unknown',subscription_id:identity});
    else socket.control({subscription_id:identity});
    expect(await failed).toBeInstanceOf(Error);
    expect(socket.readyState).toBe(1);
    await until(()=>cancelled.includes('/broken'));
    sources.get('/healthy')!.enqueue(new TextEncoder().encode('{"type":"event","event":"changed","data":"alive"}\n'));
    await until(()=>received.length===1);
    expect(received).toEqual(['alive']);
    expect(cancelled).not.toContain('/healthy');
  } finally {controller.abort();await healthy;}
});

test.each(['early-end', 'invalid-header-name'])('响应头前 %s 立即拒绝原请求，不挂住或关闭兄弟订阅', async failure => {
  backend((_url, init) => new Promise((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(init.signal?.reason), {once:true});
  }));
  const url = 'ws://127.0.0.1:49967/api/gateway/realtime';
  const failed = openRealtimeSubscription(url, 'token', {path:'/broken'}).catch(error => error);
  const controller = new AbortController();
  const healthy = openRealtimeSubscription(url, 'token', {path:'/healthy'}, controller.signal);
  try {
    await until(() => RealtimeTestSocket.sockets[0]?.commands.filter(command => command.type === 'subscribe').length === 2);
    const socket = RealtimeTestSocket.sockets[0]!;
    const identity = Number(socket.commands.find(command => command.path === '/broken')!.subscription_id);
    socket.control(failure === 'early-end' ? {type:'end',subscription_id:identity}
      : {type:'headers',subscription_id:identity,status:200,headers:{'bad\nname':'value'}});
    expect(await failed).toBeInstanceOf(Error);
    expect(socket.readyState).toBe(1);
    const healthyId = Number(socket.commands.find(command => command.path === '/healthy')!.subscription_id);
    socket.control({type:'headers',subscription_id:healthyId,status:200,headers:{}});
    expect((await healthy).ok).toBe(true);
  } finally {controller.abort();await healthy;}
});

test('每次都收到快照后立即 EOF 的源仍最多重试六次', async () => {
  jest.useFakeTimers();
  let snapshots=0, attempts=0;
  backend(()=>{attempts++;return new Response('{"type":"event","event":"changed","data":{}}\n',
    {headers:{'content-type':'application/x-ndjson'}});});
  const controller=new AbortController();
  const finished=consumeRealtimeSubscription(49966,()=>({path:'/short-lived'}),{signal:controller.signal,
    events:{changed:defineRealtimeEvent(data=>data,()=>{snapshots++;})}}).catch(error=>error);
  const flush=async()=>{for(let i=0;i<150;i++)await Promise.resolve();};
  try {
    await flush();
    for(const delay of [1000,2000,4000,8000,16000,30000]){jest.advanceTimersByTime(delay);await flush();}
    expect(await finished).toBeInstanceOf(RealtimeConnectionExhaustedError);
    expect(attempts).toBe(7);expect(snapshots).toBe(7);
    jest.advanceTimersByTime(300000);await flush();
    expect(attempts).toBe(7);
  } finally {controller.abort();jest.useRealTimers();await finished;}
});

test('503 耗尽共享预算后保留原 HTTP 请求归属和 request_id', async () => {
  jest.useFakeTimers();
  let attempts = 0, disconnected = 0;
  backend(() => {
    attempts += 1;
    return Response.json({ detail: '临时不可用' }, {
      status: 503,
      headers: { 'X-Request-ID': `request-503-${attempts}` },
    });
  });
  const finished = consumeRealtimeSubscription(49968, () => ({ path: '/temporary' }), {
    events: {},
    onDisconnected: () => { disconnected += 1; },
  }).catch((error: unknown) => error);
  await flushMicrotasks();
  for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000]) {
    jest.advanceTimersByTime(delay);
    await flushMicrotasks();
  }
  const failure = await finished;
  expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
  expect(failure).toMatchObject({
    cause: {
      path: '/temporary',
      cause: {
        status: 503,
        path: '/temporary',
        requestId: 'request-503-7',
      },
    },
  });
  expect(attempts).toBe(7);
  expect(disconnected).toBe(7);
});

test('500、403、协议与消费错误都只尝试一次', async () => {
  const cases = [
    { port: 49_680, label: '500', response: () => Response.json({ detail: 'owner failure' }, { status: 500 }) },
    { port: 49_681, label: '403', response: () => Response.json({ detail: 'owner denied' }, { status: 403 }) },
    { port: 49_682, label: '协议', response: () => new Response('{"type":"event","event":"unknown","data":{}}\n',
      { headers: { 'content-type': 'application/x-ndjson' } }) },
    { port: 49_683, label: '消费', response: () => new Response('{"type":"event","event":"changed","data":{}}\n',
      { headers: { 'content-type': 'application/x-ndjson' } }) },
  ];
  for (const item of cases) {
    let attempts = 0;
    backend(() => { attempts += 1; return item.response(); });
    const consumerFailure = new TypeError('Failed to fetch: 消费者处理失败');
    const events: Readonly<Record<string, RealtimeEventDefinition<unknown>>> = item.label === '消费'
      ? { changed: defineRealtimeEvent(data => data, () => { throw consumerFailure; }) }
      : {};
    const pending = consumeRealtimeSubscription(item.port, () => ({ path: `/${item.label}` }), { events });
    if (item.label === '消费') await expect(pending).rejects.toBe(consumerFailure);
    else await expect(pending).rejects.toBeInstanceOf(Error);
    expect(attempts).toBe(1);
  }
});

test('业务异常引用断线原因时，共享重试仍只交付原异常', async () => {
  jest.useFakeTimers();
  let attempts = 0;
  backend(() => {
    attempts += 1;
    return new Response('{"type":"event","event":"changed","data":{}}\n', {
      headers: { 'content-type': 'application/x-ndjson' },
    });
  });
  const controller = new AbortController();
  const failure = new Error('业务补读失败', { cause: new RealtimeDisconnectedError('其它订阅断开') });
  const finished = consumeRealtimeSubscription(49972, () => ({ path: '/owner-error' }), {
    signal: controller.signal,
    events: { changed: defineRealtimeEvent(data => data, () => { throw failure; }) },
  }).catch(error => error);
  try {
    await flushMicrotasks();
    jest.advanceTimersByTime(1000);
    await flushMicrotasks();
    expect(attempts).toBe(1);
    expect(await finished).toBe(failure);
  } finally {
    controller.abort();
    await finished;
  }
});

test('独立页面收到响应头后的 503 按共享预算重连，后续 500 保留原拒绝', async () => {
  jest.useFakeTimers();
  backend(() => new Response(new ReadableStream()));
  const controller = new AbortController();
  const url = 'ws://127.0.0.1:49973/api/gateway/realtime';
  const path = '/api/v1/resources/events';
  const sockets = RealtimeTestSocket.sockets;
  const finished = runWithRealtimeReconnect(async markEstablished => {
    const response = await openRealtimeSubscription(url, 'token', { path }, controller.signal);
    markEstablished();
    await consumeRealtimeEvents(response, { signal: controller.signal, events: {} });
  }, controller.signal).catch(error => error);
  const reject = (socket: RealtimeTestSocket, status: number) => {
    const subscription = socket.commands.find(command => command.type === 'subscribe')!;
    socket.event(Number(subscription.subscription_id), { type: 'error', status, request_id: `owner-${status}` });
  };
  try {
    await flushMicrotasks();
    reject(sockets[0]!, 503);
    await flushMicrotasks();
    jest.advanceTimersByTime(1000);
    await flushMicrotasks();
    expect(sockets).toHaveLength(2);
    reject(sockets[1]!, 500);
    await flushMicrotasks();
    jest.advanceTimersByTime(2000);
    await flushMicrotasks();
    expect(sockets).toHaveLength(2);
    expect(await finished).toBeInstanceOf(RealtimeTransportError);
    expect(await finished).toMatchObject({ status: 500, path, requestId: 'owner-500' });
  } finally {
    controller.abort();
    await finished;
  }
});

test('请求工厂失败保留原错误，且未发起凭据读取或订阅', async () => {
  let credentials = 0;
  globalThis.fetch = Object.assign(async () => {
    credentials += 1;
    return Response.json({ data: { token: 'unused' } });
  }, { preconnect: originalFetch.preconnect });
  const failure = new TypeError('Failed to fetch: 无法构造请求');
  await expect(consumeRealtimeSubscription(49_684, () => { throw failure; }, { events: {} })).rejects.toBe(failure);
  expect(credentials).toBe(0);
  expect(RealtimeTestSocket.sockets).toHaveLength(0);
});

test('退避期间取消一项不会再次请求，兄弟订阅继续消费原连接', async () => {
  jest.useFakeTimers();
  let failedAttempts = 0;
  let siblingSource!: ReadableStreamDefaultController<Uint8Array>;
  backend(url => {
    if (url.pathname === '/cancel-during-backoff') {
      failedAttempts += 1;
      return Response.json({ detail: '临时不可用' }, { status: 503 });
    }
    return new Response(new ReadableStream<Uint8Array>({
      start(controller) { siblingSource = controller; },
    }), { headers: { 'content-type': 'application/x-ndjson' } });
  });
  const cancelled = new AbortController();
  const siblingController = new AbortController();
  const received: string[] = [];
  const sibling = consumeRealtimeSubscription(49969, () => ({ path: '/sibling-alive' }), {
    signal: siblingController.signal,
    events: { changed: defineRealtimeEvent(String, value => received.push(value)) },
  });
  const failing = consumeRealtimeSubscription(49969, () => ({ path: '/cancel-during-backoff' }), {
    signal: cancelled.signal,
    events: {},
  });
  try {
    await flushMicrotasks();
    expect(failedAttempts).toBe(1);
    cancelled.abort();
    await failing;
    siblingSource.enqueue(new TextEncoder().encode('{"type":"event","event":"changed","data":"alive"}\n'));
    await flushMicrotasks();
    expect(received).toEqual(['alive']);
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
    expect(RealtimeTestSocket.sockets[0]!.readyState).toBe(1);
    jest.advanceTimersByTime(300_000);
    await flushMicrotasks();
    expect(failedAttempts).toBe(1);
  } finally {
    siblingController.abort();
    await sibling;
  }
});

test('浏览器重新上线立即唤醒原实时订阅', async () => {
  jest.useFakeTimers();
  let attempts = 0;
  const finished = runWithRealtimeReconnect(async () => {
    if (++attempts === 1) throw new RealtimeDisconnectedError('连接断开');
  });

  await flushMicrotasks();
  expect(attempts).toBe(1);
  globalThis.dispatchEvent(new Event('online'));
  await flushMicrotasks();
  expect(attempts).toBe(2);
  await finished;
});

test('稳定窗口从订阅建立后计时，响应头前等待不能重置预算', async () => {
  jest.useFakeTimers();
  const controller = new AbortController();
  let attempts = 0;
  let outcome: unknown;
  const finished = runWithRealtimeReconnect(async (markEstablished) => {
    attempts += 1;
    await new Promise(resolve => setTimeout(resolve, 31_000));
    markEstablished();
    throw new RealtimeDisconnectedError('建立后立即断开', { path: '/late-headers' });
  }, controller.signal).catch((error: unknown) => { outcome = error; });
  await flushMicrotasks();
  for (const [attempt, delay] of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000, undefined].entries()) {
    await flushMicrotasks();
    jest.advanceTimersByTime(31_000);
    await flushMicrotasks();
    if (attempt < 6) {
      jest.advanceTimersByTime(delay!);
      await flushMicrotasks();
    }
  }
  expect(attempts).toBe(7);
  expect(outcome).toBeInstanceOf(RealtimeConnectionExhaustedError);
  controller.abort();
  await finished;
});

test("百条观察共用一次退避，十一条取消，八十九条有界恢复", async () => {
  jest.useFakeTimers();
  const controllers = Array.from({ length: 100 }, () => new AbortController());
  let active = 0, peak = 0;
  const sent: string[] = [];
  backend(async url => {
    sent.push(url.pathname);
    peak = Math.max(peak, ++active);
    await Promise.resolve();
    active--;
    return new Response(new ReadableStream());
  });
  const work = controllers.map((controller, i) => consumeRealtimeSubscription(49233, () => ({
    path: "/watch/" + i,
  }), { signal: controller.signal, events: {}, retryLimit: 0 }));
  try {
    await flushMicrotasks(1000);
    expect(sent).toHaveLength(100);
    sent.length = 0;
    RealtimeTestSocket.sockets[0]!.close();
    await flushMicrotasks();
    controllers.slice(0, 11).forEach(controller => controller.abort());
    jest.advanceTimersByTime(999);
    await flushMicrotasks();
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
    jest.advanceTimersByTime(1);
    await flushMicrotasks(1000);
    expect(RealtimeTestSocket.sockets).toHaveLength(2);
    expect(sent).toEqual(controllers.slice(11).map((_, index) => "/watch/" + (index + 11)));
    expect(peak).toBe(8);
  } finally {
    controllers.forEach(controller => controller.abort());
    await Promise.all(work);
  }
  expect(RealtimeTestSocket.sockets.at(-1)?.readyState).toBe(3);
});

test.each([0, 2])("单项预算 %i 仅在实际重试时扣次", async retryLimit => {
  jest.useFakeTimers();
  let sends = 0;
  backend(() => { sends++; return new Response(null, { status: 503 }); });
  const result = consumeRealtimeSubscription(49234, () => ({ path: "/busy" }),
    { events: {}, retryLimit }).catch(error => error);
  await flushMicrotasks();
  for (let i = 0; i < retryLimit; i++) {
    jest.advanceTimersByTime(1000 * 2 ** i);
    await flushMicrotasks();
  }
  expect(await result).toBeInstanceOf(RealtimeConnectionExhaustedError);
  expect(sends).toBe(1 + retryLimit);
});

test("无效重试或空闲参数在请求工厂之前拒绝", async () => {
  for (const options of [{ retryLimit: 7 }, { retryLimit: -1 }, { retryLimit: 0.5 },
    { idleTimeoutMs: NaN }, { idleTimeoutMs: 0 }, { idleTimeoutMs: Infinity }]) {
    await expect(consumeRealtimeSubscription(49235, () => { throw new Error("不应发起请求"); },
      { events: {}, ...options })).rejects.toBeInstanceOf(RangeError);
  }
  expect(RealtimeTestSocket.sockets).toHaveLength(0);
});

test('文件传输在完整页结束后才回放，页中更新按最新修订合并，页外事件仍独立交付', async () => {
  const { observeWorkspaceFileTransfers } = await import('../workspaceFileTransfers');
  const workspace = gatewayWorkspaceKey({ gatewayId: 'entry', workspaceId: 'workspace' });
  let output!: ReadableStreamDefaultController<Uint8Array>;
  let starts = 0, stops = 0;
  backend(() => new Response(new ReadableStream<Uint8Array>({
    start(controller) { starts++; output = controller; }, cancel() { stops++; },
  }), { headers: { 'Content-Type': 'application/x-ndjson' } }));
  const send = (event: string, data: unknown) => output.enqueue(new TextEncoder().encode(
    JSON.stringify({ type: 'event', event, data, id: null }) + '\n'));
  const record = (id: string, seq: number, revision: number) =>
    ({ receipt: { operation_id: id, queue_seq: seq, receipt_revision: revision }, files: [] });
  const seen: number[][] = [[], [], []], outside: string[] = [], failures: unknown[] = [];
  const subscribe = (index: number) => observeWorkspaceFileTransfers(49319, workspace, {
    update(items) { seen[index].push(items[0].receipt.receipt_revision); },
    outsidePage(item) { outside.push(item.receipt.operation_id); },
    error(error) { failures.push(error); },
  });
  const release = [subscribe(0)];
  try {
    await until(() => !!output);
    send('snapshot_begin', null);
    send('snapshot_item', record('a', 10, 1));
    send('transfer', record('a', 10, 3));
    send('transfer', record('a', 10, 2));
    send('transfer', record('older', 2, 1));
    await flushMicrotasks();
    release.push(subscribe(1));
    expect(seen).toEqual([[], [], []]);
    send('snapshot_end', { before: 10 });
    await until(() => outside.length === 2);
    release.push(subscribe(2));
    expect(starts).toBe(1);
    expect(seen).toEqual([[3], [3], [3]]);
    expect(outside).toEqual(['older', 'older']);
    expect(failures).toEqual([]);
  } finally { release.forEach(close => close()); }
  await until(() => stops === 1);
});

test('调试摘要分屏共享，断线撤销旧暂停，恢复与重开仅等完整首帧，最后视图释放', async () => {
  const { observeNodeDebugSummary } = await import('../nodeDebug');
  const streams: ReadableStreamDefaultController<Uint8Array>[] = [], requests: string[] = [];
  backend(url => {
    requests.push(url.pathname + url.search);
    return new Response(new ReadableStream<Uint8Array>({ start(stream) { streams.push(stream); } }),
      { headers: { 'Content-Type': 'application/x-ndjson' } });
  });
  const workspace = gatewayWorkspaceKey({ gatewayId: 'gateway', workspaceId: 'workspace' });
  const owner = { session_id: 'session', thread_id: '1'.repeat(32) };
  const open = () => {
    const controller = new AbortController(), values: (string | undefined)[] = [];
    const done = observeNodeDebugSummary(49969, workspace, owner.session_id, owner.thread_id, controller.signal,
      value => values.push(value?.run_id ?? value?.status));
    return { values, close() { controller.abort(); return done; } };
  };
  const send = (run?: string) => streams.at(-1)!.enqueue(new TextEncoder().encode(JSON.stringify({
    type: 'event', event: 'state', id: null, data: run ? { ...owner, run_id: run, status: 'paused',
      paused_path: run + '.py', paused_line: 2 } : { ...owner, status: 'idle' },
  }) + '\n'));
  jest.useFakeTimers();
  const first = open();
  await flushMicrotasks();
  send('A');
  await flushMicrotasks();
  const second = open();
  expect(second.values).toEqual(['A']);
  expect(streams).toHaveLength(1);
  RealtimeTestSocket.sockets[0]!.close();
  await flushMicrotasks();
  expect(first.values).toEqual(['A', undefined]);
  expect(second.values).toEqual(first.values);
  await first.close();
  jest.advanceTimersByTime(1000);
  await flushMicrotasks();
  expect(streams).toHaveLength(2);
  const split = open();
  expect(split.values).toEqual([undefined]);
  send('B');
  await flushMicrotasks();
  expect(split.values).toEqual([undefined, 'B']);
  expect(second.values).toEqual(['A', undefined, 'B']);
  await second.close();
  send();
  await flushMicrotasks();
  expect(split.values.at(-1)).toBe('idle');
  await split.close();
  await flushMicrotasks();
  expect(RealtimeTestSocket.sockets.at(-1)?.readyState).toBe(3);
  const reopened = open();
  await flushMicrotasks();
  expect(reopened.values).toEqual([]);
  expect(requests).toEqual(Array(3).fill('/api/v1/debug/node/summary-events?' + new URLSearchParams(owner)));
  await reopened.close();
});

test('握手饱和后目录优先，过期释放名额，撤权和再次断线不发送旧队列', async () => {
  jest.useFakeTimers();
  const url = 'ws://127.0.0.1:49401/api/gateway/realtime';
  const lifetime = new AbortController();
  const paths: string[] = [];
  const blocked = new Map<string, () => void>();
  backend((url, init) => {
    paths.push(url.pathname);
    if (!url.pathname.startsWith('/slow/')) return new Response(new ReadableStream());
    return new Promise((resolve, reject) => {
      blocked.set(url.pathname, () => resolve(new Response(new ReadableStream())));
      init?.signal?.addEventListener('abort', () => reject(init.signal?.reason), { once: true });
    });
  });
  const open = (path: string, timeout = 2000, check?: () => void) =>
    openRealtimeSubscription(url, 'token', { path }, lifetime.signal, timeout, check).catch(error => error);
  const directory = '/api/gateway/management/gateways/events';
  const work = Array.from({ length: 8 }, (_, index) => open('/slow/' + index, index ? 2000 : 100));
  try {
    await flushMicrotasks();
    expect(paths).toHaveLength(8);
    let revoked = false;
    const queued = open('/revoked', 2000, () => { if (revoked) throw new Error('目标已撤权'); });
    const next = open('/slow/next');
    const priority = open(directory);
    revoked = true;
    jest.advanceTimersByTime(100);
    await flushMicrotasks();
    expect(await work[0]).toBeInstanceOf(RealtimeDisconnectedError);
    expect((await priority).ok).toBe(true);
    expect((await queued).message).toBe('目标已撤权');
    expect(paths.slice(8)).toEqual([directory, '/slow/next']);
    const late = open('/late');
    RealtimeTestSocket.sockets[0]!.close();
    await flushMicrotasks();
    blocked.forEach(finish => finish());
    await flushMicrotasks();
    expect(await late).toBeInstanceOf(RealtimeDisconnectedError);
    expect(await next).toBeInstanceOf(RealtimeDisconnectedError);
    expect(paths).toHaveLength(10);
  } finally {
    lifetime.abort();
    await Promise.all(work);
  }
});

test('出队时原连接断开，观察让出名额，取消、撤权和同 ID 重建均不迟发', async () => {
  const port = 49403, lifetime = new AbortController(), cancelled = new AbortController();
  const mirror = observeConnectionDirectory(port, () => {}, lifetime.signal);
  const publish = (sequence: number, status: string, replace = false) => mirror.publish({
    instance_id: 'entry', sequence, revision: 1, local_gateway_id: 'local',
    items: ['original', 'alternate', 'revoked', 'replaced'].map(id => ({
      gateway_id: 'target', gateway_connection_id: id, connection_kind: 'remote_gateway', name: id,
      generation: replace ? 2 : 1, registration_id: id === 'replaced' && replace ? 'new' : id,
      status: id === 'alternate' ? 'connected' : id === 'revoked' && replace ? 'blocked' : status,
      attempt: 0, actions: [],
    })),
  });
  publish(1, 'connected');
  const gates = Array.from({ length: 8 }, () => Promise.withResolvers<void>());
  const sent: string[] = [];
  backend(async (url, init) => {
    const route = new Headers(init?.headers).get('X-Backyard-Gateway-Connection-Id');
    if (route) sent.push(url.pathname + ':' + route);
    else await gates[Number(url.pathname.slice(1))].promise;
    return new Response(new ReadableStream());
  });
  const observe = (path: string, route?: string, signal = lifetime.signal) =>
    consumeRealtimeSubscription(port, () => ({ path, headers: route ? workspaceHeader({
      gateway_id: 'target', gateway_connection_id: route, workspace_id: 'workspace',
    }) : undefined }), { signal, events: {}, retryLimit: 0 }).catch(error => error);
  const work = gates.map((_, index) => observe('/' + index));
  try {
    await flushMicrotasks();
    const socket = RealtimeTestSocket.sockets[0]!;
    expect(socket.commands.filter(frame => frame.type === 'subscribe')).toHaveLength(8);
    const revoked = observe('/revoked', 'revoked'), replaced = observe('/replaced', 'replaced');
    work.push(revoked, replaced, observe('/cancel', 'original', cancelled.signal),
      observe('/resume', 'original'), observe('/ready', 'alternate'));
    publish(2, 'reconnecting');
    gates[0].resolve();
    await flushMicrotasks();
    expect(sent).toEqual(['/ready:alternate']);
    cancelled.abort();
    publish(3, 'connected', true);
    publish(4, 'reconnecting', true);
    await flushMicrotasks();
    expect(sent).toEqual(['/ready:alternate']);
    expect(await revoked).toBeInstanceOf(Error);
    expect(await replaced).toBeInstanceOf(Error);
    expect(socket.commands.some(frame => frame.type === 'unsubscribe')).toBe(false);
    publish(5, 'connected', true);
    await flushMicrotasks();
    expect(sent).toEqual(['/ready:alternate', '/resume:original']);
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
  } finally {
    lifetime.abort();
    gates.forEach(gate => gate.resolve());
    await Promise.all(work);
  }
});

test('入口重启后同一本机的只读观察继续，原操作与更换本机身份的观察仍失效', async () => {
  const port = 49409, lifetime = new AbortController();
  const mirror = observeConnectionDirectory(port, () => {}, lifetime.signal);
  const publish = (instance: string, gateway: string) => mirror.publish({
    instance_id: instance, sequence: 1, revision: 1, local_gateway_id: gateway,
    items: [{ gateway_id: gateway, name: '本地', connection_kind: 'local', status: 'connected',
      generation: 0, attempt: 0, actions: [] }],
  });
  publish('before', 'local');
  const invalidated: string[] = [];
  const target = { gateway_id: 'local' };
  onConnectionInvalidated(port, target, () => invalidated.push('read'), { read: true });
  onConnectionInvalidated(port, target, () => invalidated.push('write'));
  try {
    mirror.interrupt();
    publish('after', 'local');
    expect(invalidated).toEqual(['write']);
    publish('other', 'replacement');
    expect(invalidated).toEqual(['write', 'read']);
  } finally {
    lifetime.abort();
  }
});

test('管理目录结束只保留已确认的本机只读订阅，显式撤权仍立即终止', () => {
  const port = 49416, first = new AbortController(), second = new AbortController();
  const snapshot: GatewayManagementDirectoryDTO = {
    instance_id: 'entry', sequence: 1, revision: 1, local_gateway_id: 'local',
    items: [{ gateway_id: 'local', name: '本地', connection_kind: 'local', status: 'connected',
      generation: 0, attempt: 0, actions: [] },
    { gateway_id: 'remote', name: '远端', connection_kind: 'remote_gateway', gateway_connection_id: 'route',
      generation: 1, status: 'connected', attempt: 0, actions: [] }],
  };
  observeConnectionDirectory(port, () => {}, first.signal).publish(snapshot);
  const invalidated: string[] = [];
  const local = { gateway_id: 'local' };
  onConnectionInvalidated(port, local, () => invalidated.push('read'), { read: true });
  onConnectionInvalidated(port, local, () => invalidated.push('write'));
  onConnectionInvalidated(port, { gateway_id: 'remote', gateway_connection_id: 'route' },
    () => invalidated.push('remote'), { read: true });
  try {
    first.abort();
    expect(invalidated).toEqual(['write', 'remote']);
    const reopened = observeConnectionDirectory(port, () => {}, second.signal);
    reopened.publish(snapshot);
    expect(invalidated).toEqual(['write', 'remote']);
    reopened.invalidate();
    expect(invalidated).toEqual(['write', 'remote', 'read']);
  } finally {
    second.abort();
  }
});

test('已握手的独立订阅在原连接登记被替换时立即结束，不向同名新登记续订', async () => {
  const port = 49419, lifetime = new AbortController(), reader = new AbortController();
  const target = { gateway_id: 'target', gateway_connection_id: 'selected', workspace_id: 'workspace' };
  const mirror = observeConnectionDirectory(port, () => {}, lifetime.signal);
  const publish = (sequence: number, registration_id: string) => mirror.publish({
    instance_id: 'entry', sequence, revision: sequence, local_gateway_id: 'local',
    items: [{ ...target, registration_id, connection_kind: 'remote_gateway', name: 'selected',
      status: 'connected', generation: sequence, attempt: 0, actions: [] }],
  });
  let opened = 0;
  backend(() => new Response(new ReadableStream()));
  publish(1, 'original');
  const result = consumeRealtimeSubscription(port, () => ({ path: '/events', headers: workspaceHeader(target) }),
    { signal: reader.signal, events: {}, onConnected: () => { opened++; } }).catch(error => error);
  try {
    await until(() => opened === 1);
    publish(2, 'original');
    await flushMicrotasks();
    publish(3, 'replacement');
    await flushMicrotasks();
    expect(await Promise.race([result, Promise.resolve(null)])).toBeInstanceOf(Error);
    expect((await result).message).toContain('目标或授权已变化');
    expect(opened).toBe(1);
  } finally {
    reader.abort();
    lifetime.abort();
    await result;
    invalidateGatewayToken(port);
  }
});

test('共享观察取凭据时断线，同一登记的隧道恢复只发送一次', async () => {
  const port = 49404, lifetime = new AbortController(), credential = Promise.withResolvers<Response>();
  const view = new AbortController();
  const target = { gateway_id: 'target', gateway_connection_id: 'selected', workspace_id: 'workspace' };
  const mirror = observeConnectionDirectory(port, () => {}, lifetime.signal);
  const publish = (sequence: number, status: string, generation: number) => mirror.publish({
    instance_id: 'entry', sequence, revision: 1, local_gateway_id: 'local',
    items: [{ ...target, registration_id: 'same', connection_kind: 'remote_gateway', name: 'selected',
      status, generation, attempt: 0, actions: [] }],
  });
  let credentials = 0;
  const sent: string[] = [];
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/local-credential')) { credentials++; return credential.promise; }
    sent.push(new Headers(init?.headers).get('X-Backyard-Gateway-Connection-Id')!);
    return new Response(new ReadableStream());
  }, { preconnect: originalFetch.preconnect });
  publish(1, 'connected', 1);
  const result = sharedRealtimeSnapshot()(port, target, 'scope', view.signal, () => {},
    { path: '/events', headers: workspaceHeader(target) }, () => ({}));
  try {
    expect(credentials).toBe(1);
    publish(2, 'reconnecting', 1);
    credential.resolve(Response.json({ data: { token: 'token' } }));
    await flushMicrotasks();
    expect(RealtimeTestSocket.sockets[0]?.commands.map(command => command.type)).toEqual(['auth']);
    publish(3, 'connected', 2);
    await flushMicrotasks();
    expect(sent).toEqual(['selected']);
    expect(credentials).toBe(1);
  } finally {
    view.abort();
    lifetime.abort();
    await result;
    invalidateGatewayToken(port);
  }
});

test('Thread 提醒 POST 观察沿同一启动期限、连接和 ID 范围补发一次', async () => {
  const lifetime = new AbortController(), ready = Promise.withResolvers<void>();
  const target = { gateway_id: 'target', gateway_connection_id: 'chosen', workspace_id: 'workspace' };
  const owner = { port: 0, workspaceKey: workspaceRequestKey(target), sessionId: 'session', threadId: 'thread' };
  const ids = ['activity:stream:first', 'activity:stream:second'];
  const waits: number[] = [], requests: unknown[] = [], received: number[] = [], failures: unknown[] = [];
  const release = installWorkspaceStartupWait(async (selected, _signal, deadline, rejected) => {
    expect(selected).toEqual(target);
    waits.push(deadline);
    if (rejected) {
      expect(rejected.cursor).toBe('entry:1');
      await ready.promise;
    }
  });
  backend((url, init) => {
    requests.push([url.pathname, init?.method, new Headers(init?.headers).get('X-Backyard-Gateway-Connection-Id'), JSON.parse(String(init?.body))]);
    if (requests.length === 1) return Response.json({ detail: {
      code: 'workspace_starting', gateway_id: target.gateway_id, workspace_id: target.workspace_id, directory_cursor: 'entry:1',
    } }, { status: 503, headers: { 'X-Request-ID': 'starting', 'X-Backyard-Error-Context': JSON.stringify({
      source: { component: 'gateway', gateway_id: target.gateway_id }, stage: 'http_request',
    }) } });
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode(JSON.stringify({ type: 'event', event: 'notice_state', data: {
        session_id: owner.sessionId, thread_id: owner.threadId, covered_ids: ids, acknowledged_ids: [], rejected_ids: [], revision: 1,
      } }) + '\n'));
    } }));
  });
  const result = watchThreadNoticeState(owner, ids, lifetime.signal, state => received.push(state.revision), error => failures.push(error));
  try {
    await flushMicrotasks();
    expect(waits).toHaveLength(2);
    expect(waits[1]).toBe(waits[0]);
    expect(requests).toHaveLength(1);
    ready.resolve();
    await flushMicrotasks();
    expect(requests).toEqual(Array(2).fill(['/api/v1/sessions/session/threads/thread/status-notices/events', 'POST', 'chosen', { notice_ids: ids }]));
    expect(received).toEqual([1]);
    expect(failures).toEqual([]);
  } finally {
    ready.resolve();
    lifetime.abort();
    release();
    await result;
    invalidateGatewayToken(0);
  }
});

test('已重试五次时父连接断开，待办只在重连实发时扣最后一次，健康观察继续', async () => {
  jest.useFakeTimers();
  const lifetime = new AbortController();
  const requests: string[] = [];
  backend(url => {
    requests.push(url.pathname);
    return url.pathname === '/busy' ? new Response(null, { status: 503 }) : new Response(new ReadableStream());
  });
  const observe = (path: string) => consumeRealtimeSubscription(49402, () => ({ path }),
    { events: {}, signal: lifetime.signal });
  const healthy = observe('/healthy');
  let failure: unknown;
  const busy = observe('/busy').catch(error => { failure = error; });
  try {
    await flushMicrotasks();
    for (const delay of [1000, 2000, 4000, 8000, 16000]) {
      jest.advanceTimersByTime(delay);
      await flushMicrotasks();
    }
    expect(requests.filter(path => path === '/busy')).toHaveLength(6);
    RealtimeTestSocket.sockets[0]!.close();
    await flushMicrotasks();
    jest.advanceTimersByTime(999);
    await flushMicrotasks();
    expect(RealtimeTestSocket.sockets).toHaveLength(1);
    expect(failure).toBeUndefined();
    jest.advanceTimersByTime(1);
    await flushMicrotasks();
    expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
    jest.advanceTimersByTime(30_000);
    await flushMicrotasks();
    expect(requests.filter(path => path === '/busy')).toHaveLength(7);
    expect(requests.filter(path => path === '/healthy')).toHaveLength(2);
    expect(RealtimeTestSocket.sockets).toHaveLength(2);
    expect(RealtimeTestSocket.sockets[1]!.readyState).toBe(1);
  } finally {
    lifetime.abort();
    await Promise.all([healthy, busy]);
  }
  expect(RealtimeTestSocket.sockets.at(-1)?.readyState).toBe(3);
});

test("会话两个 Thread 共用一份清单，精确移除消失项，未知范围合并，底部观察独立退出", async () => {
  const workspace = gatewayWorkspaceKey({ gatewayId: "gateway-test", workspaceId: "00000000-0000-4000-8000-000000000001" });
  const subscriptions: string[] = [], releases: string[] = [], reads: string[][] = [];
  let session!: ReadableStreamDefaultController<Uint8Array>;
  const frame = (ids: string[] | null) => new TextEncoder().encode(JSON.stringify({
    type: "event", event: "resources_changed", id: null, data: { resource_ids: ids },
  }) + "\n");
  const hold = Promise.withResolvers<void>();
  backend(async url => {
    if (url.pathname.endsWith("/events")) {
      subscriptions.push(url.pathname);
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          if (url.pathname.includes("/sessions/")) session = controller;
          controller.enqueue(frame(null));
        },
        cancel() { releases.push(url.pathname); },
      }), { headers: { "Content-Type": "application/x-ndjson" } });
    }
    if (url.pathname.endsWith("/control")) return Response.json({ request_id: "deleted", data: { status: "deleted" } });
    const ids = url.searchParams.getAll("resource_id");
    reads.push(ids);
    if (ids.length) await hold.promise;
    const items = (ids.length ? [] : reads.length === 1 ? ["a", "b"] : reads.length === 3 ? ["c"] : ["d"]).map(resource_id => ({
      resource_id, kind: "terminal", created_at: "2026-12-26",
    }));
    return Response.json({ request_id: "session-list", data: { session_id: "s", items } });
  });
  const a = new AbortController(), b = new AbortController(), bottom = new AbortController();
  const first: string[][] = [], second: string[][] = [];
  const open = (view: AbortController, lists: string[][]) =>
    observeSessionResources(49941, workspace, "s", view.signal, read => {
      void read.then(result => lists.push(result.items.map(item => item.resource_id)));
    });
  const tasks = [open(a, first), observeWorkspaceResources(49941, workspace, () => {}, bottom.signal)];
  try {
    await until(() => first.length === 1 && subscriptions.length === 2);
    tasks.push(open(b, second));
    await until(() => second.length === 1);
    expect(reads).toEqual([[]]);
    expect(subscriptions.sort()).toEqual(["/api/v1/resources/events", "/api/v1/sessions/s/resources/events"]);
    session.enqueue(frame(["a"]));
    await until(() => reads.length === 2);
    session.enqueue(frame(["b"]));
    session.enqueue(frame(null));
    session.enqueue(frame(["c"]));
    await flushMicrotasks();
    a.abort();
    await tasks[0];
    expect(releases).toEqual([]);
    hold.resolve();
    await until(() => second.length === 3);
    expect(second).toEqual([["a", "b"], ["b"], ["c"]]);
    expect(reads).toEqual([[], ["a"], []]);
    await controlSessionResource(49941, "s", "terminal", "c", "delete", workspace);
    session.enqueue(frame(["other"]));
    await until(() => second.length === 4);
    expect(reads.at(-1)).toEqual([]);
    expect(second.at(-1)).toEqual(["d"]);
    await getSessionResources(49941, "s", workspace);
    session.enqueue(frame(["other"]));
    await until(() => second.length === 5);
    expect(reads.at(-1)).toEqual(["other"]);
    expect(second.at(-1)).toEqual(["d"]);
    b.abort();
    await until(() => releases.length === 1);
    expect(releases[0]).toBe("/api/v1/sessions/s/resources/events");
  } finally {
    hold.resolve();
    a.abort(); b.abort(); bottom.abort();
    await Promise.all(tasks);
  }
  await until(() => releases.length === 2);
});

test("断线后立即补读新清单，上一代迟到结果不回放", async () => {
  const workspace = gatewayWorkspaceKey({ gatewayId: "gateway-test", workspaceId: "00000000-0000-4000-8000-000000000001" });
  const hold = Promise.withResolvers<void>();
  let reads = 0;
  backend(async url => {
    if (url.pathname.endsWith("/events")) {
      return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode(JSON.stringify({
          type: "event", event: "resources_changed", id: null, data: { resource_ids: null },
        }) + "\n"));
      } }), { headers: { "Content-Type": "application/x-ndjson" } });
    }
    const number = ++reads;
    if (number === 1) await hold.promise;
    return Response.json({ request_id: "list", data: { session_id: "s", items: [{ resource_id: String(number) }] } });
  });
  const view = new AbortController(), seen: string[] = [];
  const open = () => observeSessionResources(49941, workspace, "s", view.signal, (read, signal) => {
    void read.then(list => seen.push(list.items[0]!.resource_id), () => seen.push(signal.aborted ? "取消" : "失败"));
  });
  const tasks = [open()];
  try {
    await until(() => reads === 1);
    RealtimeTestSocket.sockets[0]!.close();
    await new Promise(resolve => setTimeout(resolve, 1050));
    await until(() => seen.includes("2"));
    hold.resolve();
    await until(() => seen.includes("取消"));
    tasks.push(open());
    await until(() => seen.length === 3);
    expect(seen.sort()).toEqual(["2", "2", "取消"]);
    expect(reads).toBe(2);
  } finally {
    view.abort();
    hold.resolve();
    await Promise.all(tasks);
  }
});


test('用户数据目录只观察被配置端，同一路由共享状态且拒绝错属快照', async () => {
  const gateway = "gateway_00000000000070008000000000000001";
  const other = "gateway_00000000000070008000000000000002";
  const target = { gateway_id: gateway, gateway_connection_id: "to-A" };
  const disabled = { enabled: false, state: "disabled", readable: false, writable: false, reason: null };
  const data = { directory: { local_gateway_id: gateway, items: [], instance_id: "a", sequence: 1, revision: 0 },
    source: { gateway_id: other, connection_id: "to-B" }, memory: disabled, skills: disabled, instructions: disabled };
  const requests: URL[] = [];
  let stream: ReadableStreamDefaultController<Uint8Array> | undefined;
  backend(url => {
    requests.push(url);
    return new Response(new ReadableStream<Uint8Array>({ start(controller) { stream = controller; } }),
      { headers: { "Content-Type": "application/x-ndjson" } });
  });
  const emit = () => stream!.enqueue(new TextEncoder().encode(JSON.stringify({ type: 'event', event: 'snapshot', id: null, data }) + '\n'));
  const first = new AbortController(), second = new AbortController();
  const seen: string[] = [];
  const a = watchGatewayUserDataStatus(49942, target, first.signal, value => seen.push(value.source!.gateway_id!));
  await until(() => !!stream);
  emit();
  await until(() => seen.length === 1);
  const b = watchGatewayUserDataStatus(49942, target, second.signal, value => seen.push(value.memory!.state));
  expect(seen).toEqual([other, 'disabled']);
  expect(requests.map(url => url.pathname + url.search)).toEqual(['/api/gateway/config/user-data/events?gateway_connection_id=to-A']);
  const command = RealtimeTestSocket.sockets[0]!.commands.find(entry => entry.type === 'subscribe')!;
  const forwarded = new Headers(command.headers as Record<string, string>);
  expect(forwarded.get("X-Backyard-Target-Gateway-Id")).toBe(gateway);
  expect(Number(forwarded.get("X-Backyard-Gateway-Read-Deadline"))).toBeGreaterThan(Date.now() / 1000);
  first.abort();
  await a;
  data.directory.local_gateway_id = other;
  emit();
  await expect(b).rejects.toThrow(gateway);
  expect(seen).toEqual([other, 'disabled']);
});

test('入口确认等待后归还握手名额，恢复按原订阅身份重新准入', async () => {
  const url = 'ws://127.0.0.1:49403/api/gateway/realtime';
  const lifetime = new AbortController();
  const first = new AbortController();
  const paths: string[] = [];
  backend((url, init) => {
    paths.push(url.pathname);
    if (!url.pathname.startsWith('/slow/')) return new Response(new ReadableStream());
    return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)));
  });
  const open = (path: string, signal = lifetime.signal) =>
    openRealtimeSubscription(url, 'token', { path }, signal, 3000).catch(error => error);
  const work = Array.from({ length: 8 }, (_, i) => open('/slow/' + i, i ? lifetime.signal : first.signal));
  try {
    await flushMicrotasks();
    const socket = RealtimeTestSocket.sockets.at(-1)!;
    const ids = socket.commands.filter(c => c.type === 'subscribe').map(c => c.subscription_id as number);
    expect(ids).toHaveLength(8);
    const other = ['/api/gateway/workspaces/events', '/local', '/b'].map(path => open(path));
    await flushMicrotasks();
    expect(paths).toHaveLength(8);
    for (const id of ids) socket.event(id, { type: 'waiting', handshake_id: id });
    await Promise.all(other);
    expect(paths.slice(8)).toEqual(['/api/gateway/workspaces/events', '/local', '/b']);
    first.abort();
    for (const id of ids) {
      socket.event(id, { type: 'resume', handshake_id: id + 1 });
      socket.event(id, { type: 'resume', handshake_id: id });
      socket.event(id, { type: 'resume', handshake_id: id });
    }
    expect(socket.commands.filter(c => c.type === 'resume').map(c => c.subscription_id)).toEqual(ids.slice(1));
    expect(socket.commands.filter(c => c.type === 'unsubscribe').map(c => c.subscription_id)).toEqual([ids[0]]);
    expect(paths).toHaveLength(11);
  } finally {
    lifetime.abort();
    first.abort();
    await Promise.all(work);
  }
});

test("父连接等待超过稳定窗口，上一代迟到的失败不重置也不扣单项最后一次预算", async () => {
  jest.useFakeTimers();
  const lifetime = new AbortController();
  backend(() => new Response(new ReadableStream()));
  const healthy = consumeRealtimeSubscription(49402, () => ({ path: "/healthy" }), { events: {}, signal: lifetime.signal, idleTimeoutMs: 150_000 });
  await flushMicrotasks();
  const url = String(RealtimeTestSocket.sockets[0]!.url);
  let sentCount = 0, failure: unknown;
  let stale = false;
  const oldReader = Promise.withResolvers<void>();
  const busy = runWithRealtimeReconnect(async (mark, sent) => {
    if (sentCount === 6 && !stale) {
      stale = true;
      await oldReader.promise;
      throw new RealtimeDisconnectedError("旧握手失效");
    }
    sent();
    sentCount++;
    mark();
    throw new RealtimeDisconnectedError("单项断开");
  }, lifetime.signal, { url }).catch(error => { failure = error; });
  try {
    await flushMicrotasks();
    for (const delay of [1000, 2000, 4000, 8000, 16000]) {
      jest.advanceTimersByTime(delay);
      await flushMicrotasks();
    }
    expect(sentCount).toBe(6);
    RealtimeTestSocket.sockets[0]!.close();
    await flushMicrotasks();
    jest.advanceTimersByTime(1000);
    await flushMicrotasks();
    expect(stale).toBe(true);
    RealtimeTestSocket.sockets[1]!.close();
    await flushMicrotasks();
    jest.advanceTimersByTime(31_000);
    await flushMicrotasks();
    expect(sentCount).toBe(6);
    oldReader.resolve();
    await flushMicrotasks();
    expect(sentCount).toBe(7);
    expect(failure).toBeInstanceOf(RealtimeConnectionExhaustedError);
  } finally { oldReader.resolve(); lifetime.abort(); await Promise.all([busy, healthy]); }
});

test("执行观察停止后控制和队列共享唤醒，只收到控制帧仍待确认队列", async () => {
  const workspace = gatewayWorkspaceKey({ gatewayId: "gateway-test", workspaceId: "00000000-0000-4000-8000-000000000001" });
  const a = new AbortController(), b = new AbortController();
  let requests = 0, emit!: (event: string, data: unknown) => void;
  backend(() => {
    if (++requests === 1) return Response.json({ detail: "已停止" }, { status: 500 });
    return new Response(new ReadableStream<Uint8Array>({ start(controller) {
      emit = (event, data) => controller.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event, id: null, data }) + "\n"));
    } }), { headers: { "Content-Type": "application/x-ndjson" } });
  });
  const issues: (import("./realtime").ObservationFailure | undefined)[] = [];
  const seen: string[] = [];
  const observe = (signal: AbortSignal) => observeThreadExecution(49962, workspace, "session", "thread", {
    control: () => seen.push("control"), pending: () => seen.push("pending"), failure: issue => issues.push(issue),
  }, signal);
  const first = observe(a.signal), second = observe(b.signal);
  try {
    await until(() => issues.length === 2);
    expect(issues[0]).toBe(issues[1]);
    const retry = issues[0]!.retry!;
    retry(); retry(); a.abort();
    await until(() => requests === 2);
    const owner = { session_id: "session", thread_id: "thread" };
    emit("control", { ...owner, state: "running", job_id: "job", turn_id: "turn", execution_id: "exec", advancement_paused: false, can_resume: false });
    await until(() => seen.length === 1);
    expect(issues.at(-1)?.recovering).toBe(true);
    emit("pending", { ...owner, active_job_id: "job", requests: [], snapshot_version: 1 });
    await until(() => seen.length === 2);
    expect(issues.at(-1)).toBeUndefined();
    retry();
    expect(requests).toBe(2);
    expect(seen).toEqual(["control", "pending"]);
  } finally { a.abort(); b.abort(); await Promise.all([first, second]); }
});
