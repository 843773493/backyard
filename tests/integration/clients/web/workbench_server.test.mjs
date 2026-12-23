import { expect, test } from 'bun:test';
import { mkdir, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { gzipSync } from 'node:zlib';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

// 使用与 Electron 相同的 Node HTTP 实现；Gateway 是随机本地端口上的显式替身。
const observer = String.raw`
import { createServer, request } from 'node:http';
import { once } from 'node:events';
import { readFileSync, writeFileSync, unlinkSync } from 'node:fs';
import { join } from 'node:path';
import WebSocket, { WebSocketServer } from 'ws';
const input = JSON.parse(readFileSync(0, 'utf8'));
const { createWorkbenchServer } = await import(input.module);
const servers = [], sockets = new Set(), clients = [], upstreams = [];
const observed = { scenario: input.scenario };
async function listen(server) {
  servers.push(server);
  server.on('connection', socket => {
    sockets.add(socket);
    socket.once('close', () => sockets.delete(socket));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return 'http://127.0.0.1:' + server.address().port;
}
async function waitFor(predicate) {
  const end = performance.now() + 1000;
  while (!predicate() && performance.now() < end) {
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  return predicate();
}
function open(origin, path) {
  const client = request(origin + path, { method: 'POST', headers: {
    'Content-Type': 'application/json', 'X-Backyard-Workspace-Id': path,
    'Cookie': 'fixture-session=local',
  } });
  clients.push(client);
  client.end(JSON.stringify({ thread_id: path }));
  return client;
}
try {
  const gateway = createServer((incoming, response) => {
    const upstream = { path: incoming.url, owner: incoming.headers['x-backyard-workspace-id'],
      cookie: incoming.headers.cookie, body: '', closed: false, response };
    if (input.scenario === 'file-cache') upstream.headers = incoming.headers;
    upstreams.push(upstream);
    response.once('close', () => { upstream.closed = true; });
    incoming.on('data', chunk => { upstream.body += chunk; });
    incoming.on('end', () => {
      if (input.scenario === 'pending') return;
      if (input.scenario === 'file-cache') {
        const unchanged = incoming.headers['if-none-match'] === 'W/"resource-v1"';
        response.writeHead(unchanged ? 304 : 200, { 'Content-Type': 'image/png',
          'ETag': 'W/"resource-v1"', 'Cache-Control': 'private, no-cache',
          'Vary': 'X-Backyard-Workspace-Id, X-Backyard-Target-Gateway-Id, Authorization, Cookie',
          'X-Request-ID': unchanged ? 'fixture-validation' : 'fixture-original' });
        response.end(unchanged ? undefined : 'fixture-image-bytes');
      } else if (input.scenario === 'late-gateway') {
        response.end('gateway-ready');
      } else if (input.scenario === 'json') {
        response.writeHead(201, { 'Content-Type': 'application/json', 'X-Request-ID': 'fixture-request',
          'Set-Cookie': 'fixture-session=returned; HttpOnly' });
        response.end(JSON.stringify({ path: upstream.path, owner: upstream.owner,
          cookie: upstream.cookie, body: JSON.parse(upstream.body) }));
      } else if (input.scenario === 'upstream-error') {
        response.writeHead(503, { 'X-Request-ID': 'gateway-failure',
          'X-Backyard-Error-Context': JSON.stringify({ source: { component: 'gateway' }, stage: 'workspace_connect' }) });
        response.end('workspace unavailable');
      } else {
        response.writeHead(200, { 'Content-Type': 'text/event-stream', 'X-Request-ID': 'fixture-stream' });
        response.write('data: ready\n\n');
      }
    });
  });
  const webSockets = [];
  if (['websocket', 'late-gateway'].includes(input.scenario)) {
    const upgrades = new WebSocketServer({ server: gateway });
    upgrades.on('connection', (socket, request) => {
      const upstream = { socket, route: request.url, closed: false };
      webSockets.push(upstream);
      socket.once('close', () => { upstream.closed = true; });
      socket.on('message', message => socket.send('echo: ' + message));
    });
  }
  const target = await listen(gateway);
  const connect = Promise.withResolvers();
  const deferred = ['late-gateway', 'launcher-failure'].includes(input.scenario);
  const workbench = createWorkbenchServer({ root: input.root, gateway: deferred ? connect.promise : target });
  const origin = await listen(workbench);
  if (deferred) {
    const staticResponse = await fetch(origin + '/');
    observed.shell = await staticResponse.text();
    const received = Promise.all([once(workbench, 'request'), once(workbench, 'upgrade')]);
    const http = fetch(origin + '/api/test', { headers: { 'X-Request-ID': 'caller-request' } });
    const socket = new WebSocket(origin.replace('http:', 'ws:') + '/api/gateway/realtime');
    const upgrade = input.scenario === 'late-gateway' ? once(socket, 'open') : new Promise(resolve => {
      socket.on('unexpected-response', (_request, response) => { response.resume(); resolve(response.statusCode); });
    });
    await received;
    observed.upstreamWhileStarting = upstreams.length + webSockets.length;
    if (input.scenario === 'late-gateway') connect.resolve(target);
    else connect.reject(new Error('Launcher 配置预检失败'));
    const response = await http;
    observed.status = response.status;
    observed.detail = await (response.ok ? response.text() : response.json());
    observed.requestId = response.headers.get('x-request-id');
    observed.upgrade = await upgrade ?? null;
    if (input.scenario === 'late-gateway') socket.close();
  } else if (input.scenario === 'websocket') {
    async function connect(channel) {
      const socket = new WebSocket(origin.replace('http:', 'ws:') + '/api/gateway/realtime?channel=' + channel);
      await once(socket, 'open');
      return socket;
    }
    const first = await connect('terminal%2Fone');
    const second = await connect('terminal%2Ftwo');
    first.terminate();
    observed.firstReleased = await waitFor(() => webSockets[0].closed);
    const echo = once(second, 'message');
    second.send('second-only');
    observed.secondMessage = (await echo)[0].toString();
    const clientClosed = once(second, 'close');
    webSockets[1].socket.terminate();
    await clientClosed;
    observed.routes = webSockets.map(entry => entry.route);
  } else if (input.scenario === 'gateway-unavailable') {
    await new Promise((resolve, reject) => gateway.close(error => error ? reject(error) : resolve()));
    observed.failures = [];
    for (const headers of [{ 'X-Request-ID': 'caller-request' }, {}]) {
      const response = await fetch(origin + '/api/unavailable?token=private-query', { headers });
      observed.failures.push({ status: response.status, headers: Object.fromEntries(response.headers), body: await response.text() });
    }
  } else if (input.scenario === 'file-cache') {
    const path = '/api/v1/workspace/files/raw?path=backyard%3A%2F%2Fworkspace%2Ffixture%2Fimage.png';
    const headers = { 'X-Backyard-Workspace-Id': 'workspace-a', 'X-Backyard-Target-Gateway-Id': 'gateway-a',
      Authorization: 'Bearer test-only', Cookie: 'fixture-session=local' };
    const read = extra => new Promise((resolve, reject) => {
      const client = request(origin + path, { headers: { ...headers, ...extra } }, response => {
        const chunks = [];
        response.on('data', chunk => chunks.push(chunk));
        response.on('end', () => resolve({ status: response.statusCode, headers: response.headers,
          body: Buffer.concat(chunks).toString() }));
        response.on('error', reject);
      });
      clients.push(client);
      client.on('error', reject);
      client.end();
    });
    observed.cold = await read({});
    observed.warm = await read({ 'If-None-Match': observed.cold.headers.etag });
  } else if (input.scenario === 'streams') {
    const responses = [];
    for (const path of ['/api/stream/first', '/api/stream/second']) {
      const client = open(origin, path);
      const [response] = await once(client, 'response');
      const [chunk] = await once(response, 'data');
      responses.push(response);
      if (chunk.toString() !== 'data: ready\n\n') throw new Error('初始 SSE 正文丢失');
    }
    clients[0].destroy();
    observed.firstReleased = await waitFor(() => upstreams[0].closed);
    observed.secondStillOpen = !upstreams[1].closed;
    const next = once(responses[1], 'data');
    upstreams[1].response.write('data: second-only\n\n');
    observed.secondMessage = (await next)[0].toString();
    clients[1].destroy();
    observed.secondReleased = await waitFor(() => upstreams[1].closed);
  } else if (input.scenario === 'pending') {
    const client = open(origin, '/api/pending');
    const errors = [];
    client.on('error', error => errors.push(error.code));
    if (!await waitFor(() => upstreams.length === 1 && upstreams[0].body.length > 0)) {
      throw new Error('未取得上游请求');
    }
    client.destroy();
    observed.releasedBeforeHeaders = await waitFor(() => upstreams[0].closed);
    observed.clientErrors = errors;
  } else if (input.scenario === 'json' || input.scenario === 'upstream-error') {
    const client = open(origin, '/api/json');
    const [response] = await once(client, 'response');
    let body = '';
    for await (const chunk of response) body += chunk;
    observed.response = { status: response.statusCode, headers: response.headers,
      body: input.scenario === 'json' ? JSON.parse(body) : body };
  } else if (input.scenario === 'static') {
    const read = async (path, headers = {}, method = 'GET') => {
      const response = await fetch(origin + path, { headers, method });
      return { status: response.status, headers: Object.fromEntries(response.headers), body: await response.text() };
    };
    observed.reads = {};
    for (const path of ['/index.html', '/main.js', '/worker.js', '/font-ABC12345.ttf', '/unlisted-ABC12345.js']) {
      const cold = await read(path);
      observed.reads[path] = { cold, warm: await read(path, { 'If-None-Match': cold.headers.etag }) };
    }
    const old = observed.reads['/worker.js'].cold;
    writeFileSync(join(input.root, 'worker.js'), 'worker-version-two');
    observed.updated = await read('/worker.js', { 'If-None-Match': old.headers.etag });
    observed.head = await read('/worker.js', {}, 'HEAD');
    unlinkSync(join(input.root, 'worker.js'));
    observed.missing = await read('/worker.js', { 'If-None-Match': observed.updated.headers.etag });
    observed.oauth = await read('/%6dcp-oauth-callback.html?code=private-code');
    observed.multi = await read('/main.js', { 'If-None-Match': '"different", ' + observed.reads['/main.js'].cold.headers.etag.slice(2) });
    observed.gzip = await read('/chunk-ABC12345.js', { 'Accept-Encoding': 'gzip, deflate, br' });
    observed.identity = await read('/chunk-ABC12345.js', { 'Accept-Encoding': 'gzip;q=0, *;q=1', 'If-None-Match': observed.gzip.headers.etag });
    observed.gzipWarm = await read('/chunk-ABC12345.js', { 'Accept-Encoding': 'gzip', 'If-None-Match': observed.gzip.headers.etag });
    observed.gzipHead = await read('/chunk-ABC12345.js', { 'Accept-Encoding': 'gzip' }, 'HEAD');
  } else throw new Error('未知场景: ' + input.scenario);
  observed.requests = upstreams.map(({ response, ...entry }) => entry);
  // 在 fixture 强制清理之前取证，不能把兜底清理误当成代理释放。
  console.log(JSON.stringify(observed));
} finally {
  for (const client of clients) client.destroy();
  for (const socket of sockets) socket.destroy();
  await Promise.all(servers.map(server => new Promise((resolve, reject) => {
    if (!server.listening) { resolve(); return; }
    server.close(error => error ? reject(error) : resolve());
  })));
}
`;

const scope = await TestRunContext.fromTestFile('tests/integration/clients/web/workbench_server.test.mjs').prepare();
await writeFile(join(scope.artifactsDir, 'observer.mjs'), observer);

for (const scenario of ['streams', 'websocket', 'pending', 'json', 'static', 'file-cache', 'gateway-unavailable', 'upstream-error', 'late-gateway', 'launcher-failure']) {
  test(`Workbench 代理：${scenario}`, async () => {
    const directory = join(scope.artifactsDir, scenario);
    await mkdir(directory);
    const root = join(scope.workspaceRoot, scenario);
    await mkdir(root, { recursive: true });
    if (['late-gateway', 'launcher-failure'].includes(scenario)) await writeFile(join(root, 'index.html'), 'local-workbench');
    if (scenario === 'static') {
      for (const name of ['index.html', 'main.js', 'worker.js', 'font-ABC12345.ttf', 'unlisted-ABC12345.js', 'mcp-oauth-callback.html']) {
        await writeFile(join(root, name), name + '-v1');
      }
      await writeFile(join(root, 'chunk-ABC12345.js'), 'compressed-module-v1'.repeat(100));
      await writeFile(join(root, 'chunk-ABC12345.js.gz'), gzipSync('compressed-module-v1'.repeat(100)));
      await writeFile(join(root, 'immutable-assets.json'), JSON.stringify(['font-ABC12345.ttf', 'chunk-ABC12345.js', 'chunk-ABC12345.js.gz']));
    }
    const input = {
      module: pathToFileURL(resolve('src/clients/workbench/scripts/server.mjs')).href,
      root, scenario,
    };
    const command = ['node', '--pending-deprecation', '--throw-deprecation', '--input-type=module', '-e', observer];
    const result = spawnSync(command[0], command.slice(1), {
      input: JSON.stringify(input), encoding: 'utf8', timeout: 8000,
    });
    await Promise.all([
      writeFile(join(directory, 'input.json'), JSON.stringify(input, null, 2)),
      writeFile(join(directory, 'stdout.raw'), result.stdout ?? ''),
      writeFile(join(directory, 'stderr.raw'), result.stderr ?? ''),
      writeFile(join(directory, 'result.json'), JSON.stringify({ command, cwd: process.cwd(),
        exitCode: result.status, signal: result.signal, error: result.error?.message, timeoutMs: 8000 }, null, 2)),
    ]);
    expect(result.error).toBeUndefined();
    expect(result.signal).toBeNull();
    expect(result.status).toBe(0);
    if (scenario === 'gateway-unavailable') {
      expect(result.stderr.match(/Gateway 代理失败：\/api\/unavailable，connect ECONNREFUSED/g)).toHaveLength(2);
      expect(result.stderr).not.toContain('private-query');
    } else expect(result.stderr).toBe('');
    const observed = JSON.parse(result.stdout);
    if (['late-gateway', 'launcher-failure'].includes(scenario)) {
      expect(observed.shell).toBe('local-workbench');
      expect(observed.upstreamWhileStarting).toBe(0);
      if (scenario === 'late-gateway') {
        expect(observed.status).toBe(200);
        expect(observed.detail).toBe('gateway-ready');
        expect(observed.upgrade).toEqual([]);
        expect(observed.requests).toHaveLength(1);
      } else {
        expect(observed.status).toBe(503);
        expect(observed.detail).toEqual({ detail: 'Launcher 配置预检失败' });
        expect(observed.requestId).toBe('caller-request');
        expect(observed.upgrade).toBe(503);
        expect(observed.requests).toHaveLength(0);
      }
    } else if (scenario === 'gateway-unavailable') {
      for (const failure of observed.failures) {
        expect(failure.status).toBe(502);
        expect(JSON.parse(failure.headers['x-backyard-error-context'])).toEqual({
          source: { component: 'workbench_host' }, stage: 'gateway_connect',
          target: { component: 'gateway' }, error_type: 'ECONNREFUSED',
        });
        expect(failure.body).toContain('ECONNREFUSED');
        expect(failure.body).not.toContain('private-query');
      }
      expect(observed.failures[0].headers['x-request-id']).toBe('caller-request');
      expect(observed.failures[1].headers['x-request-id']).toBeUndefined();
    } else if (scenario === 'upstream-error') {
      expect(observed.response.status).toBe(503);
      expect(observed.response.headers['x-request-id']).toBe('gateway-failure');
      expect(JSON.parse(observed.response.headers['x-backyard-error-context'])).toEqual({
        source: { component: 'gateway' }, stage: 'workspace_connect',
      });
      expect(observed.response.body).toBe('workspace unavailable');
    } else if (scenario === 'file-cache') {
      expect(observed.cold.status).toBe(200);
      expect(observed.cold.body).toBe('fixture-image-bytes');
      expect(observed.warm.status).toBe(304);
      expect(observed.warm.body).toBe('');
      for (const response of [observed.cold, observed.warm]) {
        expect(response.headers.etag).toBe('W/"resource-v1"');
        expect(response.headers['cache-control']).toBe('private, no-cache');
        expect(response.headers.vary).toBe('X-Backyard-Workspace-Id, X-Backyard-Target-Gateway-Id, Authorization, Cookie');
      }
      expect(observed.cold.headers['x-request-id']).toBe('fixture-original');
      expect(observed.warm.headers['x-request-id']).toBe('fixture-validation');
      expect(observed.requests).toHaveLength(2);
      const [cold, warm] = observed.requests;
      expect(warm.path).toBe(cold.path);
      expect(cold.headers['if-none-match']).toBeUndefined();
      expect(warm.headers['if-none-match']).toBe('W/"resource-v1"');
      for (const request of [cold, warm]) {
        expect(request.headers['x-backyard-workspace-id']).toBe('workspace-a');
        expect(request.headers['x-backyard-target-gateway-id']).toBe('gateway-a');
        expect(request.headers.authorization).toBe('Bearer test-only');
        expect(request.headers.cookie).toBe('fixture-session=local');
      }
    } else if (scenario === 'websocket') {
      expect(observed.routes).toEqual([
        '/api/gateway/realtime?channel=terminal%2Fone',
        '/api/gateway/realtime?channel=terminal%2Ftwo',
      ]);
      expect(observed.firstReleased).toBe(true);
      expect(observed.secondMessage).toBe('echo: second-only');
    } else if (scenario === 'streams') {
      expect(observed.firstReleased).toBe(true);
      expect(observed.secondStillOpen).toBe(true);
      expect(observed.secondMessage).toBe('data: second-only\n\n');
      expect(observed.secondReleased).toBe(true);
      expect(observed.requests.map(entry => ({ owner: entry.owner, body: JSON.parse(entry.body) }))).toEqual([
        { owner: '/api/stream/first', body: { thread_id: '/api/stream/first' } },
        { owner: '/api/stream/second', body: { thread_id: '/api/stream/second' } },
      ]);
    } else if (scenario === 'pending') {
      expect(observed.releasedBeforeHeaders).toBe(true);
      expect(observed.clientErrors).toEqual(['ECONNRESET']);
    } else if (scenario === 'json') {
      expect(observed.response.status).toBe(201);
      expect(observed.response.headers['x-request-id']).toBe('fixture-request');
      expect(observed.response.headers['set-cookie']).toEqual(['fixture-session=returned; HttpOnly']);
      expect(observed.response.body).toEqual({ path: '/api/json', owner: '/api/json',
        cookie: 'fixture-session=local', body: { thread_id: '/api/json' } });
    } else {
      for (const [path, { cold, warm }] of Object.entries(observed.reads)) {
        const policy = path.endsWith('.ttf') ? 'public, max-age=31536000, immutable' : 'no-cache';
        expect(cold.status).toBe(200); expect(cold.body).toBe(path.slice(1) + '-v1');
        expect(cold.headers['cache-control']).toBe(policy);
        expect(warm.status).toBe(304); expect(warm.body).toBe('');
        expect(warm.headers['cache-control']).toBe(policy);
      }
      expect(observed.updated.status).toBe(200); expect(observed.updated.body).toBe('worker-version-two');
      expect(observed.updated.headers.etag).not.toBe(observed.reads['/worker.js'].cold.headers.etag);
      expect(observed.head.status).toBe(200); expect(observed.head.body).toBe('');
      expect(observed.head.headers['content-length']).toBe(String('worker-version-two'.length));
      expect(observed.missing.status).toBe(404); expect(observed.missing.headers['cache-control']).toBe('no-store');
      expect(observed.oauth.status).toBe(200); expect(observed.oauth.headers['cache-control']).toBe('no-store');
      expect(observed.oauth.headers['referrer-policy']).toBe('no-referrer');
      expect(observed.oauth.headers.etag).toBeUndefined();
      expect(observed.multi.status).toBe(304); expect(observed.requests).toEqual([]);
      expect(observed.gzip.status).toBe(200);
      expect(observed.gzip.body).toBe('compressed-module-v1'.repeat(100));
      expect(observed.gzip.headers['content-encoding']).toBe('gzip');
      expect(observed.gzip.headers['content-type']).toBe('text/javascript');
      expect(observed.gzip.headers.vary).toBe('Accept-Encoding');
      expect(Number(observed.gzip.headers['content-length'])).toBeLessThan(observed.identity.body.length);
      expect(observed.identity.status).toBe(200);
      expect(observed.identity.body).toBe(observed.gzip.body);
      expect(observed.identity.headers['content-encoding']).toBeUndefined();
      expect(observed.identity.headers.etag).not.toBe(observed.gzip.headers.etag);
      expect(observed.gzipWarm.status).toBe(304);
      expect(observed.gzipWarm.headers.vary).toBe('Accept-Encoding');
      expect(observed.gzipHead.body).toBe('');
      expect(observed.gzipHead.headers['content-length']).toBe(observed.gzip.headers['content-length']);
    }
  });
}
