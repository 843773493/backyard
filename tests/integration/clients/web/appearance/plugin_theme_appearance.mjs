import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { parse as parseJsonc, modify, applyEdits } from 'jsonc-parser';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { testControl } from '../../../../support/e2e_control/browser_client.mjs';
import { openSessionTeams } from '../../../../support/workbench/session-navigation.mjs';
import { pluginScopeSelector, selectPluginScope } from '../../../../support/workbench/service_plugin_controls.mjs';
import { chooseConfigurationScope, readSavedSettings } from '../../../../support/workbench/settings.mjs';
import { previewComposerFrame } from '../composer_frame.mjs';

const input = JSON.parse(process.env.BACKYARD_THEME_UI_FIXTURE);
const result = { phase: 'initialization', pageErrors: [], samples: [], responses: [], settingsEdits: [] };
const inventoryReads = [], observations = [];
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  args: [`--remote-debugging-port=${input.cdpPort}`] });
let page, root;
const scanContrast = (name, selector) => {
  const scan = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(),
    '--cdp', `http://127.0.0.1:${input.cdpPort}`, '--selector', selector], { timeout: 30000, encoding: 'utf8' });
  if (scan.error) throw scan.error;
  assert.equal(scan.status, 0, scan.stderr);
  return writeFile(path.join(input.artifacts, `${name}-contrast.log`), scan.stdout + scan.stderr);
};
const checkpoint = async phase => {
  result.phase = phase;
  await writeFile(path.join(input.artifacts, 'theme-progress.json'), JSON.stringify(result, null, 2));
};
const choose = async (enabled, name = '雪山湖泊 · Alpine Lake') => {
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  const started = performance.now();
  await page.evaluate(() => { globalThis.themeSelectionTask = globalThis.workbench.commands.executeCommand('backyard.appearance.selectPluginTheme'); });
  const picker = page.locator('.quick-input-widget');
  await expect(picker).toBeVisible();
  const label = enabled ? name : /^(关闭插件主题|Disable Plugin Theme)$/;
  const choice = picker.locator('.quick-input-list').getByText(label, { exact: true });
  await expect(choice).toBeVisible();
  const menuMs = performance.now() - started;
  const applied = performance.now();
  await choice.click();
  await expect(picker).toBeHidden();
  await page.evaluate(async () => { await globalThis.themeSelectionTask; });
  return { menuMs, applied };
};
const state = () => root.evaluate(node => ({ background: getComputedStyle(node).backgroundImage,
  sidebar: getComputedStyle(node).getPropertyValue('--vscode-sideBar-background'),
  chat: getComputedStyle(node).getPropertyValue('--vscode-backyard-chat-requestForeground'),
  chatShadow: getComputedStyle(node).getPropertyValue('--vscode-backyard-chat-textShadow'),
  sidebarSlotBackground: getComputedStyle(node.querySelector('.part.sidebar').parentElement).backgroundColor,
  sidebarSlotBlur: getComputedStyle(node.querySelector('.part.sidebar').parentElement).backdropFilter,
  sidebarSlotTint: getComputedStyle(node.querySelector('.part.sidebar').parentElement).backgroundImage,
  materials: Object.fromEntries(['sidebar', 'chrome', 'composer', 'chatBubble', 'dialog'].map(role => [role,
    ['filter', 'tint', 'mask', 'mask-right'].map(key => getComputedStyle(node).getPropertyValue(`--backyard-theme-${role}-${key}`))])),
  materialLayerCount: node.querySelectorAll('.backyard-theme-corner-material').length,
  tabBackground: getComputedStyle(node.querySelector('.part.editor .tab.active > .tab-fill')).backgroundColor,
  chromeBlur: getComputedStyle(node.querySelector('.part.titlebar'), '::before').backdropFilter }));
