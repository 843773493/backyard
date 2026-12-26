import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, expect, test } from 'bun:test';
import { invalidateGatewayToken } from "../http";
import { watchPluginConfigurationSchemas } from '../pluginConfigurationSchemas';
import { installSessionApiFetchMock, unwrapSessionApiFetch } from '../session/sessionApiFetchMock';

const target = { gateway_id: 'gateway-schema', workspace_id: '12345678-1234-5678-1234-567812345678' };
afterEach(unwrapSessionApiFetch);

test('安装声明按原目标解码，消费者取消后释放观察', async () => {
  const snapshot = { ...target, plugins: [] }, received: unknown[] = [];
  const controller = new AbortController();
  installSessionApiFetchMock(({ path, method, init }) => {
    expect(path).toBe('/api/gateway/service-plugins/configuration-schemas/events');
    expect(method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual(target);
    return new Response(JSON.stringify({ type: "event", event: "snapshot", id: null, data: snapshot }) + "\n", {
      headers: { 'content-type': 'application/x-ndjson' },
    });
  });
  await watchPluginConfigurationSchemas(target, controller.signal, value => {
    received.push(value);
    controller.abort();
  });
  expect(received).toEqual([snapshot]);
});

test.each([
  [{ gateway_id: target.gateway_id, plugins: [] }, '不属于原目标'],
  [{ ...target, gateway_id: 'gateway-other', plugins: [] }, '不属于原目标'],
  [{ ...target, plugins: 'invalid' }, '不符合公开合同'],
])('错误归属或公开结构不交给设置消费者：%j', async (value, message) => {
  const received: unknown[] = [];
  installSessionApiFetchMock(() => new Response(JSON.stringify({ type: "event", event: "snapshot", id: null, data: value }) + "\n", {
    headers: { 'content-type': 'application/x-ndjson' },
  }));
  await expect(watchPluginConfigurationSchemas(target, new AbortController().signal, value => received.push(value)))
    .rejects.toThrow(message);
  expect(received).toEqual([]);
});

test('同路设置共用首帧，其他连接独立，撤权后同步重订不回放上一代', async () => {
  const routes: string[] = [];
  const first = new AbortController(), other = new AbortController(), reopened = new AbortController();
  const seen: string[] = [];
  installSessionApiFetchMock(({ init }) => {
    routes.push(JSON.parse(String(init?.body)).gateway_connection_id);
    return new Response(new ReadableStream({ start(stream) {
      stream.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "snapshot", id: null,
        data: { ...target, plugins: [] } }) + "\n"));
    } }));
  });
  const watch = (route: string, controller: AbortController, name: string) => {
    const ready = Promise.withResolvers<void>();
    const done = watchPluginConfigurationSchemas({ ...target, gateway_connection_id: route }, controller.signal,
      () => { seen.push(name); ready.resolve(); });
    return { done, ready: ready.promise };
  };
  try {
    const a = watch('a', first, 'first');
    await a.ready;
    const b = watch('b', other, 'other');
    expect(seen).toEqual(['first']);
    await b.ready;
    const late = watch('a', other, 'late');
    expect(seen).toEqual(['first', 'other', 'late']);
    expect(routes).toEqual(['a', 'b']);
    first.abort();
    await a.done;
    const ended = Promise.allSettled([b.done, late.done]);
    invalidateGatewayToken(0);
    const next = watch('a', reopened, 'next');
    expect(seen).toEqual(['first', 'other', 'late']);
    expect((await ended).map(result => result.status)).toEqual(['rejected', 'rejected']);
    await next.ready;
    expect(routes).toEqual(['a', 'b', 'a']);
    reopened.abort();
    await next.done;
  } finally { first.abort(); other.abort(); reopened.abort(); }
});
