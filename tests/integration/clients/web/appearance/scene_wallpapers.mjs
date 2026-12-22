import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { join } from 'node:path';
import { checkSceneWallpapers, openBackgroundSettings } from '../../../../support/workbench/scenarios/scene_wallpapers.mjs';
import assert from 'node:assert/strict';

const input = JSON.parse(process.env.BACKYARD_SCENE_UI_FIXTURE);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  args: ['--enable-unsafe-swiftshader'] });
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await checkSceneWallpapers(page, { ...input,
    async publishReplacement(page) {
      const result = await page.evaluate(async ({ gatewayId, replacement }) => {
        const auth = await (await fetch('/api/gateway/auth/local-credential')).json();
        const headers = { 'X-Local-Token': auth.data.token, 'Content-Type': 'application/json' };
        const operation_id = crypto.randomUUID();
        const post = async (path, data) => {
          const response = await fetch('/api/gateway/service-plugins/' + path, { method: 'POST',
            headers, body: JSON.stringify({ gateway_id: gatewayId, operation_id, ...data }) });
          if (!response.ok) throw new Error(await response.text());
          return (await response.json()).data;
        };
        let received = await post('install', { path: replacement });
        const deadline = performance.now() + 15_000;
        while (['pending', 'running'].includes(received.status) && performance.now() < deadline) {
          await new Promise(resolve => setTimeout(resolve, 100));
          received = await post('install-operation', {});
        }
        return received;
      }, input);
      assert.equal(result.status, 'succeeded', JSON.stringify(result));
    },
  });
  const requests = [];
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.includes('/wallpaper-library/')) requests.push(path);
  });
  let panel = await openBackgroundSettings(page);
  await panel.getByRole('button', { name: /^(跟随主题|Follow theme)$/i }).click();
  await expect(panel.getByRole('alert').filter({ hasText: /所选场景壁纸|selected scene wallpaper/i })).toHaveCount(0);
  const openLibrary = async () => {
    const library = panel.locator('summary').filter({ hasText: /^(场景壁纸库|Scene wallpaper library)$/ });
    if (!(await library.locator('..').getAttribute('open') !== null)) await library.click();
    return panel.getByRole('combobox', { name: /^(壁纸库来源|Wallpaper library source)$/ });
  };
  let source = await openLibrary();
  if (input.expectSteam) {
    await source.selectOption('steam');
    const steam = panel.getByRole('button', { name: /Steam scene fixture/ });
    await expect(steam).toBeVisible();
    await expect.poll(() => steam.locator('img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
  }
  await source.selectOption('manual');
  await panel.getByRole('textbox', { name: /绝对目录|Absolute directory/ }).fill(input.manualDirectory);
  const submit = panel.getByRole('button', { name: /使用目录|Use directory/ });
  await expect(submit).toBeEnabled();
  await submit.click();
  const choice = panel.getByRole('button', { name: /Manual scene fixture/ });
  await expect.poll(() => choice.locator('img').evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
  await choice.scrollIntoViewIfNeeded();
  await page.screenshot({ path: join(input.artifacts, 'wallpaper-library-manual.png') });
  assert(!requests.some(path => path.endsWith('/scene.pkg')), '浏览来源只读取缩略图');
  await choice.click();
  const root = page.locator('.monaco-workbench');
  await expect(root).toHaveClass(/backyard-theme-background/);
  await panel.getByRole('combobox', { name: /场景播放|Scene playback/ }).selectOption('motion');
  if (input.playable) {
    await expect(root.frameLocator(':scope > .backyard-scene-wallpaper.is-ready > iframe').locator('canvas')).toHaveCount(1, { timeout: 30_000 });
    await page.keyboard.press('Escape');
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeAllEditors'));
    await page.screenshot({ path: join(input.artifacts, 'wallpaper-library-applied.png') });
  } else {
    await expect(panel.getByRole('alert').filter({ hasText: /场景播放失败|could not play/i })).toBeVisible({ timeout: 30_000 });
  }
  assert(requests.some(path => /\/assets\/manual\/.*\/scene\.pkg$/.test(path)));
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(root).toHaveClass(/backyard-theme-background/);
  panel = await openBackgroundSettings(page);
  source = await openLibrary();
  await expect(source).toHaveValue('manual');
  await expect(panel.getByRole('button', { name: /Manual scene fixture/ })).toHaveAttribute('aria-pressed', 'true');
} finally {
  await browser.close();
}
