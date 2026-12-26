import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { captureRealtimeSocket, observeRealtime } from '../../../support/workbench/realtime.mjs';

const { base, artifacts, cdp, historical, deleted, gateway_id, workspace_id } = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const result = { reads: [], subscriptions: [], errors: [], contrast: {}, phase: 'startup' };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--remote-debugging-port=' + cdp] });
const command = (page, id, ...args) => page.evaluate(async ({ id, args }) => {
  await globalThis.workbench.commands.executeCommand(id, ...args);
}, { id, args });
const open = async name => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.errors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') (result.consoleErrors ??= []).push(message.text()); });
  page.on('response', async response => {
    if (!response.url().includes('/provider-usage')) return;
    const entry = { name, path: response.url(), status: response.status(), id: response.headers()['x-request-id'] };
    result.reads.push(entry);
    entry.data = (await response.json()).data;
  });
  observeRealtime(page, { subscribe: request => {
    if (request.url.includes('/provider-usage/')) result.subscriptions.push({ name, path: request.path });
  } });
  await page.addInitScript(captureRealtimeSocket);
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands && performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length, undefined, { timeout: 50000 });
  return page;
};
let first, second;
try {
  first = await open('settings');
  second = await open('annual');
  result.phase = 'annual';
  await command(second, 'backyard.gateway.providerUsage');
  const annual = second.locator('.provider-usage');
  await expect(annual.locator('h3').first()).toHaveText('1 次请求', { timeout: 20000 });
  result.phase = 'preview';
  await command(first, 'backyard.settings.modelsProviders', {
    version: 2, gateway_id, workspace_id, source_key: 'workspace_root_mutable_override', name: '统计测试',
  }, 'primary', 'default');
  const settings = first.locator('.configuration-entities[data-definition-kind="providers"]');
  const preview = settings.locator('nav button[aria-pressed=true] .configuration-month');
  await expect(preview).toHaveText('暂无请求记录');
  assert.equal(result.reads.filter(item => item.name === 'settings' && item.path.includes('preview=true')).length, 1);
  const testModel = async count => {
    result.phase = 'model ' + count;
    await settings.getByRole('button', { name: '测试模型', exact: true }).click();
    await expect(settings.locator('.configuration-test-summary').first()).toContainText('通过', { timeout: 30000 });
    await expect(preview).toContainText(count + ' 次请求', { timeout: 12000 });
    await expect(annual.locator('h3').first()).toHaveText((count + 1) + ' 次请求', { timeout: 12000 });
  };
  await testModel(1);
  result.phase = 'reconnect';
  const before = result.reads.filter(item => item.name === 'annual').length;
  await second.evaluate(() => window.observedRealtimeSocket.close());
  await expect.poll(() => result.reads.filter(item => item.name === 'annual').length, { timeout: 20000 }).toBeGreaterThan(before);
  for (let count = 2; count <= 6; count++) await testModel(count);
  result.phase = 'recent-five';
  const history = settings.locator('details').filter({ has: first.locator('summary', { hasText: '最近五次测试' }) }).last();
  await history.locator('summary').first().click();
  await expect(history.locator('li')).toHaveCount(5);
  await expect(history.locator('li').first()).toContainText('通过');
  result.phase = 'drill-down';
  await settings.locator('.configuration-definition-heading button').filter({ hasText: '使用统计' }).click();
  const panel = first.locator('.provider-usage');
  await expect(panel.locator('h3').first()).toHaveText('6 次请求');
  await expect(panel).toContainText('输入 token');
  await expect(panel).toContainText('暂无费用数据');
  result.phase = 'historical';
  const select = async (field, choice) => {
    await annual.getByRole('button', { name: field, exact: true }).click();
    await second.getByRole('option', { name: choice }).click();
  };
  await select('Provider', 'primary · workspace_local_mutable_override');
  await expect(annual.locator('h3').first()).toHaveText('1 次请求');
  await expect(annual).toContainText('6 USD');
  await select('工作区', historical);
  await annual.getByRole('button', { name: '请求明细' }).click();
  await expect(annual.locator('article')).toHaveCount(1);
  const missing = second.waitForResponse(r => r.url().endsWith('/api/v1/sessions/' + deleted));
  await annual.getByRole('button', { name: '打开会话' }).click();
  const response = await missing;
  assert.equal(response.status(), 404);
  result.deleted = { status: response.status(), id: response.headers()['x-request-id'] };
  await expect(annual.getByRole('alert')).toContainText('会话已归档或已不可用');
  await expect(annual.locator('article')).toHaveCount(1);
  await second.context().close();
  await panel.getByRole('button', { name: '性能与稳定性' }).click();
  await expect(panel).toContainText('100% (6/6)');
  for (const [theme, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    result.phase = scheme;
    const selection = command(first, 'workbench.action.selectTheme');
    await first.locator('.quick-input-widget:visible input').first().fill(theme);
    await first.locator('.quick-input-list .monaco-list-row').filter({ hasText: theme }).first().click();
    await selection;
    await expect(first.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
    for (const width of [1440, 620]) {
      await first.setViewportSize({ width, height: 900 });
      await first.screenshot({ path: join(artifacts, scheme + '-' + width + '.png') });
      assert(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    }
    const check = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', first.url(),
      '--cdp', 'http://127.0.0.1:' + cdp, '--selector', '.backyard-react-surface >> .provider-usage'], { timeout: 25000 });
    result.contrast[theme] = check.stdout + check.stderr;
  }
  result.phase = 'details';
  await panel.getByRole('button', { name: '请求明细' }).click();
  await expect(panel.locator('article')).toHaveCount(6);
  await expect(panel).not.toContainText('Hello from the configured model.');
  await panel.getByRole('button', { name: '工作区', exact: true }).click();
  await first.getByRole('option', { name: '全部', exact: true }).click();
  await expect(panel).toContainText('选择工作区后查看近期请求');
  assert.equal(result.reads.filter(item => item.name === 'settings' && item.path.includes('/details')).length, 1);
  result.phase = 'remove';
  // 工作台保有工作区路由引用，先正常关闭两个窗口，避免阻塞工作区排空。
  await first.context().close();
  const credential = await (await fetch(base + '/api/gateway/auth/local-credential')).json();
  const url = base + '/api/gateway/workspaces/' + historical;
  const headers = { 'X-Local-Token': credential.data.token };
  result.denied = [];
  for (const path of ['/api/v1/config/llm/test/history?provider_id=primary&model_id=default',
    '/api/v1/tools/tests/history?tool_name=apply_patch', '/api/v1/provider-usage/details']) {
    const denied = await fetch(base + path, { headers: {
      'X-Backyard-Workspace-Id': workspace_id, 'X-Backyard-Target-Gateway-Id': gateway_id,
    } });
    result.denied.push({ path, status: denied.status, id: denied.headers.get('x-request-id') });
    assert([401, 403].includes(denied.status));
    await denied.body?.cancel();
  }
  const stopped = await fetch(url + '/runtime/stop', { method: 'POST', headers });
  const stopReceipt = await stopped.json();
  assert.equal(stopReceipt.data?.status, 'stopped', JSON.stringify(stopReceipt));
  const removed = await fetch(url, { method: 'DELETE', headers });
  const removal = await removed.json();
  assert(removed.ok, JSON.stringify(removal));
  assert(!removal.data.items.some(item => item.workspace_id === historical));
  result.removal = [stopReceipt.request_id, removal.request_id];
  second = await open('removed');
  await command(second, 'backyard.gateway.providerUsage');
  const archive = second.locator('.provider-usage');
  await expect(archive.locator('h3').first()).toHaveText('7 次请求');
  await archive.getByRole('button', { name: '工作区', exact: true }).click();
  await second.getByRole('option', { name: historical + ' · 已移除' }).click();
  await archive.getByRole('button', { name: '请求明细' }).click();
  await expect(archive).toContainText('工作区已移除，仅可查看历史汇总。');
  await archive.getByRole('button', { name: '性能与稳定性' }).click();
  await expect(archive).toContainText('P50 不可计算');
  await expect(archive).toContainText('P95 (200, 500] ms');
  await archive.getByRole('button', { name: '费用与用量' }).click();
  await expect(archive).toContainText('6 USD');
  assert.equal(result.reads.filter(item => item.name === 'removed' && item.path.includes('/details')).length, 0);
  assert.equal(result.reads.filter(item => item.name === 'annual' && item.path.includes('/details')).length, 1);
  assert.deepEqual(result.errors, []);
  assert(result.reads.every(item => item.status === 200 && item.id));
  result.phase = 'complete';
} finally {
  for (const page of [first, second]) if (page && !page.isClosed()) {
    await page.screenshot({ path: join(artifacts, 'last-' + (page === first ? 'first' : 'second') + '.png') });
  }
  await writeFile(join(artifacts, 'browser-result.json'), JSON.stringify(result, null, 2));
  await browser.close();
}
