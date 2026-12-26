import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const { baseUrl, cdpPort } = JSON.parse(process.env.BACKYARD_MAINTENANCE_TEST_BROWSER);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts);
const browser = await chromium.launch({
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: [`--remote-debugging-port=${cdpPort}`],
});
const page = await browser.newPage({ viewport: { width: 1380, height: 960 } });
const receipts = [], requests = [], pageErrors = [];
const base = '/api/gateway/maintenance/';
page.on('pageerror', error => pageErrors.push(error.message));
page.on('request', request => {
  const route = new URL(request.url()).pathname;
  // 标题栏独立读取安装更新状态，面板的状态与写请求仍逐次核对。
  if (route === base + 'installation-update' && request.method() === 'GET') return;
  if (route.startsWith(base)) requests.push(route.slice(base.length));
});
const responseTo = async (route, action) => {
  const [response] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === base + route),
    action(),
  ]);
  assert.equal(response.status(), 200);
  const receipt = await response.json();
  assert.equal(receipt.request_id, response.headers()['x-request-id']);
  receipts.push({ path: route, requestId: receipt.request_id });
  return receipt.data;
};

try {
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30_000 });
  await page.getByRole('button', { name: '管理', exact: true }).click();
  await page.locator('.monaco-menu-container:visible').getByText('设置', { exact: true }).click();
  await page.locator('.settings-toc-container').getByText('运行与高级设置', { exact: true }).click();
  const panel = page.locator('.maintenance-settings');
  const checkUnavailableWorkspace = async () => {
    const name = '1 个工作区不可用';
    await expect(panel.getByRole('alert')).toHaveText(name);
    await panel.getByRole('button', { name, exact: true }).click();
    const details = page.getByRole('dialog', { name, exact: true });
    await expect(details).toContainText('续用工作区');
    await details.getByRole('button', { name: '关闭', exact: true }).click();
    await expect(details).toBeHidden();
  };
  const open = page.locator('.settings-management-actions').getByRole('button', { name: '升级/维护', exact: true });
  await responseTo('status', async () => {
    await open.click();
    await expect(panel).toBeVisible();
  });
  await checkUnavailableWorkspace();
  const preflight = panel.getByRole('row').filter({ hasText: 'readonly_preflight_probe' });
  const job = panel.getByRole('row').filter({ hasText: 'retryable_maintenance_probe' });
  await expect(preflight).toContainText('FileNotFoundError');
  await expect(preflight.getByRole('button', { name: '重试' })).toHaveCount(0);
  await expect(job.getByRole('button', { name: '重试' })).toBeVisible();
  for (const [theme, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const selecting = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
    const option = page.locator('.quick-input-widget:visible').getByRole('option', { name: new RegExp(theme) });
    await option.click();
    await selecting;
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`\\b${scheme}\\b`));
    const scan = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      `http://127.0.0.1:${cdpPort}`, '--selector', '.settings-management-body > .backyard-react-surface >> .maintenance-settings'], { timeout: 30_000 });
    await writeFile(path.join(artifacts, `maintenance-contrast-${scheme}.log`), scan.stdout + scan.stderr);
    await page.screenshot({ path: path.join(artifacts, `maintenance-${scheme}.png`) });
  }

  const pause = await responseTo('pause', () => panel.getByRole('button', { name: '暂停自动维护' }).click());
  assert.equal(pause.pause_action, 'resume');
  const retry = await responseTo('retry', () => job.getByRole('button', { name: '重试' }).click());
  assert.equal(retry.owner_id, 'retryable_maintenance_probe');
  assert.equal(retry.state, 'paused');
  await expect(job.locator('.maintenance-state')).toHaveClass(/maintenance-state-paused/);
  await expect(job.getByRole('button', { name: '重试' })).toHaveCount(0);
  const resume = await responseTo('pause', () => panel.getByRole('button', { name: '继续自动维护' }).click());
  assert.equal(resume.pause_action, 'pause');
  await expect(job.locator('.maintenance-state')).toHaveClass(/maintenance-state-pending/);
  await expect(preflight).toContainText('FileNotFoundError');
  await checkUnavailableWorkspace();
  assert.deepEqual(requests, ['status', 'pause', 'retry', 'pause']);
  assert.deepEqual(pageErrors, []);
} catch (error) {
  await writeFile(path.join(artifacts, 'maintenance-failure-tree.txt'), await page.locator('body').ariaSnapshot());
  await page.screenshot({ path: path.join(artifacts, 'maintenance-failure.png') });
  throw error;
} finally {
  try {
    await writeFile(path.join(artifacts, 'maintenance-browser.json'), JSON.stringify({ receipts, requests, pageErrors }, null, 2));
  } finally {
    await browser.close();
  }
}
