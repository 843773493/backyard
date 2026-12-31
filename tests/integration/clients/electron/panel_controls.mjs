import { join, resolve } from 'node:path';
import { _electron, expect } from 'playwright/test';

const [runtime, gateway, artifacts] = process.argv.slice(2);
const app = await _electron.launch({
  executablePath: resolve('src/clients/electron/node_modules/electron/dist/electron'),
  args: ['--no-sandbox', join(runtime, 'app'), '--gateway=' + gateway], cwd: runtime,
  env: { ...process.env, BACKYARD_HOME: join(runtime, 'profile') },
});
const page = await app.firstWindow();
const command = id => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
async function verify(target, name) {
  const menu = target.getByRole('region', { name }).getByLabel('选择示例');
  await menu.click();
  await target.locator('.search-dropdown-input input').fill('第二项');
  await expect(target.getByRole('listbox').getByRole('option')).toHaveCount(1);
  await target.keyboard.press('Enter');
  await expect(menu).toContainText('第二项');
  await expect(menu).toBeFocused();
  await menu.click();
  await target.keyboard.press('Escape');
  await expect(menu).toBeFocused();
  await expect(menu).toContainText('第二项');
  await target.screenshot({ path: join(artifacts, name + '.png') });
}
try {
  await page.waitForFunction(() => !!globalThis.workbench?.commands && performance.getEntriesByName('code/didRestoreEditors').length);
  await page.evaluate(() => globalThis.registerExamplePanel());
  await command('test.examplePanel');
  await verify(page, '示例表单');
  await page.getByRole('button', { name: '新建示例' }).click();
  await verify(page, '浮层表单');
  await page.keyboard.press('Escape');
  await page.getByLabel('选择示例').first().click();
  await command('test.examplePanel.sidebar');
  await expect(page.locator('.backyard-search-dropdown')).toHaveCount(0);
  const opened = app.waitForEvent('window');
  await command('test.exampleAuxiliary');
  const auxiliary = await opened;
  await auxiliary.bringToFront();
  await verify(auxiliary, '扩展表单');
  await auxiliary.getByLabel('选择示例').click();
  await expect(auxiliary.getByRole('listbox')).toBeVisible();
  await expect(page.locator('.backyard-search-dropdown')).toHaveCount(0);
  await auxiliary.close();
  await page.bringToFront();
  await command('test.examplePanel.panel');
  await verify(page, '示例表单');
} catch (error) {
  for (const [index, win] of app.windows().entries()) await win.screenshot({ path: join(artifacts, 'failure-' + index + '.png') });
  throw error;
} finally {
  await app.close();
}
