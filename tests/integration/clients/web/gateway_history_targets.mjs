import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium, expect } from 'playwright/test';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

const { url, peer, local, instance, interval } = JSON.parse(process.env.BACKYARD_HISTORY_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const report = { sessions: [], errors: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
async function client() {
  const page = await browser.newPage();
  const history = page.getByRole('region', { name: '运行历史', exact: true });
  const session = { snapshots: [], http: [] };
  report.sessions.push(session);
  page.on('pageerror', error => report.errors.push(error.message));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/')) session.http.push(path);
  });
  observeRealtime(page, { data(request, frame) {
    if (!request.path.startsWith('/api/gateway/diagnostics/history/stream?') || frame.type !== 'event') return;
    const { gateway_id, resources } = frame.data;
    session.snapshots.push({ gateway_id, path: request.path,
      times: resources.filter(row => row.source === 'gateway' && row.instance_id === instance).map(row => row.at_ms) });
  } });
  // 工作台命令可用时，辅助窗口和安装更新仍可能处于启动读取阶段。
  const startup = Promise.all(['/api/gateway/config/auxiliary-windows', '/api/gateway/maintenance/installation-update']
    .map(path => page.waitForResponse(response => new URL(response.url()).pathname === path)));
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const select = async target => {
    await page.evaluate(value => globalThis.workbench.commands.executeCommand('backyard.gateway.diagnostics', value), target);
    await page.getByRole('button', { name: '运行历史', exact: true }).click();
    await expect(history).toContainText(target.gateway_id, { timeout: 15000 });
    if (target === peer) await expect(history).toContainText(instance);
  };
  await select(peer);
  for (const response of await startup) {
    assert(response.ok(), `启动读取失败 ${response.status()} ${new URL(response.url()).pathname}`);
    assert.equal(await response.finished(), null);
  }
  return { page, history, select, session };
}

try {
  const [a, b] = await Promise.all([client(), client()]);
  assert.notEqual(a.page.context(), b.page.context());
  const first = Math.max(...[a, b].map(({ session }) => session.snapshots.at(-1).times[0]));
  const idle = [a.session.http.length, b.session.http.length];
  // 原始样本时间戳来自目标进程。两端须看到同一序列，间隔不得随订阅数减半。
  const shared = () => a.session.snapshots.at(-1).times.filter(at =>
    at > first && b.session.snapshots.at(-1).times.includes(at));
  await expect.poll(() => shared().length, { timeout: 15000 }).toBeGreaterThanOrEqual(4);
  const times = shared();
  assert(times.every((at, i) => i === 0 || times[i - 1] - at >= interval - 1));
  assert.deepEqual(a.session.http.slice(idle[0]), []);
  assert.deepEqual(b.session.http.slice(idle[1]), []);
  report.shared = times;
  await a.select({ gateway_id: local, name: '本地', connection_kind: 'local' });
  await expect(a.history).not.toContainText(instance);
  await expect(b.history).toContainText(instance);
  await a.select(peer);
  const revoked = await a.page.evaluate(async id => {
    const { data } = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch('/api/gateway/remote-gateways/' + id,
      { method: 'DELETE', headers: { 'X-Local-Token': data.token } });
    return { status: response.status, requestId: response.headers.get('X-Request-ID') };
  }, peer.gateway_connection_id);
  assert.equal(revoked.status, 200);
  assert(revoked.requestId);
  report.revoked = revoked;
  for (const { page } of [a, b]) {
    await expect(page.getByTestId('gateway-diagnostics-panel').getByText(instance, { exact: false })).toHaveCount(0);
  }
  assert.deepEqual(report.errors, []);
} catch (error) {
  for (const [i, page] of browser.contexts().flatMap(context => context.pages()).entries()) {
    await page.screenshot({ path: join(artifacts, 'history-target-' + i + '.png') });
  }
  throw error;
} finally {
  await writeFile(join(artifacts, 'history-targets.json'), JSON.stringify(report, null, 2));
  await browser.close();
}
