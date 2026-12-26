import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { selectPluginWorkspace, waitForPluginWorkbench } from '../../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BACKYARD_TEMPLATES_INPUT);
const result = { saves: [], reads: [], connections: [], errors: [], contrast: [], steps: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--remote-debugging-address=127.0.0.1', '--remote-debugging-port=' + input.cdpPort] });
const page = await browser.newPage({ viewport: { width: 1540, height: 950 } });
page.setDefaultTimeout(10000);
page.on('pageerror', error => result.errors.push(error.message));
page.on('request', request => {
  const url = new URL(request.url());
  if (url.pathname.includes('/config/sources/')) {
    if (request.method() === 'PUT') result.saves.push(request.postDataJSON().idempotency_key);
    if (url.searchParams.has('idempotency_key')) result.reads.push(url.searchParams.get('idempotency_key'));
  }
  if (request.method() !== 'GET' && /\/(channels\/(?!snapshot)|mcp\/registrations)/.test(url.pathname)) result.connections.push(url.pathname);
});
const quick = page.locator('.quick-input-widget:visible');
const pick = label => quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
const button = page.getByRole('button', { name: /预览模板/ });
async function choose(...names) {
  result.steps.push(names);
  await button.click();
  for (const name of names) await pick(name);
  await quick.getByRole("button", { name: "确定", exact: true }).click();
}
async function enter(value) {
  const field = quick.locator('input:visible').first();
  await expect(field).toHaveValue(value);
  await field.press('Enter');
}
try {
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  await page.locator('.part.sidebar').getByText('Template workspace', { exact: true }).first().waitFor();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  await selectPluginWorkspace(page, 'Template workspace');
  await page.locator('.service-plugin-packages-view').getByRole('listitem', { name: 'Example templates', exact: true }).click();
  for (const [theme, width] of [['Light Modern', 940], ['Dark Modern', 1540]]) {
    await page.setViewportSize({ width, height: 880 });
    const command = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
    await quick.locator('input:visible').first().fill(theme);
    await pick(theme);
    await command;
    await expect(button).toBeVisible();
    await page.screenshot({ path: join(input.artifacts, theme + '.png') });
    result.contrast.push(await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + input.cdpPort, '--selector', '.service-plugin-document'], { timeout: 30_000 }));
  }
  await choose('New agent');
  await expect(page.getByText(/缺少可用或已确认的依赖 model_plan/).first()).toBeVisible();
  await choose('Summary switch');
  await expect(quick).toContainText('auto_summarize');
  await page.keyboard.press('Escape');
  assert.equal(result.saves.length, 0);
  await choose('New plan', 'New agent');
  await enter('New plan');
  await pick('primary / default');
  await pick('应用到此工作区');
  await enter('New agent');
  await pick('New plan');
  await expect(quick).toContainText('denylist');
  await page.route('**/config/sources/workspace_root_mutable_override', async route => {
    if (route.request().method() !== 'PUT') return route.continue();
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    await route.abort('connectionreset');
  }, { times: 1 });
  await pick('应用到此工作区');
  await expect.poll(() => result.reads.includes(result.saves[1])).toBe(true);
  await choose('Summary switch');
  await pick('应用到此工作区');
  await choose('New plan');
  await enter('New plan');
  await expect(quick).toContainText('已被使用');
  await page.keyboard.press('Escape');
  await choose('Local skills');
  await expect(quick).toContainText('bundled_groups');
  await pick('应用到此工作区');
  await choose('Daily digest');
  await quick.locator('input:visible').first().fill(input.uri);
  await page.keyboard.press('Enter');
  await enter('Asia/Shanghai');
  await expect(quick).toContainText(input.dailyAt);
  await expect(quick).toContainText('Collect status');
  await pick('应用到此工作区');
  await choose('Unsupported channel');
  await expect(page.getByText(/缺少可用或已确认的依赖 not-installed/).first()).toBeVisible();
  await choose('App example');
  await pick('注册表单');
  await expect(page.locator('input[name=displayName]')).toHaveValue('App example');
  await expect(page.locator('input[name=url]')).toHaveValue('');
  await page.keyboard.press('Control+w');
  assert.deepEqual(result.connections, []);
  assert.deepEqual(result.errors, []);
} finally {
  await page.screenshot({ path: join(input.artifacts, 'last.png') });
  result.visible = await page.locator('body').innerText();
  await writeFile(join(input.artifacts, 'templates.json'), JSON.stringify(result, null, 2));
  await browser.close();
}