const paint = async () => {
  const paintId = crypto.randomUUID();
  await root.evaluate((node, id) => {
    const style = getComputedStyle(node);
    const values = [style.backgroundImage, ...['center', 'cap', 'body', 'corner', 'edging']
      .map(role => style.getPropertyValue(`--backyard-theme-composer-ornament-${role}`)),
      style.getPropertyValue('--backyard-theme-button-texture-default'),
      style.getPropertyValue('--backyard-theme-button-texture-composer-primary-action')];
    const urls = new Set(values.flatMap(value => [...value.matchAll(/url\("([^"]+)"\)/g)].map(match => match[1])));
    Promise.all([...urls].map(async url => {
      const image = new Image();
      image.src = url;
      await image.decode();
    })).then(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
      .then(() => { globalThis.themePaint = { id }; }, error => { globalThis.themePaint = { id, error: String(error) }; });
  }, paintId);
  const completed = await page.waitForFunction(id => globalThis.themePaint?.id === id && globalThis.themePaint,
    paintId, { timeout: 15000 });
  const frame = await completed.jsonValue();
  assert.equal(frame.error, undefined, frame.error);
};
const selectBaseTheme = async (name, scheme) => {
  // 编辑器恢复可先于内置主题扩展注册完成；原生选择器打开时固定候选列表。
  await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
  const selected = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
  const picker = page.locator('.quick-input-widget input');
  await expect(picker).toBeVisible();
  await picker.fill(name);
  await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
  await selected;
  await expect(root).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
};
const colorsAt = locator => locator.evaluate(node => {
  const bounds = node.getBoundingClientRect().toJSON();
  const { color, borderBottomColor, outlineColor, outlineStyle } = getComputedStyle(node);
  const backgrounds = [];
  for (let ancestor = node; ancestor; ancestor = ancestor.parentElement ?? ancestor.getRootNode().host) {
    const { backgroundColor, backgroundImage } = getComputedStyle(ancestor);
    if (backgroundColor !== 'rgba(0, 0, 0, 0)' || backgroundImage !== 'none') {
      backgrounds.push({ backgroundColor, backgroundImage });
    }
  }
  return { text: node.textContent.trim(), color, borderBottomColor, outlineColor, outlineStyle, backgrounds, bounds };
});
function contrast({ color, backgrounds }) {
  const rgb = css => {
    const channels = css.match(/[\d.]+/g).map(Number);
    return css.startsWith('color(srgb ') ? channels.map((value, index) => index < 3 ? value * 255 : value) : channels;
  };
  let mixture = [0, 0, 0];
  let coverage = 0;
  for (const { backgroundColor, backgroundImage } of backgrounds) {
    assert.equal(backgroundImage, 'none', '文字应位于可核验的阅读或浮层底面上');
    const [r, g, b, opacity = 1] = rgb(backgroundColor);
    const alpha = (1 - coverage) * opacity;
    mixture = mixture.map((value, index) => value + [r, g, b][index] * alpha);
    coverage += alpha;
    if (coverage >= 0.999) break;
  }
  assert(coverage >= 0.999, '未找到不透出壁纸的可读底面');
  const luminance = channels => channels.map(value => {
    const srgb = value / 255;
    return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
  }).reduce((sum, channel, index) => sum + channel * [0.2126, 0.7152, 0.0722][index], 0);
  const [red, green, blue, opacity = 1] = rgb(color);
  const foreground = [red, green, blue].map((channel, index) => channel * opacity + mixture[index] * (1 - opacity));
  const [low, high] = [luminance(foreground), luminance(mixture)].sort((a, b) => a - b);
  return (high + 0.05) / (low + 0.05);
}
const captureEditorColors = async () => {
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', 'test.md'));
  const quick = page.locator('.quick-input-list');
  await quick.locator('[data-quick-input-id^="backyard-file:"]').filter({ hasText: 'test.md' }).click();
  const editor = page.locator('.editor-instance .monaco-editor:visible');
  const background = editor.locator('.monaco-editor-background').first();
  await expect(editor.locator('.view-lines')).toContainText('统一测试工作区');
  await expect(background).toHaveCSS('background-color', 'rgb(255, 255, 255)');
  const file = page.locator('.breadcrumbs-control:visible .monaco-breadcrumb-item').filter({ hasText: 'test.md' });
  await file.click();
  const picker = page.locator('.monaco-breadcrumbs-picker:visible');
  await expect(picker.locator('.monaco-list')).toBeVisible();
  const ordinary = picker.locator('.monaco-list-row:not(.focused, .selected) .label-name').first();
  const focused = picker.locator('.monaco-list-row.focused .label-name');
  await expect(ordinary).toBeVisible();
  await expect(focused).toBeVisible();
  result.editorColors = { ordinary: await colorsAt(ordinary), focused: await colorsAt(focused) };
  for (const sample of Object.values(result.editorColors)) {
    sample.contrast = contrast(sample);
    assert(sample.contrast >= 4.5, `面包屑 ${sample.text} 对比度 ${sample.contrast.toFixed(2)}:1`);
  }
  await expect(picker.locator('.monaco-list-rows')).toHaveCSS('background-color', 'rgb(18, 55, 71)');
  await page.keyboard.press('Escape');
  await expect(picker).toBeHidden();
  await selectBaseTheme('Dark Modern', 'vs-dark');
  await expect(background).toHaveCSS('background-color', 'rgb(31, 31, 31)');
  await selectBaseTheme('Light Modern', 'vs');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
};
const inspectTitlebarMenu = async name => {
  const titlebar = page.locator('.part.titlebar');
  const menubar = titlebar.getByRole('menubar');
  const help = menubar.getByRole('menuitem', { name: /^(帮助|Help)$/ });
  if (!await help.isVisible()) await menubar.getByRole('menuitem', { name: /^(更多|More)$/ }).click();
  await help.click();
  const about = page.getByRole('menuitem', { name: /^(关于|About) Backyard$/ });
  await about.click({ trial: true });
  const ratio = contrast(await colorsAt(about));
  assert(ratio >= 4.5, `关于菜单项的对比度 ${ratio}`);
  result[name] = { contrast: ratio, direct: await help.evaluate(node => node.classList.contains('menubar-menu-button')) };
  await scanContrast(name, '.menubar-menu-items-holder');
  await page.screenshot({ path: path.join(input.artifacts, `${name}.png`) });
  await about.click();
  const dialog = page.getByRole('dialog').filter({ hasText: 'Backyard' });
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(about).toBeHidden();
};
const capturePluginSurfaces = async () => {
  await selectBaseTheme('Light Modern', 'vs');
  const first = await choose(true);
  await expect(root).toHaveClass(/backyard-plugin-theme/);
  await expect(root).toHaveCSS('background-image', /\/theme-packages\//);
  await paint();
  result.firstApply = { menuMs: first.menuMs, elapsedMs: performance.now() - first.applied };
  if (!input.performanceBaseline) {
    const welcome = page.locator('.backyard-welcome:visible');
    await expect(welcome.getByRole('heading', { name: 'Backyard', exact: true })).toBeVisible();
    result.welcomeSurface = await Promise.all([
      colorsAt(welcome.getByRole('heading', { name: 'Backyard', exact: true })),
      colorsAt(welcome.getByRole('button', { name: /模型与 Provider|Models and Providers/ }).locator('span').last()),
    ]);
    for (const sample of result.welcomeSurface) {
      sample.contrast = contrast(sample);
      assert(sample.contrast >= 4.5, `${sample.text} 对比度 ${sample.contrast.toFixed(2)}:1`);
    }
    await captureEditorColors();
  }
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const plugins = page.locator('.service-plugin-packages-view');
  const scope = pluginScopeSelector(page);
  await scope.click();
  const dropdown = page.locator('.backyard-search-dropdown');
  const option = dropdown.getByRole('option').first();
  await expect(option).toBeVisible();
  const measurements = result.pluginSurfaces = { ordinary: await colorsAt(option) };
  await option.hover();
  measurements.hover = await colorsAt(option);
  await page.mouse.move(0, 0);
  await expect(dropdown.getByRole('listbox')).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(option).toHaveClass(/is-active/);
  measurements.focused = await colorsAt(option);
  await page.screenshot({ path: path.join(input.artifacts, 'light-plugin-scope-open.png') });
  await page.keyboard.press('Escape');
  await expect(dropdown).toBeHidden();
  await expect(scope).toBeFocused();
  await scope.press('Enter');
  await expect(dropdown).toBeVisible();
  await dropdown.getByRole('option', { name: /^(Gateway 配置|Gateway Configuration)$/ }).click();
  await expect(dropdown).toBeHidden();
  await plugins.locator('[data-package-id="backyard.alpine-lake"][data-plugin-id="alpine-lake"] .name').dblclick();
  const details = page.locator('.service-plugin-editor[data-package-id="backyard.alpine-lake"]');
  const heading = details.getByRole('heading', { level: 1 });
  const overviewTab = details.getByText(/^(详细信息|Details)$/);
  const contributionsTab = details.getByText(/^(功能贡献|Feature Contributions)$/);
  await expect(heading).toBeVisible();
  if (!input.performanceBaseline) {
    await inspectTitlebarMenu('alpine-titlebar-menu-light');
    const viewport = page.viewportSize();
    await page.setViewportSize({ width: 1560, height: viewport.height });
    await selectBaseTheme('Dark Modern', 'vs-dark');
    await inspectTitlebarMenu('alpine-titlebar-menu-dark');
    await page.setViewportSize(viewport);
    await selectBaseTheme('Light Modern', 'vs');
  }
  measurements.details = await Promise.all([
    colorsAt(heading), colorsAt(overviewTab), colorsAt(contributionsTab),
    colorsAt(details.locator('.service-plugin-owner').first()),
  ]);
  const detailsPane = page.locator('.editor-instance').filter({ has: details });
  const paneBackdrop = (await colorsAt(detailsPane)).backgrounds[0];
  assert.deepEqual(paneBackdrop, measurements.details[0].backgrounds[0], '插件详情正文和两侧留白应处在同一阅读底面');
  await page.screenshot({ path: path.join(input.artifacts, 'light-plugin-details.png') });
  await contributionsTab.click();
  const contribution = details.locator('.service-plugin-document:visible');
  await expect(contribution).toBeVisible();
  measurements.contributions = await Promise.all([colorsAt(overviewTab), colorsAt(contributionsTab)]);
  await page.screenshot({ path: path.join(input.artifacts, 'light-plugin-contributions.png') });
  if (input.performanceBaseline !== true) {
    for (const item of [measurements.ordinary, measurements.hover, measurements.focused,
      ...measurements.details, ...measurements.contributions]) {
      item.contrast = contrast(item);
      assert(item.contrast >= 4.5, `${item.text} 对比度 ${item.contrast.toFixed(2)}:1`);
    }
    await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('backyard.gateway.connections'); });
    const settings = page.locator('.settings-editor.backyard-settings:visible');
    const local = settings.locator('.gateway-settings-local strong');
    const connectionHelp = settings.locator('.gateway-connection-detail > p').last();
    await expect(local).toBeVisible();
    await expect(connectionHelp).toBeVisible();
    measurements.settings = await Promise.all([colorsAt(local), colorsAt(connectionHelp)]);
    for (const sample of measurements.settings) {
      sample.contrast = contrast(sample);
      assert(sample.contrast >= 4.5, `${sample.text} 对比度 ${sample.contrast.toFixed(2)}:1`);
    }
    await page.screenshot({ path: path.join(input.artifacts, 'light-plugin-settings.png') });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
    await expect(details).toBeVisible();

    // 设置浮层叠在插件正文之上，不能继承普通标签页的透明底面。
    await choose(true, '通透 · Clear');
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.appearance.open'));
    const modalSettings = page.locator('.modal-editor-part:visible .editor-container').filter({ has: settings });
    await expect(modalSettings).toHaveCSS('background-color', 'rgb(20, 38, 50)');
    assert(contrast(await colorsAt(modalSettings.locator('.appearance-settings-group h3').first())) >= 4.5, '模态设置正文必须可读');
    await page.screenshot({ path: path.join(input.artifacts, 'clear-modal-settings.png') });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('settings.action.search'));
    await page.keyboard.insertText('@id:editor.inlayHints.fontSize');
    const description = modalSettings.locator('.setting-item-markdown').filter({ has: page.getByText('5', { exact: true }) });
    const settingLink = description.getByRole('link');
    await settingLink.hover();
    const settingColors = await Promise.all([description.locator('code'), settingLink].map(colorsAt));
    measurements.markdownContrast = settingColors.map(contrast);
    assert(measurements.markdownContrast.every(ratio => ratio >= 4.5), '原生设置中的代码和悬停链接必须可读');
    await page.screenshot({ path: path.join(input.artifacts, 'clear-settings-markdown.png') });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('settings.action.search'));
    await page.keyboard.press('ControlOrMeta+A');
    await page.keyboard.insertText('@id:editor.minimap.enabled');
    // 默认选中的原生复选框不能用浅底绘制浅色勾号。
    const checkbox = modalSettings.getByRole('checkbox', { name: 'editor.minimap.enabled', exact: true });
    await expect(checkbox).toBeChecked();
    measurements.checkboxContrast = contrast(await colorsAt(checkbox));
    assert(measurements.checkboxContrast >= 3, '勾选标记与复选框底色必须可辨');
    const filter = modalSettings.getByRole('button', { name: /^(筛选器设置|Filter Settings)$/ });
    await filter.focus();
    await filter.click();
    const menu = page.locator('.monaco-menu:visible');
    const ordinaryFilter = menu.getByRole('menuitem').first().locator('.action-label');
    const ordinaryContrast = contrast(await colorsAt(ordinaryFilter));
    await page.keyboard.press('ArrowDown');
    const focusedFilter = menu.locator('.action-menu-item:focus .action-label');
    measurements.filterContrast = [ordinaryContrast, contrast(await colorsAt(focusedFilter))];
    assert(measurements.filterContrast.every(ratio => ratio >= 4.5), '设置筛选菜单的普通与焦点项必须可读');
    await page.keyboard.press('Escape');
    await expect(menu).toBeHidden();
    await expect(filter).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(modalSettings).toBeHidden();
    await expect(details).toBeVisible();
    measurements.clearModal = true;
    await choose(true);
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));

    const inventoryPath = '**/api/gateway/service-plugins/inventory';
    const failInventory = route => route.abort();
    const themeName = plugins.locator('[data-package-id="backyard.alpine-lake"][data-plugin-id="alpine-lake"] .name');
    const placeholder = page.locator('.monaco-editor-pane-placeholder:visible');
    const placeholderText = placeholder.locator('.editor-placeholder-label-container');
    const feedback = plugins.locator('.service-plugin-feedback');
    const retryName = /^(重试|Retry)$/;
    const retry = feedback.getByRole('button', { name: retryName });
    await page.route(inventoryPath, failInventory);
    try {
      await themeName.dblclick();
      await expect(placeholderText).toBeVisible();
      await page.getByRole('button', { name: /^(刷新插件包|Refresh Plugin Packages)$/ }).click();
      await expect(feedback).toBeVisible();
      measurements.inventoryFailure = await Promise.all([
        feedback.locator('span').first(), feedback.getByRole('button', { name: /^(复制安全诊断|Copy safe diagnostics)$/ }), retry,
        placeholderText, placeholder.getByRole('button', { name: retryName }),
      ].map(colorsAt));
      for (const sample of measurements.inventoryFailure) {
        sample.contrast = contrast(sample);
        assert(sample.contrast >= 4.5, `${sample.text} 对比度 ${sample.contrast.toFixed(2)}:1`);
      }
      await page.screenshot({ path: path.join(input.artifacts, 'light-plugin-inventory-failure.png') });
    } finally {
      await page.unroute(inventoryPath, failInventory);
    }
    await retry.click();
    await expect(feedback).toBeHidden();
    await expect(themeName).toBeVisible();
    await placeholder.getByRole('button', { name: retryName }).click();
    await expect(heading).toBeVisible();
  }
  await choose(false);
  await selectBaseTheme('Dark Modern', 'vs-dark');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
};
try {
  page = await browser.newPage({ viewport: { width: 1268, height: 794 }, deviceScaleFactor: 1.25 });
  root = page.locator('.monaco-workbench');
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('response', response => {
    if (new URL(response.url()).pathname.includes('/theme-packages/')) {
      result.responses.push({ url: response.url(), status: response.status(), requestId: response.headers()['x-request-id'] });
    }
  });
  page.on('requestfinished', request => {
    if (new URL(request.url()).pathname !== '/api/gateway/service-plugins/inventory') return;
    observations.push((async () => {
      const response = await request.response();
      const body = await response.body();
      const payload = JSON.parse(body.toString());
      inventoryReads.push({ elapsedMs: request.timing().responseEnd, bytes: body.length, status: response.status(),
        requestedGatewayId: JSON.parse(request.postData()).gateway_id,
        packageIds: payload.data.packages.map(item => item.manifest.package_id),
        requestId: payload.request_id, headerRequestId: response.headers()['x-request-id'] });
    })());
  });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  // 冷启动先等待已有还原标记，再检查壳可见；不把通用 locator 的 5s 默认值当启动性能预算。
  const startupStarted = performance.now();
  await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
  await expect(root).toBeVisible();
  result.startupMs = performance.now() - startupStarted;
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  result.phase = 'plugin-surface-contrast';
  await capturePluginSurfaces();
  result.phase = 'session-creation';
  const created = await page.evaluate(async () => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const auth = { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json' };
    const workspaces = await (await fetch('/api/gateway/workspaces', { headers: auth })).json();
    const owner = workspaces.data.active_workspace;
    const response = await fetch('/api/v1/sessions', { method: 'POST', headers: { ...auth,
      'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id },
      body: JSON.stringify({ title: '雪山湖泊主题预览', agent_id: 'default' }) });
    return { status: response.status, body: await response.json(), requestId: response.headers.get('X-Request-ID'), owner };
  });
  assert.equal(created.status, 200, JSON.stringify(created));
  assert.equal(created.body.request_id, created.requestId);
  result.sessionId = created.body.data.session_id;
  const previewTab = page.getByRole('tab', { name: /雪山湖泊主题预览/ });
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.sessions.refresh'));
  // 外观验收经原生资源入口打开固定标签，不依赖导航树刷新与点击之间的时序。
  await page.evaluate(async ({ owner, sessionId }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(`/api/v1/sessions/${sessionId}/main-thread`, { headers: {
      'X-Local-Token': credential.data.token, 'X-Backyard-Target-Gateway-Id': owner.gateway_id,
      'X-Backyard-Workspace-Id': owner.workspace_id } });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(body));
    const uri = `backyard-thread://${owner.gateway_id}/${owner.workspace_id}/${sessionId}/${body.data.thread_id}`;
    await globalThis.workbench.commands.executeCommand('_workbench.open', uri, [undefined, { pinned: true }]);
  }, { owner: created.owner, sessionId: result.sessionId });
  await expect(page.locator('.new-chat-input-area')).toBeVisible();
  // 完整页面初始化完成后取得原配色，避免将启动占位色当作恢复基准。
  const initial = result.initial = await state();
  await expect(root).not.toHaveClass(/backyard-plugin-theme/);
  assert.equal(initial.materialLayerCount, 0, '内置主题在用户选择前不应生效');
  // 普通回归验证往返切换；性能基线才需要重复采样估算分位数。
  for (let index = 0; index < (input.performanceBaseline ? 10 : 2); index++) {
    for (const enabled of [true, false]) {
      const started = performance.now();
      const sample = await choose(enabled);
      if (enabled) {
        await expect(root).toHaveCSS('background-image', /\/theme-packages\//);
        await expect(root).toHaveClass(/backyard-theme-composer-ornament/);
      } else {
        await expect(root).not.toHaveClass(/backyard-plugin-theme/);
        await expect(root).toHaveCSS('background-image', initial.background);
      }
      await paint();
      result.samples.push({ enabled, elapsedMs: performance.now() - started,
        appliedMs: performance.now() - sample.applied, menuMs: sample.menuMs });
    }
  }
  const summary = values => {
    const ordered = [...values].sort((a, b) => a - b);
    return { count: ordered.length, p95Ms: ordered[Math.ceil(ordered.length * 0.95) - 1], maxMs: ordered.at(-1) };
  };
  result.timing = {
    apply: summary(result.samples.filter(sample => sample.enabled).map(sample => sample.appliedMs)),
    close: summary(result.samples.filter(sample => !sample.enabled).map(sample => sample.appliedMs)),
    menu: summary(result.samples.map(sample => sample.menuMs)),
  };
  if (input.performanceBaseline) {
    result.phase = 'performance-baseline-complete';
    await Promise.all(observations);
    result.inventoryReads = inventoryReads;
  } else {
  result.phase = 'standalone-entrypoints';
  const standalone = await browser.newContext({ permissions: ['clipboard-read', 'clipboard-write'] });
  try {
    const startup = await standalone.newPage();
    const blocker = route => route.abort();
    await startup.route('**/out/main.js', blocker);
    await startup.goto(input.baseUrl);
    const diagnostic = startup.locator('#startup-error');
    await diagnostic.locator('summary').click();
    await expect(diagnostic.locator('pre')).toContainText('/out/main.js');
    await diagnostic.getByRole('button', { name: '复制安全诊断', exact: true }).click();
    assert.equal(await startup.evaluate(() => navigator.clipboard.readText()), await diagnostic.locator('pre').textContent());
    const callback = await standalone.newPage();
    const callbackUrl = new URL('/mcp-oauth-callback.html?code=fixture-code&state=fixture-state', input.baseUrl);
    await callback.goto(callbackUrl.href);
    await expect(callback.getByRole('alert')).toContainText('原授权窗口已不可达');
    assert.equal(new URL(callback.url()).search, '');
    const colors = [];
    for (const colorScheme of ['light', 'dark']) {
      await Promise.all([startup.emulateMedia({ colorScheme }), callback.emulateMedia({ colorScheme })]);
      const startupColors = colorsAt(diagnostic.locator('pre'));
      const callbackColors = callback.getByRole('alert').evaluate(node => {
        // 独立回调使用浏览器画布，文档元素本身没有绘制底色。
        const canvas = document.createElement('span');
        canvas.style.backgroundColor = 'Canvas';
        node.append(canvas);
        const sample = { color: getComputedStyle(node).color,
          backgrounds: [{ backgroundColor: getComputedStyle(canvas).backgroundColor, backgroundImage: 'none' }] };
        canvas.remove();
        return sample;
      });
      colors.push({ colorScheme, startup: await startupColors, callback: await callbackColors });
      assert(contrast(colors.at(-1).startup) >= 4.5);
      assert(contrast(colors.at(-1).callback) >= 4.5);
    }
    assert.notEqual(colors[0].callback.color, colors[1].callback.color);
    await startup.bringToFront();
    await startup.unroute('**/out/main.js', blocker);
    await diagnostic.getByRole('button', { name: '重试', exact: true }).click();
    await startup.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
    await expect(startup.locator('.monaco-workbench')).toBeVisible();
    await startup.evaluate(url => {
      window.callbackReceipt = new Promise(resolve => window.addEventListener('message', event => {
        if (event.origin === location.origin && event.data?.type === 'backyard-mcp-oauth-callback:v1') resolve(event.data);
      }));
      window.open(url);
    }, callbackUrl.href);
    const receipt = await startup.waitForFunction(async () => await window.callbackReceipt, undefined, { timeout: 5000 });
    assert.deepEqual(await receipt.jsonValue(), { type: 'backyard-mcp-oauth-callback:v1', code: 'fixture-code', state: 'fixture-state' });
    result.standaloneEntrypoints = { colors, startupRetry: true, callbackDelivered: true, orphanCallback: true };
  } finally { await standalone.close(); }
  const saveAppearance = async (update, settingsEditor, nativeSettings = {}) => {
    const read = async () => (await readSavedSettings(page))['/User/settings.json'];
    const original = await read();
    assert.equal(typeof original, 'string', '缺少用户设置正文');
    await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.openSettingsJson'); });
    const editor = page.locator('.editor-group-container.active .monaco-editor:visible').last();
    await editor.locator('.view-lines').click();
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    const current = parseJsonc(original)['backyard.appearance'] ?? {};
    let edited = applyEdits(original, modify(original, ['backyard.appearance'], update(current), {}));
    if (settingsEditor !== undefined) edited = applyEdits(edited, modify(edited, ['workbench.settings.editor'], settingsEditor, {}));
    for (const [key, value] of Object.entries(nativeSettings)) edited = applyEdits(edited, modify(edited, [key], value, {}));
    const marker = `theme-settings-edit-${result.settingsEdits.length + 1}`;
    edited += `\n// ${marker}\n`;
    const evidence = { original, edited };
    result.settingsEdits.push(evidence);
    // 走原生粘贴，避免合成键入触发 JSON 编辑器的自动补括号。
    await page.evaluate(value => navigator.clipboard.writeText(value), edited);
    await page.keyboard.press('ControlOrMeta+A');
    await page.keyboard.press('ControlOrMeta+V');
    await expect(editor.locator('.view-lines')).toContainText(marker);
    await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.files.save'); });
    // 以实际保存的原文为证据，不为每次编辑再复制两遍剪贴板。
    await expect.poll(async () => (evidence.actual = await read())?.replaceAll('\r\n', '\n'))
      .toBe(edited.replaceAll('\r\n', '\n'));
    await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'); });
  };
  result.phase = 'select';
  await choose(true);
  await expect(root).toHaveClass(/backyard-plugin-theme/);
  const active = await state();
  assert(active.background.includes('/theme-packages/' + input.gatewayId + '/'));
  await expect(root).toHaveCSS('background-position', '50% 50%, 0% 50%');
  assert.notEqual(active.sidebar, initial.sidebar);
  assert(active.chat.includes('102a39') || active.chat.includes('16, 42, 57'));
  await expect(root.locator(':scope > .monaco-grid-view')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  result.phase = 'real-message-surfaces';
  const thread = page.locator(`section.backyard-thread[data-session-id="${result.sessionId}"]`);
  const replies = ['你好，雪山湖泊主题已准备好。', '普通正文里的 `grep` 应该清晰。\n\n```sh\nrg --files\n```',
    '好的，保留通透感，同时保证文字清晰。', '队列执行完成，`grep` 仍然清晰。'];
  const planned = await testControl({ action: 'plan_chat', session_id: result.sessionId, thread_id: await thread.getAttribute('data-thread-id'),
    model: 'theme-preview', url: input.modelUrl, responses: replies.map((text, index) => ({ response_id: `theme-preview-${index}`,
      deltas: [{ role: 'assistant', content: text }], finish_reason: 'stop' })) });
  for (const [index, text] of ['你好，看看这套主题。', '输入区和消息要清楚。'].entries()) {
    await thread.getByTestId('composer-input').fill(text);
    await thread.getByTestId('composer-send').click();
    await expect(thread.locator('.chat-response-bubble').filter({ hasText: index === 0 ? replies[0] : 'rg --files' })).toBeVisible({ timeout: 60000 });
    await expect(thread.locator('#interruptButton')).toBeHidden({ timeout: 60000 });
  }
  const codeContrast = async () => {
    const ratios = await Promise.all(['code:not(pre code)', 'pre code'].map(async selector =>
      contrast(await colorsAt(thread.locator(`.chat-response-bubble.chat-markdown ${selector}`).last()))));
    assert(ratios.every(ratio => ratio >= 4.5), `Markdown 行内代码与代码块的对比度 ${ratios}`);
    return ratios;
  };
  result.alpineMarkdownContrast = await codeContrast();
  const threadSurface = `section.backyard-thread[data-session-id="${result.sessionId}"] > .backyard-react-surface`;
  const queue = thread.locator('[data-status-section="queue"]');
  await testControl({ action: 'arm', operation_id: planned[2], phase: 'model.response_ready' });
  try {
    const inputBox = thread.getByTestId('composer-input');
    await inputBox.fill('保留通透感。');
    await inputBox.press('Enter');
    await testControl({ action: 'acknowledged', operation_id: planned[2], phase: 'model.response_ready' });
    await inputBox.fill('队列与输入框应紧贴。');
    await thread.getByTestId('composer-send').press('Shift+F10');
    await page.getByRole('menuitem', { name: '排队', exact: true }).press('Enter');
    const verifyLayout = async () => {
      const layout = await queue.evaluate(trigger => {
        const panel = trigger.closest('[data-testid="thread-status"]');
        const conversation = panel.closest('.native-thread-conversation');
        const footer = conversation.querySelector('footer.composer');
        const input = footer.querySelector('.new-chat-input-area');
        const backdrop = footer.querySelector('.composer-ornament-backdrop');
        const transcript = conversation.querySelector('.chat-transcript');
        const style = getComputedStyle(backdrop);
        const layer = { zIndex: style.zIndex, pointerEvents: style.pointerEvents,
          centerImage: getComputedStyle(backdrop, '::after').backgroundImage };
        const measure = () => [input.getBoundingClientRect().toJSON(), footer.getBoundingClientRect().toJSON(),
          conversation.scrollWidth, conversation.scrollHeight, transcript.scrollWidth, transcript.scrollHeight];
        const decorated = measure();
        backdrop.style.display = 'none';
        const plain = measure();
        backdrop.style.removeProperty('display');
        return { gap: decorated[0].top - panel.getBoundingClientRect().bottom, layer, decorated, plain };
      });
      assert(layout.gap >= 0 && layout.gap <= 4, `状态栏离输入框 ${layout.gap}px`);
      assert.equal(layout.layer.zIndex, '-1');
      assert.equal(layout.layer.pointerEvents, 'none');
      assert.match(layout.layer.centerImage, /\/ornament\/center/);
      assert.deepEqual(layout.decorated, layout.plain, '顶部贴图改变了布局或滚动范围');
      return layout.gap;
    };
    await expect(queue).toBeVisible();
    await expect(queue).toHaveAttribute('aria-expanded', 'true');
    await queue.click();
    await paint();
    await page.mouse.move(page.viewportSize().width - 20, 55);
    await page.screenshot({ path: path.join(input.artifacts, 'alpine-composer-status.png') });
    result.alpineStatusGap = [await verifyLayout()];
    await queue.click();
    await expect(thread.locator('[data-status-panel="queue"]')).toBeVisible();
    await page.setViewportSize({ width: 820, height: 650 });
    result.alpineStatusGap.push(await verifyLayout());
    await page.screenshot({ path: path.join(input.artifacts, 'alpine-composer-status-narrow.png') });
  } finally {
    await page.setViewportSize({ width: 1268, height: 794 });
    await testControl({ action: 'release', operation_id: planned[2], phase: 'model.response_ready' });
  }
  await expect(thread.locator('.chat-response-bubble').filter({ hasText: '队列执行完成' })).toBeVisible({ timeout: 60000 });
  await expect(thread.locator('#interruptButton')).toBeHidden({ timeout: 60000 });
  await scanContrast('alpine-composer', `${threadSurface} >> .native-thread-conversation`);
  await choose(true, '通透 · Clear');
  await expect(thread.locator('.chat-response-bubble.chat-markdown code').last()).toHaveCSS('background-color', 'rgb(20, 38, 50)');
  result.clearMarkdownContrast = await codeContrast();
  await scanContrast('clear-markdown', `${threadSurface} >> .chat-markdown`);
  await choose(true);
  await paint();
  await expect(thread.locator('.chat-user-bubble').first()).toHaveCSS('border-radius', '20px');
  await expect(thread.locator('.chat-user-bubble').first()).toHaveCSS('color', 'rgb(16, 42, 57)');
  await expect(thread.locator('.chat-response-bubble').first()).toHaveCSS('color', 'rgb(242, 248, 252)');
  await expect(page.locator('.part.titlebar')).toHaveCSS('backdrop-filter', 'none');
  assert.equal((await state()).chromeBlur, 'blur(3px) saturate(1.1)');
  const sidebarSlot = page.locator('.split-view-view').filter({ has: page.locator(':scope > .part.sidebar') });
  await expect(sidebarSlot).toHaveCSS('backdrop-filter', 'none');
  await expect(sidebarSlot).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(sidebarSlot).toHaveCSS('background-image', 'none');
  const material = page.locator('.backyard-theme-corner-material.primary');
  await expect(material).toHaveCSS('backdrop-filter', 'blur(16px) saturate(1.1)');
  await expect(material).toHaveCSS('mask-image', /data:image\/svg\+xml/);
  await expect(material).toHaveCSS('mask-size', '100% 100%');
  await expect(material).toHaveCSS('mask-mode', 'luminance');
  const appliedMask = await material.evaluate(node => getComputedStyle(node).mask);
  await expect(material).toHaveCSS('background-image', /linear-gradient\(.*0%.*50%.*100%\)/);
  await expect(page.locator('.part.sidebar')).toHaveCSS('backdrop-filter', 'none');
  await expect(page.locator('.part.sidebar')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(page.locator('.part.sidebar')).toHaveCSS('background-image', 'none');
  await expect(page.locator('.native-session-navigation .agent-sessions-panel')).toHaveCSS('backdrop-filter', 'none');
  await expect(page.locator('.native-session-navigation .agent-sessions-panel')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(page.locator('.part.sidebar .pane').first()).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(page.locator('.part.activitybar')).toHaveCSS('background-image', 'none');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('backdrop-filter', 'blur(3px) saturate(1.2)');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('background-image', /linear-gradient\(.*0%.*50%.*100%\)/);
  await expect(thread.locator('.chat-user-bubble').first()).toHaveCSS('background-image', /linear-gradient\(.*0%.*50%.*100%\)/);
  const firstReply = thread.locator('.chat-response-bubble').first();
  await expect(firstReply).toHaveCSS('background-image', 'none');
  await expect(firstReply).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(firstReply).toHaveCSS('border-width', '0px');
  await expect(firstReply).toHaveCSS('backdrop-filter', 'none');
  await expect(thread).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  {
    const openAppearance = () => page.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.appearance.open"));
    const closeThemeSettings = () => page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeModalEditor"));
    await openAppearance();
    const appearance = page.locator(".appearance-settings:visible");
    const display = appearance.getByText("显示参数", { exact: true });
    if (await display.locator("..").getAttribute("open") === null) await display.click();
    const applyDisplay = appearance.getByRole("button", { name: "应用显示参数", exact: true });
    const wallpaperBlur = appearance.getByRole('slider', { name: '背景模糊', exact: true });
    const readingBlur = appearance.getByRole('slider', { name: '会话阅读毛玻璃', exact: true });
    const preview = appearance.locator('.appearance-background-preview');
    const setBlur = async (slider, value) => {
      await slider.focus();
      await slider.press('Home');
      for (let step = 0; step < value; step++) await slider.press('ArrowRight');
      await expect(slider).toHaveValue(String(value));
    };
    await setBlur(wallpaperBlur, 4);
    await setBlur(readingBlur, 8);
    await expect.poll(() => preview.evaluate(node => getComputedStyle(node, '::before').filter)).toBe('blur(4px)');
    await expect(preview.getByText('会话正文预览')).toHaveCSS('backdrop-filter', 'blur(8px)');
    await expect(preview.getByText('会话正文预览')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await expect(root).not.toHaveClass(/backyard-theme-background-blur/);
    await applyDisplay.click();
    await expect(root).toHaveClass(/backyard-theme-background-blur/);
    await expect(root).toHaveClass(/backyard-theme-reading-blur/);
    await expect.poll(() => root.evaluate(node => getComputedStyle(node, '::before').filter)).toBe('blur(4px)');
    await scanContrast('appearance-reading-glass', '.settings-editor.backyard-settings .backyard-react-surface >> .appearance-display');
    await appearance.locator('.appearance-section[data-appearance-anchor="display"]').screenshot({
      path: path.join(input.artifacts, 'appearance-reading-glass.png'),
    });
    await closeThemeSettings();
    await previewTab.click();
    const editorContent = page.locator('.part.editor > .content').first();
    await expect.poll(() => editorContent.evaluate(node => getComputedStyle(node, '::before').backdropFilter)).toBe('blur(8px)');
    await expect(thread).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await openAppearance();
    if (await display.locator('..').getAttribute('open') === null) await display.click();
    await expect(readingBlur).toHaveValue('8');
    await setBlur(wallpaperBlur, 0);
    await setBlur(readingBlur, 0);
    await applyDisplay.click();
    await expect(root).not.toHaveClass(/backyard-theme-(background|reading)-blur/);
    await closeThemeSettings();
    await expect(thread).toBeVisible();
    result.readingGlass = "preview, apply, shared editor filter, restore";
  }
  const threadBackdrop = (await colorsAt(thread.locator('.native-thread-picker'))).backgrounds[0];
  assert.equal(threadBackdrop.backgroundImage, active.background, '会话标题与壁纸之间不应有额外的遮挡底面');
  const activityColors = await colorsAt(thread.locator('.chat-activity-summary').first());
  const inputColors = await thread.locator('.new-chat-input-area').evaluate(node => {
    const textarea = node.querySelector('textarea');
    return {
      foreground: getComputedStyle(textarea).color,
      placeholder: getComputedStyle(textarea, '::placeholder').color,
      gradient: getComputedStyle(node).backgroundImage,
    };
  });
  // 输入文字在实际渐变的最暗合成情况下也应可读。
  const stops = inputColors.gradient.match(/rgba?\([^)]+\)/g);
  assert.equal(stops.length, 3);
  const inputContrast = Math.min(...[inputColors.foreground, inputColors.placeholder].flatMap(color =>
    stops.map(backgroundColor => contrast({ color, backgrounds: [
      { backgroundColor, backgroundImage: 'none' },
      { backgroundColor: 'rgb(0, 0, 0)', backgroundImage: 'none' },
    ] }))));
  const activityContrast = contrast(activityColors);
  assert(inputContrast >= 4.5 && activityContrast >= 4.5, JSON.stringify({ inputColors, inputContrast, activityContrast }));
  result.conversationContrast = { inputColors, inputContrast, activityColors, activityContrast };
  await expect(page.locator('.part.editor .editor-group-container > .title > .tabs-and-actions-container')).toHaveCSS('background-color', 'rgba(16, 54, 73, 0.13)');
  await expect(page.locator('.part.editor .tab.active > .tab-fill')).toHaveCSS('background-color', 'rgba(199, 234, 255, 0.53)');
  result.workbenchClasses = await root.getAttribute('class');
  result.surfaces = await page.locator('.part.sidebar, .part.titlebar, .part.activitybar, .activitybar .action-item.checked .active-item-indicator, .new-chat-input-area').evaluateAll(nodes => nodes.map(node => ({
    className: node.className, background: getComputedStyle(node).backgroundColor, tint: getComputedStyle(node).backgroundImage, blur: getComputedStyle(node).backdropFilter,
  })));
  result.sidebarLayers = await page.locator('.part.sidebar, .part.sidebar *').evaluateAll(nodes => nodes.filter(element => {
    const box = element.getBoundingClientRect(), style = getComputedStyle(element);
    return box.width > 80 && box.height > 30 && (style.backgroundColor !== 'rgba(0, 0, 0, 0)' || style.backdropFilter !== 'none');
  }).map(element => ({ className: element.className, background: getComputedStyle(element).backgroundColor, blur: getComputedStyle(element).backdropFilter })));
  // 只在隔离实例中拖动原生分隔线取景，主题自身不改用户布局。
  const sidebar = await page.locator('.part.sidebar').boundingBox();
  assert(sidebar);
  let resizedSash;
  for (const sash of await page.locator('.monaco-sash.vertical:visible').all()) {
    const bounds = await sash.boundingBox();
    if (!bounds || bounds.height < 200 || Math.abs(bounds.x + bounds.width / 2 - sidebar.x - sidebar.width) > 8) continue;
    await page.mouse.move(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    await page.mouse.down();
    await page.mouse.move(252, bounds.y + bounds.height / 2, { steps: 8 });
    await page.mouse.up();
    resizedSash = sash;
    break;
  }
  assert(resizedSash, '必须通过原生分隔条调整侧栏');
  const sashHighlight = () => resizedSash.evaluate(node => getComputedStyle(node, '::before').backgroundColor);
  await expect.poll(sashHighlight).not.toBe('rgba(0, 0, 0, 0)');
  result.sashAfterDrag = await sashHighlight();
  await page.screenshot({ path: path.join(input.artifacts, 'sidebar-sash-hover.png') });
  // 截取正常外观前移开鼠标，保留原生拖拽高亮，并等待其渐隐完成。
  await page.mouse.move(page.viewportSize().width - 20, page.viewportSize().height / 2);
  await expect(resizedSash).not.toHaveClass(/\b(?:hover|active)\b/);
  await expect.poll(sashHighlight).toBe('rgba(0, 0, 0, 0)');
  result.sashAtRest = await sashHighlight();
  const resizedSidebar = await page.locator('.part.sidebar').boundingBox();
  assert(resizedSidebar && resizedSidebar.width !== sidebar.width, JSON.stringify({ sidebar, resizedSidebar }));
  const materialBounds = result.cornerMaterialBounds = await material.boundingBox();
  assert(materialBounds && Math.abs(materialBounds.x + materialBounds.width - resizedSidebar.x - resizedSidebar.width) < 1,
    JSON.stringify({ materialBounds, resizedSidebar }));
  result.materialLayers = await page.locator('.backyard-theme-corner-material').evaluateAll(nodes => nodes.map(node => ({
    className: node.className, bounds: node.getBoundingClientRect().toJSON(),
    styles: Object.fromEntries(['mask-image', 'mask-size', 'mask-mode', 'mask-composite', 'backdrop-filter', 'background-image'].map(key => [key, getComputedStyle(node).getPropertyValue(key)])),
  })));
  result.materialSlots = await page.locator('.part.sidebar, .part.activitybar, .part.editor').evaluateAll(nodes => nodes.map(node => ({
    part: node.className, slot: node.parentElement.className,
    partBounds: node.getBoundingClientRect().toJSON(), slotBounds: node.parentElement.getBoundingClientRect().toJSON(),
    partBackground: getComputedStyle(node).backgroundColor, slotBackground: getComputedStyle(node.parentElement).backgroundColor,
    partTint: getComputedStyle(node).backgroundImage, slotTint: getComputedStyle(node.parentElement).backgroundImage,
    partBlur: getComputedStyle(node).backdropFilter, slotBlur: getComputedStyle(node.parentElement).backdropFilter,
    partShadow: getComputedStyle(node).boxShadow,
  })));
  result.screenshotViewport = page.viewportSize();
  await page.screenshot({ path: path.join(input.artifacts, 'alpine-lake-workbench.png') });
  await page.setViewportSize({ width: 820, height: 650 });
  await expect(thread.getByTestId('composer-send')).toBeVisible();
  const composerBounds = await thread.locator('.new-chat-input-area').boundingBox();
  const threadBounds = await thread.boundingBox();
  assert(composerBounds && threadBounds && composerBounds.width <= threadBounds.width);
  await page.screenshot({ path: path.join(input.artifacts, 'alpine-lake-narrow.png') });
  await page.setViewportSize({ width: 1268, height: 794 });
  result.phase = 'corner-material-blur';
  await saveAppearance(current => ({ ...current, overrides: { surfaces: { sidebar: { blur: 0 } } } }));
  await expect(material).toHaveCSS('backdrop-filter', 'blur(0px) saturate(1.1)');
  await page.screenshot({ path: path.join(input.artifacts, 'corner-material-no-blur.png') });
  result.phase = 'corner-material-transparency';
  const clearTint = { top: '#00000000', middle: '#00000000', bottom: '#00000000' };
  await saveAppearance(current => ({ ...current, overrides: { surfaces: {
    sidebar: { fade: 'none', blur: 0, saturation: 100, tint: clearTint },
    chrome: { blur: 0, saturation: 100, tint: clearTint },
  } } }));
  await expect(page.locator('.backyard-theme-corner-material')).toHaveCount(0);
  await page.screenshot({ path: path.join(input.artifacts, 'corner-material-transparent.png') });
  await saveAppearance(current => ({ ...current, overrides: {} }));
  await expect(page.locator('.backyard-theme-corner-material')).toHaveCount(2);
  result.phase = 'user-overrides';
  await saveAppearance(current => ({ ...current, overrides: { colors: { 'sideBar.background': '#003344e0' },
    surfaces: { composer: { radius: 4, saturation: 0, tint: { middle: '#ffffff00' } } } } }));
  await expect.poll(() => root.evaluate(node => getComputedStyle(node).getPropertyValue('--backyard-theme-composer-radius'))).toBe('4px');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '4px');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('backdrop-filter', 'blur(3px) saturate(0)');
  await expect.poll(() => root.evaluate(node => getComputedStyle(node).getPropertyValue('--backyard-theme-composer-tint')))
    .toBe('linear-gradient(180deg, #eef8f0d1 0%, #ffffff00 50%, #cee8ded4 100%)');
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides, surfaces: { composer: { radius: 4 } } } }));
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('backdrop-filter', 'blur(3px) saturate(1.2)');
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides, background: { image: '' } } }));
  await expect.poll(async () => (await state()).background.includes('url(')).toBe(false);
  const missingUrl = new URL('/api/gateway/ui-assets/' + '0'.repeat(64), input.baseUrl).href;
  const missingResponse = page.waitForResponse(response => response.url() === missingUrl);
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides, background: { image: missingUrl } } }));
  const failure = await missingResponse;
  assert.equal(failure.status(), 404);
  assert.equal((await failure.json()).request_id, failure.headers()['x-request-id']);
  await expect(page.locator('.notifications-toasts')).toContainText(/背景图片?加载失败|Background image/);
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '4px');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('backdrop-filter', 'none');
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides, background: { image: '' } } }));
  await choose(false);
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '4px');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('backdrop-filter', 'none');
  assert((await state()).sidebar.includes('003344') || (await state()).sidebar.includes('0, 51, 68'));
  await saveAppearance(current => ({ ...current, overrides: {} }));
  await expect(root).not.toHaveClass(/backyard-plugin-theme/);
  await choose(true);
  result.phase = 'cancel';
  await page.evaluate(() => { globalThis.themeSelectionTask = globalThis.workbench.commands.executeCommand('backyard.appearance.selectPluginTheme'); });
  await expect(page.locator('.quick-input-widget')).toBeVisible();
  await page.keyboard.press('Escape');
  await page.evaluate(async () => { await globalThis.themeSelectionTask; });
  await expect(root).toHaveClass(/backyard-plugin-theme/);
  result.phase = 'reload';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
  await expect(root).toHaveClass(/backyard-plugin-theme/, { timeout: 15000 });
  result.phase = 'toggle';
  await choose(false);
  await expect(root).not.toHaveClass(/backyard-plugin-theme/);
  await expect(page.locator('.composer-ornament').first()).toBeHidden();
  const restored = result.restored = await state();
  assert.deepEqual(restored, initial);
  await page.screenshot({ path: path.join(input.artifacts, 'native-theme-restored.png') });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(root).toBeVisible();
  await expect(root).not.toHaveClass(/backyard-plugin-theme/);
  result.phase = 'gateway-identity';
  await choose(true);
  await saveAppearance(current => ({ ...current, theme: { ...current.theme, gateway_id: 'other-gateway' } }));
  await expect(root).not.toHaveClass(/backyard-plugin-theme/);
  await expect(page.locator('.notifications-toasts')).toContainText(/Gateway|网关/);
  result.phase = 'late-image';
  await choose(true);
  const pattern = '**/theme-packages/**/background';
  let releaseImage;
  const barrier = new Promise(resolve => { releaseImage = resolve; });
  let intercepted, finishRoute;
  const startedRoute = new Promise(resolve => { intercepted = resolve; });
  const finishedRoute = new Promise(resolve => { finishRoute = resolve; });
  const delay = async route => {
    intercepted(route.request().url());
    try { await barrier; await route.continue(); }
    catch (error) { result.lateRouteError = String(error); }
    finally { finishRoute(); }
  };
  await page.route(pattern, delay);
  try {
    await page.reload({ waitUntil: 'domcontentloaded' });
    result.lateAsset = await startedRoute;
    await page.waitForFunction(() => !!globalThis.workbench?.commands);
    await choose(false);
    releaseImage();
    await finishedRoute;
    await paint();
    await expect(root).not.toHaveClass(/backyard-plugin-theme/);
    assert.deepEqual(await state(), initial);
    result.lateImageIgnored = true;
  } finally { releaseImage(); await page.unroute(pattern, delay); }
  await Promise.all(observations);
  result.inventoryReads = inventoryReads;
  const warm = inventoryReads.slice(1).map(sample => sample.elapsedMs).sort((a, b) => a - b);
  result.inventoryTiming = { firstMs: inventoryReads[0].elapsedMs, count: warm.length, p50Ms: warm[Math.ceil(warm.length * 0.5) - 1],
    p95Ms: warm[Math.ceil(warm.length * 0.95) - 1], maxMs: warm.at(-1) };
  assert(warm.length >= 20);
  assert(inventoryReads.every(sample => sample.status === 200 && sample.requestedGatewayId === input.gatewayId
    && sample.packageIds.includes('backyard.alpine-lake')
    && sample.requestId && sample.requestId === sample.headerRequestId && sample.bytes <= 512 * 1024));
  assert(result.inventoryTiming.firstMs <= 3000 && result.inventoryTiming.p95Ms <= 500 && result.inventoryTiming.maxMs <= 1500);
  const idleCount = observations.length;
  // 观察主题入口空闲一秒，不以进程超时代替业务交互预算。
  await page.waitForTimeout(1000);
  assert.equal(observations.length, idleCount);
  result.idleObservationMs = 1000;
  assert(result.responses.every(response => response.status === 200 && response.requestId));
  assert.deepEqual(result.pageErrors, []);
  // 从真实材质层读取已发布的蒙版，再单独栅格化，核对归一化强度及半区接缝。
  const maskPage = await browser.newPage({ viewport: { width: 250, height: 731 }, deviceScaleFactor: 1 });
  await maskPage.setContent('<style>html,body{margin:0;width:100%;height:100%;background:#000}div{width:100%;height:100%;background:#fff}</style><div></div>');
  await maskPage.locator('div').evaluate((node, mask) => { node.style.mask = mask; }, appliedMask);
  await maskPage.screenshot({ path: path.join(input.artifacts, 'sidebar-applied-mask.png') });
  await maskPage.close();
  result.phase = 'composer-frame-preview';
  await choose(true);
  result.composerFrame = await previewComposerFrame({ page, artifacts: input.artifacts, sessionId: result.sessionId, modelUrl: input.modelUrl });
  await choose(false);
  await expect(page.locator('.composer-ornament').first()).toBeHidden();
  assert.deepEqual(result.pageErrors, []);
  result.phase = 'plugin-list-theme-actions';
  await saveAppearance(current => current, 'json');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const pluginsView = page.locator('.service-plugin-packages-view');
  await selectPluginScope(page, 'gateway');
  const themeRow = pluginsView.locator('[data-package-id="backyard.alpine-lake"][data-plugin-id="alpine-lake"]');
  await expect(themeRow.locator('[data-plugin-runtime-value]')).toHaveText(/未选用主题|Theme Not Selected/, { timeout: 15000 });
  await themeRow.locator('.name').dblclick();
  const details = page.locator('.service-plugin-editor[data-package-id="backyard.alpine-lake"]');
  const selectThemeLabel = /^(选择插件主题|Select Plugin Theme)$/;
  const disableThemeLabel = /^(关闭插件主题|Disable Plugin Theme)$/;
  const selectTheme = details.getByRole('button', { name: selectThemeLabel });
  const themeStatus = details.locator('[data-plugin-runtime-value]');
  await expect(details.getByRole('button', { name: /^(启用|停用|Enable|Disable|插件设置|Plugin Settings)$/ })).toHaveCount(0);
  await selectTheme.click();
  const themeChoices = page.locator('.quick-input-widget .quick-input-list');
  await expect(themeChoices.getByText(disableThemeLabel)).toHaveCount(0);
  await themeChoices.getByText('雪山湖泊 · Alpine Lake', { exact: true }).click();
  await expect(themeStatus).toContainText('雪山湖泊 · Alpine Lake');
  await expect(selectTheme).toBeFocused();
  const valleyUrl = `/theme-packages/${input.gatewayId}/backyard.alpine-lake/${input.initialVersion}/alpine-lake/snowy-valley/background`;
  const workbenchBackground = () => root.evaluate(node => getComputedStyle(node).backgroundImage);
  await selectTheme.click();
  await expect(themeChoices.getByText('雪峰溪谷 · Snowy Valley', { exact: true })).toBeVisible();
  const valleyImage = page.waitForResponse(response => new URL(response.url()).pathname.endsWith(valleyUrl));
  await page.keyboard.press('ArrowDown');
  const valleyResponse = await valleyImage;
  assert.equal(valleyResponse.status(), 200);
  assert.equal(valleyResponse.headers()['content-type'], 'image/webp');
  await expect.poll(workbenchBackground).toContain(valleyUrl);
  await expect(themeStatus).toContainText('雪山湖泊 · Alpine Lake');
  await page.screenshot({ path: path.join(input.artifacts, 'plugin-theme-preview.png') });
  await page.keyboard.press('Escape');
  await expect(themeChoices).toBeHidden();
  await expect(selectTheme).toBeFocused();
  await expect(root).toHaveCSS('background-image', /\/alpine-lake\/alpine-lake\/background/);
  await themeRow.getByRole('button', { name: /管理 雪山湖泊|Manage 雪山湖泊/ }).click();
  await page.getByRole('menuitem', { name: selectThemeLabel }).click({ delay: 160 });
  await themeChoices.getByText('雪峰溪谷 · Snowy Valley', { exact: true }).click();
  await expect(themeStatus).toContainText('雪峰溪谷 · Snowy Valley');
  await expect.poll(workbenchBackground).toContain(valleyUrl);
  await page.screenshot({ path: path.join(input.artifacts, 'theme-applied-from-plugin-list.png') });
  const openAppearance = () => page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.appearance.open'));
  const themePicker = page.locator('.settings-editor:visible').getByRole('button', { name: selectThemeLabel });
  const choosePluginTheme = async name => {
    await themePicker.click();
    const dropdown = page.locator('.backyard-search-dropdown');
    await expect(dropdown.locator('.search-dropdown-fixed').getByRole('option'))
      .toHaveText(/^(关闭插件主题|Disable Plugin Theme)$/);
    await dropdown.locator('.search-dropdown-label').and(dropdown.getByText(name, { exact: true })).click();
  };
  const closeThemeSettings = async () => {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeModalEditor'));
    await expect(themePicker).toBeHidden();
  };
  await openAppearance();
  const settingsSearch = page.locator('.settings-editor:visible .settings-header .view-lines');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('settings.action.search'));
  await page.keyboard.insertText('editor.fontSize');
  await expect(settingsSearch).toHaveText('editor.fontSize');
  await expect(themePicker).toBeHidden();
  await openAppearance();
  await expect(settingsSearch).toContainText('editor.fontSize');
  await choosePluginTheme('雪山湖泊 · Alpine Lake');
  await expect(root).toHaveClass(/backyard-theme-composer-ornament/);
  await expect(themeRow.locator('[data-plugin-runtime-value]')).toHaveText(/当前主题|Current Theme/);
  await closeThemeSettings();
  const packageSection = themeRow.locator('xpath=ancestor::section[contains(@class,"service-plugin-package")]');
  await packageSection.locator('h3').getByRole('button').click();
  await expect(page.getByRole('menuitem', { name: /全部启用|全部停用|Enable All|Disable All/ })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await checkpoint('clear-reading-surfaces');
  const viewport = page.viewportSize();
  await page.setViewportSize({ width: 2048, height: 950 });
  // 普通标签页还要验证宽屏留白；不能用模态设置框代替。
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides,
    background: { image: valleyResponse.url(), overlay: 'linear-gradient(#0009, #0009)' } } }),
    undefined, { 'workbench.editor.useModal': 'off',
      'workbench.colorCustomizations': { 'textLink.foreground': '#f0bcff', 'textLink.activeForeground': '#ffe7a4' } });
  await selectBaseTheme('Light Modern', 'vs');
  await choose(true, '通透 · Clear');
  await expect(themeStatus).toContainText('通透 · Clear');
  await expect.poll(workbenchBackground).toContain(valleyUrl);
  const wallpaperPaint = locator => expect.poll(async () => (await colorsAt(locator)).backgrounds[0]?.backgroundImage)
    .toContain(valleyUrl);
  await wallpaperPaint(details);
  await page.screenshot({ path: path.join(input.artifacts, 'clear-plugin-details.png') });
  await openAppearance();
  const settingsPage = page.locator('.settings-editor.backyard-settings:visible');
  const sourceRange = settingsPage.getByRole('button', { name: '配置范围', exact: true });
  await chooseConfigurationScope(page, sourceRange, 'home');
  await expect(sourceRange).toHaveText('home');
  await settingsPage.locator('.settings-toc-container').getByText('Agent 管理', { exact: true }).click();
  const agentSearch = settingsPage.getByRole('searchbox', { name: '搜索 Agent…' });
  await expect(agentSearch).toBeVisible();
  const settingsCanvas = page.locator('.editor-container:visible').filter({ has: settingsPage });
  assert((await settingsCanvas.boundingBox()).width > (await settingsPage.boundingBox()).width, '宽屏应有正文以外的编辑器留白');
  await wallpaperPaint(settingsCanvas);
  await wallpaperPaint(settingsPage);
  const searchPaint = await colorsAt(agentSearch);
  assert.notEqual(searchPaint.backgrounds[0].backgroundColor, 'rgb(255, 255, 255)');
  assert(contrast(searchPaint) >= 4.5, '搜索输入框应使用可读的主题底色');
  await page.screenshot({ path: path.join(input.artifacts, 'clear-agent-settings.png') });
  // 原生设置不在当前 Agent 工作区设置来源里。
  await openAppearance();
  await expect(themePicker).toBeVisible();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('settings.action.search'));
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.insertText('@id:editor.inlayHints.fontSize');
  const customizedLink = settingsPage.locator('.setting-item-markdown')
    .filter({ has: page.getByText('5', { exact: true }) }).getByRole('link');
  await expect(customizedLink).toHaveCSS('color', 'rgb(240, 188, 255)');
  await customizedLink.hover();
  await expect(customizedLink).toHaveCSS('color', 'rgb(255, 231, 164)');
  await page.screenshot({ path: path.join(input.artifacts, 'clear-settings-custom-link.png') });
  await openAppearance();
  await settingsPage.getByRole('button', { name: '关闭背景', exact: true }).click();
  await expect(root).toHaveCSS('background-image', 'none');
  await expect(settingsCanvas).toHaveCSS('background-color', 'rgb(20, 38, 50)');
  await page.getByRole('tab', { name: /^雪山湖泊 @/ }).click();
  const indicator = await colorsAt(details.locator('.navbar .action-label.checked'));
  const pluginTabContrast = contrast({ ...indicator, color: indicator.borderBottomColor });
  assert(pluginTabContrast >= 3, '插件详情选中页签的下划线必须可辨');
  await openAppearance();
  await choose(true);
  await expect(settingsCanvas).toHaveCSS('background-color', 'rgb(18, 55, 71)');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
  await saveAppearance(current => {
    const { background, ...overrides } = current.overrides;
    return { ...current, overrides };
  }, undefined, { 'workbench.editor.useModal': undefined, 'workbench.colorCustomizations': undefined });
  await selectBaseTheme('Dark Modern', 'vs-dark');
  await page.setViewportSize(viewport);
  result.clearReadingSurfaces = { plugin: true, settingsGutters: true, agentSearch: true,
    readableWithoutWallpaper: true, opaqueThemeRestored: true, nativeLinkOverrides: true, pluginTabContrast };
  // 另一个独立客户端不继承本窗口的 profile 主题选择。
  const independent = await browser.newPage();
  try {
    await independent.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
    await independent.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
    await expect(independent.locator('.monaco-workbench')).not.toHaveClass(/backyard-plugin-theme/);
    await page.keyboard.press('Escape');
    await themeRow.locator('.name').dblclick();
    await expect(details.locator('[data-plugin-runtime-value]')).toHaveText(/当前主题|Current Theme/);
    await openAppearance();
    const appearance = page.locator('.appearance-settings:visible');
    await appearance.getByRole('button', { name: '关闭背景', exact: true }).click();
    await expect(root).toHaveCSS('background-image', 'none');
    await expect(themePicker).toHaveText('雪山湖泊 · Alpine Lake');
    await choosePluginTheme('雪峰溪谷 · Snowy Valley');
    await expect(themePicker).toHaveText('雪峰溪谷 · Snowy Valley');
    await expect(root).toHaveCSS('background-image', 'none');
    await appearance.getByRole('button', { name: '跟随主题', exact: true }).click();
    await expect.poll(workbenchBackground).toContain(valleyUrl);
    await expect(root).toHaveClass(/backyard-theme-composer-ornament/);
    await paint();
    await page.screenshot({ path: path.join(input.artifacts, 'snowy-valley-workbench.png') });
    const display = appearance.getByText('显示参数', { exact: true });
    await display.focus();
    await page.keyboard.press('Enter');
    await expect(appearance.getByRole('group', { name: '位置', exact: true })).toBeVisible();
    await page.screenshot({ path: path.join(input.artifacts, 'appearance-background-theme.png') });
    const position = appearance.getByRole('group', { name: '位置', exact: true });
    const applyDisplay = appearance.getByRole('button', { name: '应用显示参数', exact: true });
    const appliedPosition = () => root.evaluate(node => getComputedStyle(node).getPropertyValue('--bkyd-background-position'));
    await position.getByRole('button', { name: '右上', exact: true }).click();
    await expect.poll(appliedPosition).not.toBe('right top');
    await applyDisplay.click();
    await expect.poll(appliedPosition).toBe('right top');
    await position.getByRole('button', { name: '跟随主题或默认', exact: true }).click();
    await applyDisplay.click();
    await expect.poll(appliedPosition).not.toBe('right top');
    await closeThemeSettings();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect.poll(workbenchBackground, { timeout: 15000 }).toContain(valleyUrl);
    await previewTab.click();
    await paint();
    await page.screenshot({ path: path.join(input.artifacts, 'snowy-valley-conversation.png') });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
    await selectPluginScope(page, 'gateway');
    await themeRow.locator('.name').dblclick();
    await openAppearance();
    await expect(themePicker).toHaveText('雪峰溪谷 · Snowy Valley');
    await choosePluginTheme('雪山湖泊 · Alpine Lake');
    await expect(root).toHaveCSS('background-image', /\/alpine-lake\/alpine-lake\/background/);
    await expect(themeRow.locator('[data-plugin-runtime-value]')).toHaveText(/当前主题|Current Theme/);
    await expect(independent.locator('.monaco-workbench')).not.toHaveClass(/backyard-plugin-theme/);
    await appearance.getByRole('textbox', { name: '图片地址', exact: true }).fill(valleyResponse.url());
    await appearance.getByRole('button', { name: '使用图片', exact: true }).click();
    await expect.poll(workbenchBackground).toContain(valleyUrl);
    await closeThemeSettings();
    await selectTheme.click();
    await themeChoices.getByText(disableThemeLabel).click();
    await expect(root).not.toHaveClass(/backyard-theme-composer-ornament/);
    await expect(selectTheme).toBeVisible();
    await expect(themeRow.locator('[data-plugin-runtime-value]')).toHaveText(/未选用主题|Theme Not Selected/);
    await expect.poll(workbenchBackground).toContain(valleyUrl);
    await saveAppearance(current => ({ ...current, overrides: {} }));
    result.pluginEntryActions = { detailsSelection: true, canceledPreview: true, listSelection: true, independentProfile: true, keptWallpaper: true };
  } finally { await independent.close(); }
  await saveAppearance(current => current, 'ui');
  result.phase = 'profile-upgrade';
  await previewTab.click();
  await choose(true);
  await saveAppearance(current => ({ ...current, theme: { ...current.theme, package_version: '1.0.9' },
    overrides: { surfaces: { composer: { radius: 7, tint: { middle: '#ffffff00' } } } } }));
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.appearance.upgradeSelection'));
  await expect(root).toHaveClass(/backyard-plugin-theme/);
  await previewTab.click();
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '7px');
  await saveAppearance(current => {
    assert(!Object.hasOwn(current.theme, 'package_version'));
    result.upgradedProfile = current;
    return current;
  });
  await saveAppearance(current => ({ ...current, theme: { ...current.theme, gateway_id: 'other-gateway' } }));
  await expect(root).not.toHaveClass(/backyard-theme-composer-ornament/);
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '7px');
  await saveAppearance(current => ({ ...current, theme: { ...current.theme, gateway_id: input.gatewayId } }));
  await expect(root).toHaveClass(/backyard-theme-composer-ornament/);
  const install = async update => page.evaluate(async ({ update, gatewayId }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const headers = { 'Content-Type': 'application/json', 'X-Local-Token': token };
    const operation_id = 'theme-upgrade-' + crypto.randomUUID();
    const post = async (path, payload) => {
      const response = await fetch(path, { method: 'POST', headers, body: JSON.stringify(payload) });
      const body = await response.json();
      if (!response.ok || body.code !== 0 || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(body));
      return body.data;
    };
    let operation = await post('/api/gateway/service-plugins/install', { gateway_id: gatewayId, operation_id, path: update.path });
    const deadline = performance.now() + 30000;
    while (['pending', 'running'].includes(operation.status) && performance.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 50));
      operation = await post('/api/gateway/service-plugins/install-operation', { gateway_id: gatewayId, operation_id });
    }
    if (operation.status !== 'succeeded') throw new Error(JSON.stringify(operation));
    return operation;
  }, { update, gatewayId: input.gatewayId });
  result.phase = 'installed-theme-update';
  result.updatedInstallation = await install(input.updates[0]);
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('backdrop-filter', 'blur(6px) saturate(1.2)');
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '7px');
  await expect.poll(() => root.evaluate(node => getComputedStyle(node).getPropertyValue('--backyard-theme-composer-tint')))
    .toContain('#ffffff00 50%');
  const resourceVersions = await root.evaluate(node => ['--bkyd-background-image', '--backyard-theme-composer-ornament-center',
    '--backyard-theme-composer-ornament-cap', '--backyard-theme-composer-ornament-body', '--backyard-theme-composer-ornament-corner',
    '--backyard-theme-composer-ornament-edging'].map(key => getComputedStyle(node).getPropertyValue(key)));
  assert(resourceVersions.every(value => value.includes('/' + input.updates[0].version + '/')), JSON.stringify(resourceVersions));
  const texturePaths = await root.evaluate(node => ['default', 'composer-primary-action'].map(slot =>
    getComputedStyle(node).getPropertyValue(`--backyard-theme-button-texture-${slot}`).trim()));
  const textureUrl = new URL(texturePaths[0].match(/url\("([^"]+)"\)/)[1], input.baseUrl).href;
  assert(textureUrl.includes(`/${input.updates[0].version}/alpine-lake/alpine-lake/texture/foliage-corner.png`));
  assert(texturePaths[0].endsWith(' 8') && texturePaths[1].endsWith(' 10') && texturePaths[1].includes(textureUrl));
  const primary = page.locator('button[data-bkyd-button-slot="composer.primary_action"]:visible').first();
  const paintedTexture = () => primary.evaluate(node => getComputedStyle(node, '::after').borderImageSource);
  await expect.poll(paintedTexture).toContain(textureUrl);
  const [installedTexture, unlisted] = await page.evaluate(async url => {
    return Promise.all([url, url.replace('foliage-corner.png', 'foliage-edging.png')].map(async path => {
      const response = await fetch(path);
      return { status: response.status, type: response.headers.get('content-type'), requestId: response.headers.get('x-request-id') };
    }));
  }, textureUrl);
  assert.equal(installedTexture.status, 200);
  assert.equal(installedTexture.type, 'image/png');
  assert.equal(unlisted.status, 404);
  assert(installedTexture.requestId && unlisted.requestId);
  result.textures = { package: texturePaths, selected: await paintedTexture(), requestId: installedTexture.requestId, rejectedRequestId: unlisted.requestId };
  await checkpoint('team-button-texture');
  const teams = await openSessionTeams(page, { workspaceId: created.owner.workspace_id, sessionId: result.sessionId });
  const newTeam = teams.getByRole('button', { name: '新建团队', exact: true });
  await expect.poll(() => newTeam.evaluate(node => getComputedStyle(node, '::after').borderImageSource)).toContain(textureUrl);
  await newTeam.click();
  const teamName = '主题验收团队';
  await teams.getByRole('textbox', { name: '团队名称', exact: true }).fill(teamName);
  const teamCreated = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === `/api/v1/sessions/${result.sessionId}/teams`);
  await newTeam.click();
  const teamResponse = await teamCreated;
  const teamResult = await teamResponse.json();
  assert.equal(teamResponse.status(), 201, JSON.stringify(teamResult));
  assert.equal(teamResult.request_id, teamResponse.headers()['x-request-id']);
  await expect(teams.locator(`[data-team-id="${teamResult.data.team_id}"]`)).toBeVisible();
  await expect(teams.getByRole('button', { name: '选择团队' })).toHaveText(teamName);
  result.textures.teamCreated = { name: teamName, requestId: teamResult.request_id };
  await checkpoint('texture-accessibility');
  const contrastAssetRequests = () => [...new Set(result.responses.filter(response => response.requestId)
    .map(response => response.requestId))];
  const beforeContrast = contrastAssetRequests();
  await selectBaseTheme('Dark High Contrast', 'hc-black');
  await expect(root).toHaveClass(/backyard-accessible-colors/);
  await expect.poll(paintedTexture).toBe('none');
  await selectBaseTheme('Dark Modern', 'vs-dark');
  await expect.poll(paintedTexture).toContain(textureUrl);
  // 原生主题选择器先预览、再保存；读取并重写设置前，必须看到已经提交的主题。
  await expect.poll(async () => parseJsonc((await readSavedSettings(page))['/User/settings.json'])?.['workbench.colorTheme'])
    .toBe('Dark Modern');
  await saveAppearance(current => current, undefined, { 'window.autoDetectHighContrast': true,
    'workbench.preferredHighContrastColorTheme': 'Default High Contrast' });
  // 固定操作系统明暗偏好，让这次切换只改变强制配色。
  await page.emulateMedia({ colorScheme: 'dark', forcedColors: 'active' });
  await expect.poll(() => page.evaluate(() => [matchMedia('(forced-colors: active)').matches, matchMedia('(prefers-color-scheme: dark)').matches]))
    .toEqual([true, true]);
  await expect(root).toHaveClass(/\bhc-black\b/);
  await expect(root).toHaveClass(/backyard-accessible-colors/);
  await expect.poll(paintedTexture).toBe('none');
  await page.emulateMedia({ colorScheme: 'dark', forcedColors: 'none' });
  await expect(root).not.toHaveClass(/backyard-accessible-colors/);
  await expect(root).toHaveClass(/\bvs-dark\b/);
  await expect.poll(paintedTexture).toContain(textureUrl);
  // 重新显示图片时 Chromium 可以从缓存重新交付响应。Gateway 实际处理过的请求以回执去重。
  assert.deepEqual(contrastAssetRequests(), beforeContrast);
  result.textures.restoredAfterContrast = { gatewayAssetRequests: beforeContrast.length };
  await checkpoint('texture-switch');
  const textureSwitchStarted = performance.now();
  await choose(false);
  await expect.poll(paintedTexture).toBe('none');
  const textureSwitch = await choose(true);
  await expect.poll(paintedTexture).toContain(textureUrl);
  await paint();
  result.textures.switch = { roundTripMs: performance.now() - textureSwitchStarted,
    menuMs: textureSwitch.menuMs, applyMs: performance.now() - textureSwitch.applied };
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides,
    controls: { button: { slots: { 'composer.primary_action': { border_texture: { mode: 'none' } } } } } } }));
  await expect.poll(paintedTexture).toBe('none');
  await expect.poll(() => root.evaluate(node => getComputedStyle(node).getPropertyValue('--backyard-theme-button-texture-default'))).toContain(textureUrl);
  await saveAppearance(current => {
    const { controls, ...overrides } = current.overrides;
    return { ...current, overrides };
  });
  await expect.poll(paintedTexture).toContain(textureUrl);
  result.textures.explicitCloseRestored = true;
  await checkpoint('user-button-texture');
  const openImages = async () => {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.appearance.open'));
    const appearance = page.locator('.appearance-settings:visible');
    const section = appearance.locator('[data-appearance-anchor="images"]');
    if (!(await section.evaluate(node => node.open))) await section.locator('summary').click();
    const images = section.locator('.gateway-theme-section');
    await expect(images).toBeVisible();
    return images;
  };
  const images = await openImages();
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(input.baseUrl).origin });
  await images.locator('input[type=file]').setInputFiles(input.userImage);
  const imported = images.getByRole('listitem').filter({ hasText: path.basename(input.userImage) });
  await expect(imported).toBeVisible();
  const browseImages = images.getByRole('button', { name: /^浏览全部/ });
  await browseImages.click();
  const imageGallery = page.getByRole('dialog', { name: '图片库', exact: true });
  await expect(imageGallery.getByRole('searchbox')).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(imageGallery).toBeHidden();
  await expect(browseImages).toBeFocused();
  await imported.getByRole('button', { name: `使用图片：${path.basename(input.userImage)}`, exact: true }).click();
  await expect(page.locator('.appearance-background-heading [aria-live]')).toHaveText('自定义图片');
  await expect(root).toHaveCSS('background-image', /\/ui-assets\//);
  await page.screenshot({ path: path.join(input.artifacts, 'appearance-background-library.png') });
  await expect(themePicker).toHaveText('雪山湖泊 · Alpine Lake');
  await choosePluginTheme('雪峰溪谷 · Snowy Valley');
  await expect(themePicker).toHaveText('雪峰溪谷 · Snowy Valley');
  await expect(root).toHaveCSS('background-image', /\/ui-assets\//);
  await choosePluginTheme('雪山湖泊 · Alpine Lake');
  await page.locator('.appearance-settings:visible').getByRole('button', { name: '跟随主题', exact: true }).click();
  await expect(imported).toBeVisible();
  const imageActions = imported.getByRole('button', { name: `图片操作：${path.basename(input.userImage)}`, exact: true });
  const imageMenu = page.getByRole('dialog', { name: `图片操作：${path.basename(input.userImage)}`, exact: true });
  await imageActions.click();
  await imageMenu.getByRole('button', { name: '复制图片链接', exact: true }).click();
  const userTextureUrl = await page.evaluate(() => navigator.clipboard.readText());
  assert.match(userTextureUrl, /\/api\/gateway\/ui-assets\/[^?]+$/);
  await imageActions.click();
  await imageMenu.getByRole('button', { name: /复制纹理配置|Copy Texture Configuration/ }).click();
  const userTexture = JSON.parse(await page.evaluate(() => navigator.clipboard.readText()));
  assert.equal(userTexture.gateway_id, input.gatewayId);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
  const userStyle = { border_texture: userTexture };
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides,
    controls: { button: { default: userStyle } } } }));
  await expect.poll(paintedTexture).toContain(userTextureUrl);
  const userTextureReads = [];
  const countUserTexture = request => {
    if (request.url() === userTextureUrl && request.resourceType() === 'fetch') userTextureReads.push(request);
  };
  page.on('request', countUserTexture);
  await selectBaseTheme('Light Modern', 'vs');
  await expect.poll(paintedTexture).toContain(userTextureUrl);
  await selectBaseTheme('Dark Modern', 'vs-dark');
  assert.equal(userTextureReads.length, 0);
  page.off('request', countUserTexture);
  await saveAppearance(current => ({ ...current, overrides: { ...current.overrides,
    controls: { button: { default: userStyle, slots: { 'composer.primary_action': { border_texture: { mode: 'none' } } } } } } }));
  await expect.poll(paintedTexture).toBe('none');
  const textureVariables = () => root.evaluate(node => ['default', 'composer-primary-action'].map(slot =>
    getComputedStyle(node).getPropertyValue(`--backyard-theme-button-texture-${slot}`).trim()));
  assert.match((await textureVariables())[0], new RegExp(userTexture.asset_id));
  await openImages();
  await imageActions.click();
  await imageMenu.getByRole('button', { name: /^(删除|Delete)$/ }).click();
  await expect(imported).toHaveCount(0);
  await expect.poll(textureVariables).toEqual(['none', 'none']);
  await expect(root).toHaveClass(/backyard-plugin-theme/);
  result.textures.user = { id: userTexture.asset_id, deleted: true, colorSwitchFetches: userTextureReads.length };
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));

  await checkpoint('broken-package-texture');
  const external = new URL('/theme-test-cross-origin.png', input.modelUrl).href;
  const externalBody = await readFile(input.userImage);
  const serveExternal = route => route.fulfill({ contentType: 'image/png', body: externalBody });
  await page.route(external, serveExternal);
  const ornaments = Object.fromEntries(['center', 'cap', 'body', 'corner', 'edging'].map(role => [role, external]));
  await saveAppearance(current => ({ ...current, overrides: { background: { image: external },
    surfaces: { composer: { radius: 7, ornament: ornaments } } } }));
  await expect.poll(paintedTexture).toContain(textureUrl);
  await choose(false);
  const brokenTexture = route => route.abort();
  await page.route(textureUrl, brokenTexture);
  try {
    await choose(true);
    await expect(page.locator('.notifications-toasts')).toContainText(/border_texture/);
    await expect.poll(paintedTexture).toBe('none');
    await expect(root.locator('.backyard-theme-corner-material')).toHaveCount(0);
    await expect(root).toHaveClass(/backyard-theme-composer-ornament/);
    await expect.poll(async () => (await state()).background).toContain(external);
    await paint();
    result.textures.packageFailure = { userBackground: true, userOrnaments: Object.keys(ornaments), outsideOrigin: new URL(external).origin };
  } finally { await page.unroute(textureUrl, brokenTexture); }
  await saveAppearance(current => ({ ...current, overrides: { surfaces: { composer: { radius: 7 } } } }));
  await page.unroute(external, serveExternal);
  await choose(true);
  await page.screenshot({ path: path.join(input.artifacts, 'theme-installed-update.png') });
  result.phase = 'removed-theme-no-old-version-fallback';
  result.removedInstallation = await install(input.updates[1]);
  await expect(root).not.toHaveClass(/backyard-theme-composer-ornament/);
  await expect(page.locator('.notifications-toasts')).toContainText(/不可用|unavailable/);
  await expect(page.locator('.new-chat-input-area')).toHaveCSS('border-radius', '7px');
  await expect.poll(() => state().then(value => value.background.includes('/theme-packages/'))).toBe(false);
  await page.evaluate(() => { globalThis.themeSelectionTask = globalThis.workbench.commands.executeCommand('backyard.appearance.selectPluginTheme'); });
  const remainingThemes = page.locator('.quick-input-widget');
  await expect(remainingThemes).toBeVisible();
  await expect(remainingThemes.locator('.quick-input-list').getByText('雪山湖泊 · Alpine Lake', { exact: true })).toHaveCount(0);
  await expect(remainingThemes.locator('.quick-input-list').getByText('替代主题', { exact: true })).toHaveCount(1);
  await page.keyboard.press('Escape');
  await page.evaluate(() => globalThis.themeSelectionTask);
  // 历史包仍可查看，但不能将其已退休主题冒充当前可用主题。
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  await selectPluginScope(page, 'gateway');
  await packageSection.locator('h3').getByRole('button').click();
  await page.getByRole('menuitem', { name: /已安装版本|Installed Versions/ }).click({ delay: 160 });
  const versionsPicker = page.locator('.quick-input-widget');
  await expect(versionsPicker).toBeVisible();
  await versionsPicker.getByText('历史内置版本…', { exact: true }).click();
  await versionsPicker.locator('.monaco-list-row').filter({ hasText: input.initialVersion }).click();
  const retiredDetails = page.locator('.service-plugin-editor[data-package-id="backyard.alpine-lake"]');
  await expect(retiredDetails).toBeVisible();
  await expect(retiredDetails.locator('[data-plugin-runtime-value]')).toHaveText(/未选用主题|Theme Not Selected/);
  await expect(retiredDetails.getByRole('button', { name: /^(选择插件主题|Select Plugin Theme|启用|Enable|插件设置|Plugin Settings)$/ })).toHaveCount(0);
  await checkpoint('archive-row-actions');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.explorer'));
  const ownerKey = JSON.stringify([created.owner.gateway_id, created.owner.workspace_id]);
  const sessionRow = page.getByTestId(`catalog-node-${ownerKey}-${result.sessionId}`);
  const sessionTitle = sessionRow.getByText('雪山湖泊主题预览', { exact: true });
  const sessionAction = sessionRow.locator('.row-end-action');
  await expect(sessionTitle).toBeVisible();
  const sessionWidth = (await sessionTitle.boundingBox()).width;
  await sessionAction.focus();
  await expect(sessionAction).toHaveCSS('opacity', '1');
  await sessionTitle.click({ button: 'right' });
  await page.getByRole('menuitem', { name: '归档会话', exact: true }).click();
  await expect(sessionRow).toHaveCount(0);
  await page.getByTestId(`workspace-node-${ownerKey}`).click({ button: 'right' });
  await page.getByRole('menuitem', { name: '已归档会话', exact: true }).click();
  const archive = page.locator('.archive-session-list');
  const row = archive.locator('.archive-session-row').filter({ hasText: '雪山湖泊主题预览' });
  const search = archive.getByRole('searchbox');
  const title = row.getByRole('button', { name: /雪山湖泊主题预览/ });
  const reveal = row.getByRole('button', { name: '恢复会话', exact: true });
  const titlebar = root.locator('.part.titlebar');
  await search.focus();
  // 归档区打开或聚焦时可能重新布局，移到归档区外再检查未悬停状态。
  await titlebar.hover();
  await expect(reveal).toHaveCSS('opacity', '0');
  const restingWidth = (await title.boundingBox()).width;
  await row.hover();
  await expect(reveal).toHaveCSS('opacity', '1');
  assert.equal((await title.boundingBox()).width, restingWidth);
  await titlebar.hover();
  await page.keyboard.press('Tab');
  await expect(title).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(reveal).toBeFocused();
  await expect(reveal).toHaveCSS('opacity', '1');
  // Chromium 退出触屏模拟后可能仍报告无悬停能力，先完成鼠标和键盘验收。
  const touch = await page.context().newCDPSession(page);
  try {
    await touch.send('Emulation.setTouchEmulationEnabled', { enabled: true });
    await search.focus();
    assert(await page.evaluate(() => matchMedia('(pointer: coarse)').matches));
    await expect(reveal).toHaveCSS('opacity', '1');
    assert.equal((await title.boundingBox()).width, restingWidth);
    await reveal.click();
    await expect(sessionRow).toBeVisible();
    await expect(sessionAction).toHaveCSS('opacity', '1');
    assert.equal((await sessionTitle.boundingBox()).width, sessionWidth);
  } finally {
    await touch.detach();
  }
  result.archiveActions = { keyboard: true, coarsePointer: true, stableTitleWidth: restingWidth, sessionWidth };
  assert.deepEqual(result.pageErrors, []);
  result.phase = 'complete';
  }
} catch (error) {
  result.error = String(error.stack ?? error);
  if (page) {
    try { await page.screenshot({ path: path.join(input.artifacts, 'failure.png') }); }
    catch (diagnosticError) { result.screenshotError = String(diagnosticError); }
  }
  throw error;
} finally {
  try { await writeFile(path.join(input.artifacts, 'theme-result.json'), JSON.stringify(result, null, 2)); }
  finally { await browser.close(); }
}
