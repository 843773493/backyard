import { expect, test } from 'bun:test';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createWorkbenchServer } from '../../../../src/clients/workbench/scripts/server.mjs';

test('工作台代理在 Launcher 重试后读取新的 Gateway，深链接仍由原入口装载', async () => {
  const root = join(process.cwd(), 'out/tests/integration/clients/web/workbench_gateway_retry/workspace');
  await mkdir(root, { recursive: true });
  const upstream = createServer((_request, response) => response.end('recovered'));
  upstream.listen(0, '127.0.0.1');
  await once(upstream, 'listening');
  const address = upstream.address();
  if (!address || typeof address === 'string') throw new Error('测试 Gateway 未绑定端口');
  let current = () => Promise.reject(new Error('原 Launcher 失败'));
  const failures = [];
  const workbench = createWorkbenchServer({ root, gateway: () => current(),
    onGatewayUnavailable: cause => failures.push(cause.code) });
  workbench.listen(0, '127.0.0.1');
  await once(workbench, 'listening');
  const local = workbench.address();
  if (!local || typeof local === 'string') throw new Error('工作台未绑定端口');
  const origin = `http://127.0.0.1:${local.port}`;
  try {
    await writeFile(join(root, 'index.html'), 'real-workbench-document');
    const failed = await fetch(origin + '/api/health');
    expect(failed.status).toBe(503);
    expect((await failed.json()).detail).toContain('原 Launcher 失败');
    current = () => Promise.resolve(`http://127.0.0.1:${address.port}`);
    const recovered = await fetch(origin + '/api/health');
    expect(recovered.status).toBe(200);
    expect(await recovered.text()).toBe('recovered');
    expect(failures).toEqual([]);
    await new Promise(resolve => upstream.close(resolve));
    const lost = await fetch(origin + '/api/health');
    expect(lost.status).toBe(502);
    await lost.text();
    expect(failures).toEqual(['ECONNREFUSED']);
    const link = await fetch(origin + '/session/ses_1?gateway_id=gw&workspace_id=ws#item');
    expect(link.status).toBe(200);
    expect(await link.text()).toBe('real-workbench-document');
  } finally {
    await Promise.all([
      new Promise(resolve => workbench.close(resolve)),
      new Promise(resolve => upstream.close(resolve)),
    ]);
  }
});
