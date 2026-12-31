import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { expect } from 'playwright/test';

const assetPath = url => new URL(url).pathname;
const packageRequests = responses => responses.filter(item => item.path.endsWith('/scene/scene.pkg'));
const readyFrame = '.monaco-workbench > .backyard-scene-wallpaper.is-ready > iframe';

async function openSession(page) {
  return page.evaluate(async () => {
    const fetchData = async (path, init) => {
      const response = await fetch(path, init);
      const body = await response.json();
      if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(body));
      return body;
    };
    const { data: { token } } = await fetchData('/api/gateway/auth/local-credential');
    const headers = { 'X-Local-Token': token, 'Content-Type': 'application/json' };
    const { data: { active_workspace: owner } } = await fetchData('/api/gateway/workspaces', { headers });
    headers['X-Backyard-Target-Gateway-Id'] = owner.gateway_id;
    headers['X-Backyard-Workspace-Id'] = owner.workspace_id;
    await fetchData('/api/v1/workspace', { headers });
    const session = await fetchData('/api/v1/sessions', {
      method: 'POST', headers, body: JSON.stringify({ title: 'Scene wallpaper acceptance', agent_id: 'default' }),
    });
    const { data: { session_id: sessionId } } = session;
    const thread = await fetchData(`/api/v1/sessions/${sessionId}/main-thread`, { headers });
    return { uri: `backyard-thread://${owner.gateway_id}/${owner.workspace_id}/${sessionId}/${thread.data.thread_id}`,
      sessionId, requestIds: [session.request_id, thread.request_id] };
  });
}

export async function openBackgroundSettings(page) {
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.appearance.open'));
  const panel = page.locator('.appearance-settings[data-management-page="appearance"]');
  await expect(panel).toBeVisible();
  return panel;
}

export async function wallpaperLibrarySource(panel) {
  const selector = panel.locator('summary').filter({ hasText: /^(场景壁纸库|Scene wallpaper library)$/ });
  if (await selector.locator('..').getAttribute('open') === null) await selector.click();
  return panel.getByRole('button', { name: /^(壁纸库来源|Wallpaper library source)$/ });
}

export async function selectWallpaperLibrary(page, panel, name) {
  const source = await wallpaperLibrarySource(panel);
  await source.click();
  const library = page.locator('.backyard-search-dropdown').getByRole('listbox');
  await library.getByRole('option', { name }).click();
  await expect(library).toBeHidden();
  await expect(source).toHaveText(name);
}

