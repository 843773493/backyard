import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { _electron } from 'playwright';
import { expect } from 'playwright/test';

/** 同一组设置场景可以明确指定其中一端使用隔离的 Linux 原生应用。 */
export async function launchSettingsDesktop(url, register, evidence) {
  const home = process.env.BACKYARD_SETTINGS_TEST_HOME;
  await mkdir(home, { recursive: true });
  const app = await _electron.launch({
    executablePath: process.env.BACKYARD_TEST_PACKAGED_ELECTRON,
    args: ['--no-sandbox', '--gateway=' + new URL(url).origin],
    env: { ...process.env, BACKYARD_HOME: home }, timeout: 60000,
  });
  register(() => app.close());
  evidence.desktop = await app.evaluate(({ app }) => ({
    packaged: app.isPackaged, appPath: app.getAppPath(), userData: app.getPath('userData'),
  }));
  expect(evidence.desktop.packaged).toBe(true);
  expect(evidence.desktop.appPath).toMatch(/\/resources\/app\.asar$/);
  expect(evidence.desktop.userData).toBe(join(home, 'clients/electron'));
  const page = await app.firstWindow();
  await page.waitForURL(location => location.protocol === 'http:' && location.hostname === '127.0.0.1'
    && location.pathname === '/', { waitUntil: 'domcontentloaded' });
  return page;
}
