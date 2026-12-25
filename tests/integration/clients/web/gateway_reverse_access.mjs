import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium, expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BACKYARD_REVERSE_ACCESS_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: [`--remote-debugging-port=${fixture.cdpPort}`] });
try {
  const page = await browser.newPage();
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  const shell = page.locator('.monaco-workbench');
  await expect(shell).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const discovery = async (target, status) => {
    const response = await fetch(new URL('/api/gateway/federation/discovery', fixture.remoteUrl), {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Local-Token': fixture.remoteToken },
      body: JSON.stringify({ source: fixture.source, ...target }),
    });
    const value = await response.json();
    assert.equal(response.status, status, JSON.stringify(value));
    return value;
  };
  const prompt = page.locator('.notification-toast').filter({ hasText: 'C3 rgw_c3_b' });
  assert.equal((await discovery(fixture.localTarget, 409)).detail.detail.reason, 'reverse_access_confirmation_required');
  await expect(prompt).toHaveCount(1);
  await expect(prompt).toBeVisible();
  assert.equal((await discovery(fixture.localTarget, 409)).detail.detail.reason, 'reverse_access_confirmation_required');
  await expect(prompt).toHaveCount(1);

  for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
    const picker = page.locator('.quick-input-widget input');
    await picker.fill(name);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
    await selection;
    await expect(shell).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', `http://127.0.0.1:${fixture.cdpPort}`, '--selector', '.notification-toast'], { timeout: 25_000 });
    await writeFile(join(artifacts, `reverse-access-${scheme}-contrast.log`), stdout + stderr);
    assert(!stderr.includes('[低对比度]'), stderr);
    await page.screenshot({ path: join(artifacts, `reverse-access-${scheme}.png`) });
  }

  const changed = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/reverse-access'));
  await prompt.getByRole('button', { name: /允许反向访问|Allow reverse access/ }).click();
  assert.equal((await changed).status(), 200);
  assert.equal((await discovery(fixture.localTarget, 200)).data.target.gateway_id, fixture.localTarget.gateway_id);
  assert.equal((await discovery(fixture.transitTarget, 409)).detail.detail.capability, 'transit');

  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.gateway.connections'));
  const settings = page.locator('[data-management-page="connections"]');
  await settings.getByRole('button').filter({ has: page.getByText('C3 rgw_c3_b', { exact: true }) }).click();
  const revoked = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/reverse-access'));
  await settings.getByRole('button', { name: /撤销反向访问|Revoke reverse access/ }).click();
  assert.equal((await revoked).status(), 200);
  assert.equal((await discovery(fixture.localTarget, 409)).detail.detail.reason, 'reverse_access_blocked');
  await expect(prompt).toHaveCount(0);
} finally {
  await browser.close();
}
