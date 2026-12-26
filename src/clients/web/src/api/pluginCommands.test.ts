import { afterEach, expect, test } from 'bun:test';
import { observeConnectionDirectory } from './gateway/connectionDirectory';
import { invalidateGatewayToken, requestJson } from './http';
import { callPluginCommand } from './pluginCommands';
import { installSessionApiFetchMock, unwrapSessionApiFetch } from './session/sessionApiFetchMock';

afterEach(() => { unwrapSessionApiFetch(); invalidateGatewayToken(0); });

const target = {
  gateway_id: 'remote', gateway_connection_id: 'route-a', package_id: 'sample', package_version: '1.0.0',
  plugin_id: 'test', instance_id: 'old', registration_id: 'registration', command_id: 'run',
};
const directory = (sequence: number, status: string) => ({
  instance_id: 'entry', sequence, revision: 1, local_gateway_id: 'local',
  items: ['route-a', 'route-b'].map((connection, index) => ({
    gateway_id: 'remote', gateway_connection_id: connection, connection_kind: 'remote_gateway',
    name: connection, status: index ? 'connected' : status, generation: sequence, attempt: 0, actions: [],
  })),
});

test.each(['cancel', 'late'])('命令中途断线保留原请求，禁止改投或迟到取消 %s', async mode => {
  const lifetime = new AbortController();
  const mirror = observeConnectionDirectory(0, () => {}, lifetime.signal);
  const sends: Record<string, string>[] = [];
  const started = Promise.withResolvers<() => Promise<void>>();
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  installSessionApiFetchMock(({ path, init }) => {
    const body = JSON.parse(String(init?.body));
    sends.push(body);
    if (path.endsWith('/cancel')) return Response.json({ accepted: true });
    expect(path).toBe('/api/gateway/service-plugins/commands/call');
    return new Response(new ReadableStream<Uint8Array>({ start(controller) {
      stream = controller;
      controller.enqueue(new TextEncoder().encode(JSON.stringify({
        kind: 'started', sequence: 1, instance_id: body.instance_id, registration_id: body.registration_id,
        command_id: body.command_id, call_id: body.call_id, request_id: 'original',
      }) + '\n'));
    } }), { headers: { 'X-Request-ID': 'original' } });
  });
  const options = { signal: lifetime.signal, onStarted: started.resolve, onProgress() {} };
  try {
    mirror.publish(directory(1, 'blocked'));
    await expect(callPluginCommand(target, [], options)).rejects.toThrow();
    await expect(requestJson(0, '/api/gateway/service-plugins/commands/call', {
      method: 'POST', target, headers: { 'X-Backyard-Gateway-Connection-Id': 'route-b' },
    })).rejects.toThrow('不一致');
    expect(sends).toHaveLength(0);
    mirror.publish(directory(2, 'connected'));
    const call = callPluginCommand(target, [], options);
    const cancel = await started.promise;
    if (mode === 'cancel') await Promise.all([cancel(), cancel()]);
    stream.error(new TypeError('network changed'));
    await expect(call).rejects.toThrow(/执行结果未知.*original/);
    mirror.publish(directory(3, 'connected'));
    await cancel();
    expect(sends).toHaveLength(mode === 'cancel' ? 2 : 1);
    expect(sends[0]).toMatchObject(target);
    if (mode === 'cancel') expect(sends[1]).toEqual({ ...target, call_id: sends[0]!.call_id });
  } finally { lifetime.abort(); }
});
