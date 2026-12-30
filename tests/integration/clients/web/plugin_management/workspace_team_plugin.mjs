import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { selectPluginWorkspace, waitForPluginWorkbench } from '../../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BACKYARD_TEAM_WORKBENCH_INPUT);
const result = { phase: 'open', pluginLists: [], restarts: [], transitions: [], sessions: [], contrast: [], pageErrors: [] };
const browser = await chromium.launch({
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  headless: true,
  args: ['--remote-debugging-address=127.0.0.1', `--remote-debugging-port=${input.cdpPort}`],
});
const run = promisify(execFile);
const row = page => page.locator('.service-plugin-packages-view [data-plugin-runtime-row][data-package-id="backyard.team"]');
const status = page => row(page).locator('[data-plugin-runtime-value]');
const command = (page, id, ...args) => page.evaluate(
  ({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args },
);

async function openPage(colorScheme, name) {
  const context = await browser.newContext({ colorScheme, viewport: { width: 1366, height: 880 } });
  const page = await context.newPage();
  const requests = [];
  const observeInventory = response => {
    const path = new URL(response.url()).pathname;
    if (path === '/api/gateway/service-plugins/inventory') {
      requests.push({ path, requestId: response.headers()['x-request-id'], status: response.status() });
    }
  };
  page.on('response', observeInventory);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('response', async response => {
    if (!new URL(response.url()).pathname.endsWith('/runtime/restart-safe')) return;
    const payload = await response.json();
    result.restarts.push({ requestId: response.headers()['x-request-id'], status: response.status(), value: payload.data });
  });
  const url = new URL(input.baseUrl);
  url.searchParams.set('team-plugin-test', colorScheme);
  await page.goto(url.href, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0,
    undefined, { timeout: 20_000 });
  const themeName = colorScheme === 'light' ? 'Light Modern' : 'Dark Modern';
  const themeClass = colorScheme === 'light' ? 'vs' : 'vs-dark';
  await Promise.all([command(page, 'workbench.action.selectTheme'), (async () => {
    const quick = page.locator('.quick-input-widget:visible');
    await expect(quick.locator('input:visible')).toBeVisible({ timeout: 15_000 });
    await quick.locator('input:visible').fill(themeName);
    await quick.locator('.quick-input-list .monaco-list-row').filter({ hasText: themeName }).first().click({ timeout: 15_000 });
  })()]);
  await expect(page.locator(`.monaco-workbench.${themeClass}`)).toBeVisible();
  const started = performance.now();
  await command(page, 'workbench.view.extensions');
  await selectPluginWorkspace(page, name);
  await expect(row(page).getByRole('button', { name: '管理 团队协作' })).toBeEnabled();
  const actionableMs = performance.now() - started;
  page.off('response', observeInventory);
  result.pluginLists.push({ name, colorScheme, actionableMs, requests });
  assert(actionableMs <= 3000, JSON.stringify(result.pluginLists));
  assert(requests.some(receipt => receipt.status === 200 && receipt.requestId));
  return page;
}

async function checkContrast(page, theme) {
  const { stdout, stderr } = await run('bun', ['run', 'check:theme-contrast', '--', page.url(),
    '--cdp', `http://127.0.0.1:${input.cdpPort}`,
    '--selector', '.service-plugin-packages-view [data-plugin-runtime-row][data-package-id="backyard.team"]',
  ], { timeout: 30_000 });
  result.contrast.push({ theme, stdout, stderr });
}

async function openSession(page) {
  const requests = [];
  const observe = response => {
    if (new URL(response.url()).pathname.includes(input.sessionId)) {
      requests.push({ path: new URL(response.url()).pathname, requestId: response.headers()['x-request-id'],
        status: response.status() });
    }
  };
  page.on('response', observe);
  try {
    const started = performance.now();
    await command(page, 'workbench.action.quickOpen', input.sessionUri);
    await page.locator(`[data-quick-input-id="link:${input.sessionUri}"]`).click();
    await expect(page.locator(`section.backyard-thread[data-thread-id="${input.threadId}"]`)
      .getByTestId('composer-input')).toBeEditable();
    result.sessions.push({ composerEditableMs: performance.now() - started, requests });
    assert(requests.some(receipt => receipt.status === 200 && receipt.requestId));
  } finally {
    page.off('response', observe);
  }
}

async function teamAction(page, label) {
  await row(page).getByRole('button', { name: '管理 团队协作' }).click();
  await page.getByRole('menuitem', { name: label, exact: true }).click({ delay: 150 });
}

async function toggle(page, observer, enabled) {
  await teamAction(page, enabled ? '启用此范围' : '停用此范围');
  const label = enabled ? /确认保存工作区插件绑定.*backyard\.team\/team.*启用/ : /确认保存工作区插件绑定.*backyard\.team\/team.*停用/;
  const started = performance.now();
  const confirmed = page.waitForResponse(response => {
    const request = response.request();
    return request.method() === 'PUT' && new URL(response.url()).pathname.includes('/config/sources/');
  });
  await page.locator('.quick-input-widget:visible .monaco-list-row').filter({ hasText: label }).click();
  const response = await confirmed;
  const confirmationMs = performance.now() - started;
  const receipt = (await response.json()).data;
  assert.equal(response.status(), 200, JSON.stringify(receipt));
  assert.equal(receipt.edit.state, 'active', JSON.stringify(receipt));
  const rendered = enabled ? /^已启用$/ : /已停用.*已停止/;
  await Promise.all([
    expect(status(page)).toHaveText(rendered, { timeout: 30_000 }),
    expect(status(observer)).toHaveText(rendered, { timeout: 30_000 }),
  ]);
  result.transitions.push({ enabled, requestId: response.headers()['x-request-id'],
    confirmationMs, bothVisibleMs: performance.now() - started });
}

async function assertIdleSubscription(pages) {
  // 只采集两个同时观察同一 Workspace 的空闲窗口。
  const reads = [];
  const observe = request => {
    const path = new URL(request.url()).pathname;
    if (/\/api\/gateway\/service-plugins\/(status|inventory)$/.test(path)) reads.push(path);
  };
  for (const page of pages) page.on('request', observe);
  const sampleMs = 2500;
  try {
    await new Promise(resolve => setTimeout(resolve, sampleMs));
  } finally {
    for (const page of pages) page.off('request', observe);
  }
  result.idle = { sampleMs, reads };
  assert.deepEqual(reads, []);
}

async function verifyScopeAndSync() {
  const [firstName, secondName] = input.names;
  const first = await openPage('light', firstName);
  const observer = await openPage('dark', firstName);
  assert.equal(await row(first).getAttribute('data-package-version'), await row(observer).getAttribute('data-package-version'));
  await expect(status(first)).toHaveText('已启用');
  await expect(status(observer)).toHaveText('已启用');

  result.phase = 'hot-disable';
  await toggle(first, observer, false);
  await first.screenshot({ path: join(input.artifacts, 'team-plugin-stopped-light.png') });
  await checkContrast(first, 'light');
  await selectPluginWorkspace(observer, secondName);
  await expect(status(observer)).toHaveText('已启用');
  await observer.context().close();
  result.phase = 'reconnect';
  const reconnected = await openPage('dark', firstName);
  await expect(status(reconnected)).toHaveText(/已停用.*已停止/);
  await reconnected.screenshot({ path: join(input.artifacts, 'team-plugin-stopped.png') });
  await checkContrast(reconnected, 'dark');
  await openSession(reconnected);
  result.phase = 'hot-enable';
  await toggle(first, reconnected, true);
  await assertIdleSubscription([first, reconnected]);
  assert.deepEqual(result.restarts, []);
}

async function verifyArtifactRecovery() {
  const [name] = input.names;
  const page = await openPage('dark', name);
  result.phase = 'artifact-failure';
  const failure = row(page).locator('[data-plugin-runtime-error]');
  await expect(status(page)).toHaveText(/已启用.*失败/);
  await expect(failure).toContainText('已安装文件偏离当前发行制品');
  await expect(failure).toBeVisible();
  result.artifactFailure = await failure.textContent();
  await page.screenshot({ path: join(input.artifacts, 'team-plugin-artifact-failure.png') });
  await checkContrast(page, 'dark');

  result.phase = 'artifact-recovery';
  // 先让原任务真正完成，用共享状态流观察 ready，再送达旧 starting 回执。
  const late = Promise.withResolvers();
  let attempts = 0;
  await page.route('**/api/gateway/service-plugins/restart', async route => {
    attempts++;
    const response = await route.fetch();
    await late.promise;
    await route.fulfill({ response });
  });
  const recover = page.waitForResponse(response =>
    new URL(response.url()).pathname === '/api/gateway/service-plugins/restart');
  const started = performance.now();
  await teamAction(page, '重试启动');
  try {
    await expect(status(page)).toHaveText('已启用', { timeout: 25_000 });
  } finally {
    late.resolve();
  }
  const response = await recover;
  assert.equal(attempts, 1);
  const confirmationMs = performance.now() - started;
  const receipt = (await response.json()).data;
  assert.equal(response.status(), 200, JSON.stringify(receipt));
  assert.equal(receipt.state, 'starting');
  await expect(status(page)).toHaveText('已启用', { timeout: 30_000 });
  await expect(failure).toBeHidden();
  assert.deepEqual(result.restarts, []);
  result.recovery = { requestId: response.headers()['x-request-id'], confirmationMs, readyMs: performance.now() - started };
  await openSession(page);
}

try {
  if (input.failedBackendGeneration) await verifyArtifactRecovery();
  else await verifyScopeAndSync();
  assert(result.sessions.every(session => session.composerEditableMs <= 2000), JSON.stringify(result.sessions));
  assert.deepEqual(result.pageErrors, []);
  result.phase = 'complete';
} catch (error) {
  console.error(error);
  for (const [index, context] of browser.contexts().entries()) {
    for (const page of context.pages()) {
      await page.screenshot({ path: join(input.artifacts, `team-plugin-failure-${index}.png`), timeout: 3_000 }).catch(console.error);
    }
  }
  throw error;
} finally {
  await browser.close();
  result.budgets = Object.fromEntries(Object.entries({
    pluginList: result.pluginLists.map(sample => sample.actionableMs),
    session: result.sessions.map(sample => sample.composerEditableMs),
    configurationConfirmation: result.transitions.map(sample => sample.confirmationMs),
    stateVisibleInBoth: result.transitions.map(sample => sample.bothVisibleMs),
  }).filter(([, samples]) => samples.length).map(([name, samples]) => {
    samples.sort((a, b) => a - b);
    return [name, { samples: samples.length, p95Ms: samples[Math.ceil(samples.length * 0.95) - 1], maxMs: samples.at(-1) }];
  }));
  await writeFile(join(input.artifacts, 'team-plugin-workbench.json'), JSON.stringify(result, null, 2));
}
