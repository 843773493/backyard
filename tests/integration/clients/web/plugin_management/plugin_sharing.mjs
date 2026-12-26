import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { pluginScopeAction, selectPluginScope, waitForPluginWorkbench } from '../../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BACKYARD_SHARING_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const profile = await mkdtemp(join(tmpdir(), 'sharing-'));
const browser = await chromium.launchPersistentContext(profile, {
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  viewport: { width: 1400, height: 880 }, args: ['--remote-debugging-port=0'],
});
const page = browser.pages()[0];
page.setDefaultTimeout(15000);
const errors = [], requests = [];
page.on('pageerror', error => errors.push(error.message));
page.on('request', request => {
  const path = new URL(request.url()).pathname;
  if (path.includes('/service-plugins/shared-') || path.includes('/service-plugins/install')) {
    requests.push({ path, body: request.postDataJSON() });
  }
  if (request.method() === 'PUT' && path.includes('/config/sources/')) errors.push('取消模板预览后写入配置');
});
try {
  await page.goto(input.url, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const quick = page.locator('.quick-input-widget:visible');
  const pick = label => quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
  const open = async theme => {
    await (await pluginScopeAction(page, '浏览共享插件和模板')).click({ delay: 150 });
    await pick('共享源 B');
    await expect(quick).toContainText('sharing.browser@1.0.0');
    await expect(quick).toHaveClass(/quick-input-widget-motion-settled/);
    await page.screenshot({ path: join(artifacts, theme + '.png') });
    const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + port, '--selector', '.quick-input-widget'], { timeout: 30000 });
    await writeFile(join(artifacts, theme + '.log'), stdout + stderr);
  };
  const selectTheme = async (name, selector) => {
    const theme = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
    await quick.locator('input').first().fill(name);
    await pick(name);
    await theme;
    await expect(page.locator(selector)).toBeVisible();
  };
  await selectTheme('Dark Modern', '.monaco-workbench.vs-dark');
  await open('dark');
  await pick('example/summary');
  await expect(quick).toContainText('插件管理工作区');
  await page.keyboard.press('Enter');
  await expect(quick).toContainText('自动摘要');
  await quick.locator('.monaco-list-row').filter({ hasText: '自动摘要' }).getByRole('checkbox').check();
  await quick.getByRole('button', { name: '确定', exact: true }).click();
  await expect(quick).toContainText('应用到此工作区');
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  await selectTheme('Light Modern', '.monaco-workbench.vs');
  await selectPluginScope(page, 'gateway');
  await page.setViewportSize({ width: 890, height: 750 });
  await open('light');
  await pick('纯声明');
  await expect(quick).toContainText(input.digest);
  // Gateway 已接收安装，仅让浏览器丢失回执。只允许按原操作查询。
  await page.route('**/api/gateway/service-plugins/install', async route => {
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    await route.abort('connectionreset');
  });
  await pick('仅安装兼容制品');
  await expect(page.locator('.service-plugin-packages-view')).toContainText('共享验证', { timeout: 20000 });
  const installs = requests.filter(item => item.path.endsWith('/install'));
  assert.equal(installs.length, 1);
  assert.equal(installs[0].body.gateway_id, input.a);
  assert.equal(installs[0].body.shared.gateway_id, input.b);
  assert.equal(installs[0].body.shared.item.digest, input.digest);
  await expect.poll(() => requests.some(row => row.path.endsWith('/install-operation')
    && row.body.operation_id === installs[0].body.operation_id)).toBe(true);
  assert.deepEqual(errors, []);
} catch (error) {
  await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  await writeFile(join(artifacts, 'sharing-result.json'), JSON.stringify({ errors, requests }, null, 2));
  await browser.close();
}
