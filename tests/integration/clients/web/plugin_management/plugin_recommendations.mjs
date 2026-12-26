import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { waitForPluginWorkbench, selectPluginWorkspace, pluginScopeAction } from '../../../../support/workbench/service_plugin_controls.mjs';

const [url, workspace, artifacts, port] = process.argv.slice(2);
const report = { requests: [], external: [], errors: [], samples: [], contrast: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--remote-debugging-port=' + port] });
const page = await browser.newPage({ viewport: { width: 1480, height: 960 } });
page.setDefaultTimeout(12000);
const command = id => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
page.on('pageerror', error => report.errors.push(error.message));
page.on('request', request => {
  const endpoint = new URL(request.url());
  if (endpoint.pathname.startsWith('/api/')) report.requests.push(endpoint.pathname);
  if (endpoint.protocol.startsWith('http') && endpoint.origin !== new URL(url).origin) report.external.push(endpoint.origin);
});
try {
  // 两项延迟初始化由外壳触发，等完整响应后再划定无业务请求的观察区间。
  const initialized = Promise.all(['/api/gateway/maintenance/installation-update', '/api/gateway/config/auxiliary-windows']
    .map(path => page.waitForResponse(response => new URL(response.url()).pathname === path, { timeout: 45000 })
      .then(response => response.finished())));
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  await command('workbench.view.extensions');
  await selectPluginWorkspace(page, workspace);
  const picker = page.locator('.quick-input-widget:visible');
  const row = picker.getByRole('option').filter({ hasText: 'Archive 0 · probe.catalog/archive-0@1.0.0' });
  await expect(page.locator('.service-plugin-packages-view')).toContainText('Archive 0');
  await initialized;
  const lookup = async () => {
    await (await pluginScopeAction(page, '按能力查找插件')).click({ delay: 150 });
    await picker.locator('input:visible').fill('归档 压缩');
    const start = performance.now();
    await page.keyboard.press('Enter');
    await expect(row).toBeVisible();
    await expect(row).toBeEnabled();
    const elapsed = performance.now() - start;
    await expect(row).toContainText('匹配“归档 · 压缩”');
    await expect(row).toContainText('未启用');
    return elapsed;
  };
  const initial = report.requests.length;
  for (let i = 0; i < 21; i++) {
    report.samples.push(await lookup());
    await page.keyboard.press('Escape');
    await picker.waitFor({ state: 'hidden' });
  }
  const warm = report.samples.slice(1).sort((a, b) => a - b);
  report.lookupMs = { first: report.samples[0], p50: warm[9], p95: warm[18], max: warm[19] };
  report.lookupRequests = report.requests.slice(initial);
  const idle = report.requests.length;
  await page.waitForTimeout(2000);
  report.idleRequests = report.requests.slice(idle);
  for (const [theme, width] of [['Dark Modern', 1480], ['Light Modern', 900]]) {
    const selection = command('workbench.action.selectTheme');
    await picker.locator('input:visible').fill(theme);
    await picker.locator('.monaco-list-row').filter({ hasText: theme }).first().click();
    await selection;
    await page.setViewportSize({ width, height: 850 });
    await lookup();
    report.contrast.push(await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + port, '--selector', '.quick-input-widget'], { timeout: 25000 }));
    await picker.screenshot({ path: artifacts + '/' + theme + '.png' });
    if (width === 1480) await page.keyboard.press('Escape');
  }
  await row.click();
  await expect(page.locator('.plugin-presentation:visible')).toContainText('#归档');
  assert.deepEqual(report.lookupRequests, []);
  assert.deepEqual(report.idleRequests, []);
  assert.deepEqual(report.external, []);
  assert.deepEqual(report.errors, []);
  assert(!report.requests.some(path => /\/(source-catalog|install|start|messages)$/.test(path)));
} finally {
  await page.screenshot({ path: artifacts + '/last.png' });
  await writeFile(artifacts + '/recommendations.json', JSON.stringify(report, null, 2));
  await browser.close();
}
