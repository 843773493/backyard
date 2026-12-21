import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { selectPluginWorkspace, waitForPluginWorkbench } from '../../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BOXTEAM_TEAM_WORKBENCH_INPUT);
const result = { phase: 'open', pluginLists: [], restarts: [], sessions: [], contrast: [], pageErrors: [] };
const browser = await chromium.launch({
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  headless: true,
  args: ['--remote-debugging-address=127.0.0.1', `--remote-debugging-port=${input.cdpPort}`],
});
const run = promisify(execFile);
const row = page => page.locator('.service-plugin-packages-view [data-plugin-runtime-row][data-package-id="boxteam.team"]');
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
    '--selector', '.service-plugin-packages-view [data-plugin-runtime-row][data-package-id="boxteam.team"]',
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
    await expect(page.locator(`section.boxteam-thread[data-thread-id="${input.threadId}"]`)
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

async function verifyScopeAndSync() {
  const [firstName, secondName] = input.names;
  const first = await openPage('light', firstName);
  const observer = await openPage('dark', firstName);
  assert.equal(await row(first).getAttribute('data-package-version'), await row(observer).getAttribute('data-package-version'));
  await expect(status(first)).toHaveText('已启用');
  await expect(status(observer)).toHaveText('已启用');

  result.phase = 'pending';
  await teamAction(first, '停用此范围');
  await first.locator('.quick-input-widget:visible .monaco-list-row')
    .filter({ hasText: /确认保存工作区插件绑定.*boxteam\.team\/team.*停用/ }).click();
  await expect(status(first)).toHaveText('待重启停用', { timeout: 30_000 });
  await expect(status(observer)).toHaveText('待重启停用', { timeout: 30_000 });
  await first.screenshot({ path: join(input.artifacts, 'team-plugin-pending.png') });
  await checkContrast(first, 'light');
  await selectPluginWorkspace(observer, secondName);
  await expect(status(observer)).toHaveText('已启用');

  result.phase = 'confirmation';
  const confirmation = first.locator('.monaco-dialog-box');
  await teamAction(first, '重启并应用');
  await expect(confirmation).toContainText(firstName);
  await first.keyboard.press('Escape');
  await expect(confirmation).toBeHidden();
  assert.equal(result.restarts.length, 0);
  await expect(status(first)).toHaveText('待重启停用');

  result.phase = 'blocked';
  await teamAction(first, '重启并应用');
  await expect(confirmation).toContainText(firstName);
  await confirmation.getByRole('button', { name: '安全重启后端', exact: true }).click();
  await expect.poll(() => result.restarts.length, { timeout: 75_000 }).toBe(1);
  assert.equal(result.restarts[0].status, 200);
  assert.equal(result.restarts[0].value.status, 'blocked');
  assert(result.restarts[0].value.blockers.some(blocker => blocker.kind === 'proxy_stream'));
  assert.equal(result.restarts[0].value.committed_config_candidate_id, null);
  await expect(status(first)).toHaveText('待重启停用');
  await observer.context().close();

  result.phase = 'commit';
  await teamAction(first, '重启并应用');
  await expect(confirmation).toContainText(secondName);
  await confirmation.getByRole('button', { name: '安全重启后端', exact: true }).click();
  await expect.poll(() => result.restarts.length, { timeout: 75_000 }).toBe(2);
  const [blocked, applied] = result.restarts;
  assert.equal(applied.status, 200);
  assert.equal(applied.value.status, 'restarted', JSON.stringify(applied.value.blockers));
  assert(applied.requestId && applied.value.committed_config_candidate_id);
  assert.notEqual(applied.value.backend_generation, blocked.value.backend_generation);
  await expect(status(first)).toHaveText(/已停用.*已停止/, { timeout: 30_000 });
  const reconnected = await openPage('dark', secondName);
  await expect(status(reconnected)).toHaveText('已启用');
  await selectPluginWorkspace(reconnected, firstName);
  await expect(status(reconnected)).toHaveText(/已停用.*已停止/);
  await reconnected.screenshot({ path: join(input.artifacts, 'team-plugin-stopped.png') });
  await checkContrast(reconnected, 'dark');
  await openSession(reconnected);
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
  await teamAction(page, '安全重启后端');
  const confirmation = page.locator('.monaco-dialog-box');
  await expect(confirmation).toContainText(name);
  await confirmation.getByRole('button', { name: '安全重启后端', exact: true }).click();
  await expect.poll(() => result.restarts.length, { timeout: 75_000 }).toBe(1);
  const [restarted] = result.restarts;
  assert.equal(restarted.status, 200);
  assert.equal(restarted.value.status, 'restarted', JSON.stringify(restarted.value.blockers));
  assert(restarted.requestId);
  assert.notEqual(restarted.value.backend_generation, input.failedBackendGeneration);
  assert.equal(restarted.value.committed_config_candidate_id, null);
  await expect(status(page)).toHaveText('已启用', { timeout: 30_000 });
  await expect(failure).toBeHidden();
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
  }).filter(([, samples]) => samples.length).map(([name, samples]) => {
    samples.sort((a, b) => a - b);
    return [name, { samples: samples.length, p95Ms: samples[Math.ceil(samples.length * 0.95) - 1], maxMs: samples.at(-1) }];
  }));
  await writeFile(join(input.artifacts, 'team-plugin-workbench.json'), JSON.stringify(result, null, 2));
}
