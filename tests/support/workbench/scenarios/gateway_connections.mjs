import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { promisify } from 'node:util';
import { expect } from 'playwright/test';

export async function verifyConnectionThemes(page, artifacts, cdpPort, { sameOrigin = false } = {}) {
  const command = id => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
  const settings = page.locator('.settings-editor:visible [data-management-page="connections"]');
  const configRow = settings.locator('.gateway-connections-list').getByRole('button').filter({ hasText: '配置连接 B' });
  const detail = settings.locator('.gateway-connection-detail');
  const scan = async (label, selector) => {
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', `http://127.0.0.1:${cdpPort}`, '--selector', selector, ...(sameOrigin ? ['--same-origin'] : [])], { timeout: 25000 });
    await writeFile(path.join(artifacts, `${label}-contrast.log`), stdout + stderr);
    assert(!stderr.includes('[低对比度]') && !stderr.includes('[未覆盖]'), stderr);
  };
  const status = page.locator('[id="backyard.status.target"]');
  const menu = page.locator('.quick-input-widget:visible');
  for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const selection = command('workbench.action.selectTheme');
    await menu.locator('input').fill(name);
    await menu.locator('.monaco-list-row').filter({ hasText: name }).first().click();
    await selection;
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
    await page.setViewportSize({ width: 900, height: 820 });
    await configRow.press('Enter');
    await expect(detail).toBeVisible();
    await expect(status).toBeVisible();
    await page.screenshot({ path: path.join(artifacts, `connections-${scheme}.png`) });
    await scan(`connections-${scheme}`, '.settings-management-body > .backyard-react-surface >> .gateway-connections-master');
    await status.locator('a').hover();
    await expect(page.locator('.monaco-hover:visible')).toContainText('管理此窗口的连接');
    await scan(`connection-hint-${scheme}`, '[id="backyard.status.target"],.monaco-hover');
    await page.screenshot({ path: path.join(artifacts, `connection-hint-${scheme}.png`) });
    await page.mouse.move(0, 0);
    await status.locator('a').press('Enter');
    await expect(menu).toContainText('配置连接 B');
    await scan(`connection-menu-${scheme}`, '[id="backyard.status.target"],.quick-input-widget');
    await page.screenshot({ path: path.join(artifacts, `connection-menu-${scheme}.png`) });
    await page.keyboard.press('Escape');
    await expect(menu).toBeHidden();
    const back = detail.locator('.gateway-connections-back');
    if (await back.isVisible()) await back.press('Enter');
    await page.setViewportSize({ width: 1450, height: 1000 });
  }
}