/** 页面测试只执行真实工作台操作，宿主、profile 和网络转发由调用方拥有。 */
export async function checkSceneWallpapers(page, { artifacts, playable, publishReplacement, visibility, resize }) {
  const evidence = { phase: 'startup', responses: [], samples: [], playable };
  const root = page.locator('.monaco-workbench');
  const canvas = page.frameLocator(readyFrame).locator('canvas');
  const observe = response => evidence.responses.push({ path: assetPath(response.url()), status: response.status(),
    requestId: response.headers()['x-request-id'] ?? null });
  page.on('response', observe);
  page.setDefaultTimeout(15_000);
  try {
    await expect(root).toBeVisible({ timeout: 45_000 });
    await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
    await expect(root).not.toHaveClass(/backyard-theme-background/);
    let panel = await openBackgroundSettings(page);
    const openCandidates = async () => {
      await selectWallpaperLibrary(page, panel, /^(已安装场景|Installed scene wallpapers)$/);
      const choice = panel.getByRole('button', { name: /Scene wallpaper fixture/ });
      await expect(choice).toBeVisible();
      await expect(choice.locator('img')).toHaveJSProperty('complete', true);
      return choice;
    };
    const selected = await openCandidates();
    // 首次初始化原生主题可能晚于编辑器恢复；以实际点击前的主题为基线。
    const untouchedColors = await root.evaluate(node => getComputedStyle(node).getPropertyValue('--vscode-editor-foreground'));
    assert.equal(packageRequests(evidence.responses).length, 0, '预览候选列表不读取场景包');
    assert(!evidence.responses.some(item => /sceneRenderer\.(?:html|js)$/i.test(item.path)), '静态主题不加载渲染器');

    evidence.phase = 'select';
    const started = performance.now();
    await selected.click();
    await expect(root).toHaveClass(/backyard-theme-background/);
    const previewMs = performance.now() - started;
    const preview = await root.evaluate(node => node.style.getPropertyValue('--bkyd-background-image'));
    assert.match(preview, /backyard\.test-scene\/1\.0\.0/);
    assert.equal(await root.evaluate(node => getComputedStyle(node).getPropertyValue('--vscode-editor-foreground')), untouchedColors);

    if (playable) {
      await expect(canvas).toBeVisible({ timeout: 30_000 });
      const firstFrameMs = performance.now() - started;
      assert.equal(await page.locator(readyFrame).count(), 1);
      // 设置弹层和欢迎编辑器有实色底；对真正露出的背景区域取样。
      await page.keyboard.press('Escape');
      await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeAllEditors'));
      const pixels = async () => {
        const area = await page.locator('.part.editor:not(.modal-editor-part) > .content').first().boundingBox();
        assert(area && area.width > 200 && area.height > 180);
        return page.screenshot({ clip: { x: area.x + area.width / 2, y: area.y + 100, width: 110, height: 80 } });
      };
      const a = await pixels();
      await expect.poll(async () => !(await pixels()).equals(a), { timeout: 7000 })
        .toBe(true);
      await page.screenshot({ path: join(artifacts, 'scene-wallpaper-animated.png') });
      assert.equal(packageRequests(evidence.responses).length, 1);
      panel = await openBackgroundSettings(page);
      const retained = await canvas.elementHandle();
      await panel.getByRole('combobox', { name: /^(场景适配|Scene fit)$/ }).selectOption('contain');
      await expect.poll(() => root.evaluate(node => node.style.getPropertyValue('--bkyd-background-size'))).toBe('contain');
      assert(await canvas.evaluate((node, previous) => node === previous, retained), '调整适配不重建播放器');
      if (visibility) await visibility({ page, canvas, evidence });
      if (resize) await resize({ page, canvas, evidence });
      evidence.samples.push({ previewMs, firstFrameMs });
    } else {
      await expect(panel.getByRole('alert').filter({ hasText: /场景播放失败|could not play/i })).toBeVisible({ timeout: 30_000 });
      await expect(canvas).toHaveCount(0);
    }
    evidence.phase = 'profile';
    await panel.getByRole('combobox', { name: /^(场景播放|Scene playback)$/ }).selectOption('still');
    await expect(root.locator(':scope > .backyard-scene-wallpaper')).toHaveCount(0);
    await expect(root).toHaveClass(/backyard-theme-background/);
    await page.screenshot({ path: join(artifacts, 'scene-wallpaper-static.png') });
    const beforeReload = packageRequests(evidence.responses).length;
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(root).toHaveClass(/backyard-theme-background/);
    panel = await openBackgroundSettings(page);
    await expect(panel.getByRole('combobox', { name: /^(场景播放|Scene playback)$/ })).toHaveValue('still');
    if (playable) await expect(panel.getByRole('combobox', { name: /^(场景适配|Scene fit)$/ })).toHaveValue('contain');
    assert.equal(packageRequests(evidence.responses).length, beforeReload, '静态偏好重开不加载场景包');

    evidence.phase = 'session';
    await page.keyboard.press('Escape');
    const session = await openSession(page);
    const start = performance.now();
    await page.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri, [undefined, { pinned: true }]), session.uri);
    await expect(page.locator('.new-chat-input-area').first()).toBeVisible();
    evidence.session = { ...session, usableMs: performance.now() - start };
    if (playable) await page.screenshot({ path: join(artifacts, 'scene-wallpaper-session.png') });
    await page.getByRole('tab', { name: /Scene wallpaper acceptance/ }).click({ button: 'right' });
    await expect(page.locator('.monaco-menu').last()).toBeVisible();
    await page.keyboard.press('Escape');

    if (publishReplacement) {
      evidence.phase = 'inventory-replacement';
      panel = await openBackgroundSettings(page);
      await publishReplacement(page);
      await expect(panel.getByRole('alert').filter({ hasText: /所选场景壁纸|selected scene wallpaper/i })).toBeVisible();
      await expect(root).not.toHaveClass(/backyard-theme-background/);
      await expect(canvas).toHaveCount(0);
      assert.equal(await root.evaluate(node => getComputedStyle(node).getPropertyValue('--vscode-editor-foreground')), untouchedColors);
    }
    evidence.phase = 'complete';
  } finally {
    page.off('response', observe);
    await writeFile(join(artifacts, 'scene-wallpaper-result.json'), JSON.stringify(evidence, null, 2) + '\n');
  }
}
