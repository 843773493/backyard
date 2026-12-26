import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { promisify } from 'node:util';
import assert from 'node:assert/strict';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { waitForPluginWorkbench, selectPluginWorkspace, pluginPackageGroup, openInstalledPlugin }
  from '../../../../support/workbench/service_plugin_controls.mjs';

const [url, workspace, artifacts, port] = process.argv.slice(2);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: [`--remote-debugging-port=${port}`] });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 940 } });
  page.setDefaultTimeout(15000);
  const command = id => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
  try {
    await page.goto(url, { waitUntil: 'domcontentloaded' });
    await waitForPluginWorkbench(page);
    await command('workbench.view.extensions');
    await selectPluginWorkspace(page, workspace);
    await openInstalledPlugin(page, pluginPackageGroup(page, 'Hook probe'), 'Hook probe', '1.0.0');
    const hooks = page.locator('.service-plugin-hooks:visible');
    await expect(hooks).toContainText('观察新建线程');
    await expect(hooks).toContainText('operation_id');
    await expect(hooks).toContainText('未授权');
    const change = async (name, state) => {
      const done = page.waitForResponse(r => r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith('/plugin-hooks'));
      await hooks.getByRole('button', { name, exact: true }).click();
      const response = await done;
      const result = await response.json();
      assert.equal(response.status(), 200, JSON.stringify(result));
      assert.equal(result.request_id, response.headers()['x-request-id']);
      assert.equal(result.data.items[0]?.state, state);
      console.log(name, state, result.request_id);
    };
    await change('授权并启用', 'enabled');
    const menu = page.locator('.quick-input-widget:visible');
    for (const [name, scheme, width] of [['Dark Modern', 'vs-dark', 1440], ['Light Modern', 'vs', 900]]) {
      const selection = command('workbench.action.selectTheme');
      await menu.locator('input').fill(name);
      await menu.locator('.monaco-list-row').filter({ hasText: name }).first().click();
      await selection;
      await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
      await page.setViewportSize({ width, height: 900 });
      await hooks.scrollIntoViewIfNeeded();
      await hooks.screenshot({ path: `${artifacts}/hooks-${scheme}.png` });
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', `http://127.0.0.1:${port}`, '--selector', '.service-plugin-hooks'], { timeout: 25000 });
      await writeFile(`${artifacts}/hooks-${scheme}.log`, stdout + stderr);
      assert(!stderr.includes('[低对比度]') && !stderr.includes('[未覆盖]'), stderr);
    }
    await change('停用', 'disabled');
    await change('撤销授权', undefined);
    await expect(hooks).toContainText('未授权');
  } catch (error) {
    await page.screenshot({ path: `${artifacts}/hooks-failure.png` });
    throw error;
  }
} finally {
  await browser.close();
}
