import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';
import test from 'node:test';
import { openRealtimeObservation, PLUGIN_REALTIME_MAX_LINE_BYTES } from '../dist/realtime.js';

test('首帧超限及变化缺口发送不同终止帧并释放观察', async () => {
  let releases = 0;
  const server = createServer((request, response) => {
    const stream = openRealtimeObservation(response, () => { releases++; });
    const oversized = '界'.repeat(Math.ceil(PLUGIN_REALTIME_MAX_LINE_BYTES / 3));
    stream.snapshot(request.url === '/snapshot' ? oversized : { version: 1 });
    stream.send('changed', oversized);
  });
  try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const url = 'http://127.0.0.1:' + server.address().port;
    for (const [path, expected] of [['/snapshot', ['error']], ['/change', ['snapshot', 'gap']]]) {
      const response = await fetch(url + path, { signal: AbortSignal.timeout(3000) });
      assert.equal(response.headers.get('content-type'), 'application/x-ndjson');
      const lines = (await response.text()).trimEnd().split('\n').map(line => JSON.parse(line));
      assert.deepEqual(lines.map(line => line.event), expected);
    }
    assert.equal(releases, 2);
  } finally {
    server.closeAllConnections();
    await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
  }
});
