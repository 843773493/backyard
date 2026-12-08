import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, expect, test } from 'bun:test';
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
