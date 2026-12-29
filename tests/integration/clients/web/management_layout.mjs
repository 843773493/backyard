import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts);
const profile = await mkdtemp(join(tmpdir(), 'management-layout-'));
const browser = await chromium.launchPersistentContext(profile, {
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  viewport: { width: 1400, height: 800 }, args: ['--remote-debugging-port=0'],
});
const page = browser.pages()[0];
const result = { phase: 'startup', pageErrors: [], layouts: [], writes: [] };
page.on('pageerror', error => result.pageErrors.push(error.message));
page.on('request', request => {
  if (request.method() === 'PUT' && request.url().includes('/config/sources/')) result.writes.push(request.url());
});
const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
  await globalThis.workbench.commands.executeCommand(id, ...args);
}, { id, args });
const shot = async (name, area) => {
  await expect(area).toBeVisible();
  const bounds = await area.evaluate(el => ({ width: el.clientWidth, height: el.clientHeight, overflow: el.scrollWidth - el.clientWidth }));
  result.layouts.push({ name, ...bounds });
  await page.screenshot({ path: join(artifacts, name + '.png') });
  assert(bounds.overflow <= 1, name + ' 横向溢出 ' + bounds.overflow);
};
const contrast = async (name, selector) => {
  if (process.env.BACKYARD_ENTITIES_CONTRAST !== '1') return;
  const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
  const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
    '--cdp', 'http://127.0.0.1:' + port, '--selector', selector], { timeout: 30000 });
  await writeFile(join(artifacts, name + '.log'), stdout + stderr);
};
try {
  page.setDefaultTimeout(12000);
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands && performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length);
  const quick = page.locator('.quick-input-widget:visible');
  const settings = page.locator('.settings-editor.backyard-settings:visible');
  const providers = settings.locator('.configuration-entity-content[data-definition-kind=providers]');
  const runtime = page.getByTestId('backyard.gatewayServices.runtime');
  const diagnostics = page.getByTestId('gateway-diagnostics-panel');
  const logs = diagnostics.locator('.gateway-diagnostics-log-list');
  const target = { version: 2, gateway_id: fixture.gatewayId, workspace_id: fixture.workspaceId,
    source_key: 'workspace_root_mutable_override', name: '演示工作区' };
  for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    result.phase = scheme;
    await page.setViewportSize({ width: 1400, height: 800 });
    const selecting = command('workbench.action.selectTheme');
    await quick.locator('input').first().fill(name);
    await quick.locator('.monaco-list-row').filter({ hasText: name }).first().click();
    await selecting;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
    await command('backyard.gateway.runtime', fixture.gatewayId, fixture.workspaceId);
    await expect(runtime.locator('[aria-current=true]')).toBeVisible();
    await shot('runtime-' + scheme, runtime);
    await contrast('runtime-' + scheme, '.part.panel .backyard-react-surface >> .gateway-runtime-summary');
    await page.setViewportSize({ width: 560, height: 730 });
    await shot('runtime-narrow-' + scheme, runtime);
    await runtime.getByRole('button', { name: '查看日志' }).click();
    await page.setViewportSize({ width: 1400, height: 800 });
    await expect(diagnostics.getByRole('checkbox')).toBeChecked();
    const search = diagnostics.getByRole('searchbox');
    await search.fill('no-such-log');
    await expect(logs.getByRole('status')).toBeVisible();
    await search.fill('Workspace API');
    await expect(logs.locator('.gateway-log-label').first()).toBeVisible();
    await search.fill('');
    await diagnostics.getByRole('checkbox').uncheck();
    await expect(logs.locator('.gateway-log-label').first()).toBeVisible();
    for (let step = 0; step < 10 && (await diagnostics.boundingBox()).height > 160; step++) {
      await command('workbench.action.increaseViewHeight');
    }
    const firstLog = logs.locator(':scope > div').first();
    await expect(firstLog).toContainText('可读');
    await expect(firstLog.getByRole('button')).toBeEnabled();
    await expect(firstLog.getByRole('button')).toBeInViewport({ ratio: 0.9 });
    assert((await diagnostics.boundingBox()).height <= 160);
    await shot('diagnostics-' + scheme, diagnostics);
    await contrast('diagnostics-' + scheme, '.part.panel .backyard-react-surface >> .gateway-diagnostics-panel');
    await page.setViewportSize({ width: 560, height: 730 });
    await shot('diagnostics-narrow-' + scheme, diagnostics);
    await command('workbench.action.closePanel');
    await page.setViewportSize({ width: 1400, height: 800 });
    await command('backyard.settings.modelsProviders', target);
    await expect(providers.locator('.configuration-connection-section')).toBeVisible();
    await expect(providers.locator('.configuration-connection-section')).not.toContainText('正在预检');
    await shot('settings-' + scheme, settings);
    await contrast('settings-' + scheme, '.settings-editor.backyard-settings');
    await providers.getByRole('button', { name: /跳到模型列表/ }).click();
    await expect(providers.locator('.configuration-models-section')).toBeInViewport();
    const tree = settings.locator('.settings-toc-container');
    await tree.getByText('Agent 管理', { exact: true }).click();
    await expect(tree.locator('.monaco-list-row.selected .settings-toc-entry')).toHaveText('Agent 列表');
    const agents = settings.locator('.configuration-agents');
    await expect(agents.locator('.configuration-agent-defaults')).toBeVisible();
    await agents.getByText('高级设置与来源', { exact: true }).click();
    await expect(agents.getByRole('button', { name: '打开来源 JSONC', exact: true })).toBeVisible();
    await shot('agent-settings-' + scheme, settings);
    await contrast('agent-settings-' + scheme, '.settings-editor.backyard-settings');
    await settings.getByRole('button', { name: '查找分类' }).click();
    await quick.locator('input').first().fill('代理');
    await quick.locator('.monaco-list-row').filter({ hasText: '网络' }).first().click();
    await expect(settings.locator('.settings-network-content')).toBeVisible();
    await settings.locator('.settings-toc-container').getByText('连接与远程目标', { exact: true }).click();
    await settings.getByRole('button', { name: '切换到 Gateway 设置' }).click();
    await expect(settings.locator('.settings-category-context .settings-scope-button')).toHaveText('Gateway 设置');
    const detail = settings.locator('.gateway-connection-detail');
    await expect(detail).toContainText('添加 SSH 连接');
    await shot('connections-' + scheme, settings);
    await settings.getByRole('button', { name: '添加 SSH 连接', exact: true }).click();
    const form = detail.locator('.gateway-connection-editor');
    await expect(form).toBeVisible();
    await form.getByRole('button', { name: '取消', exact: true }).click();
    await expect(form).toBeHidden();
    await expect(detail).toContainText('选择已有连接');
    await command('backyard.settings.modelsProviders', target);
    await page.setViewportSize({ width: 560, height: 730 });
    const compact = settings.locator('.settings-compact-navigation select');
    await expect(compact).toBeVisible();
    const options = await compact.locator('option').allTextContents();
    assert(options.includes('Agent 管理 › Agent 列表'));
    assert(!options.includes('Agent 管理') && !options.includes('界面与编辑器'));
    assert(!options.some(text => text.startsWith('插件 › ') || text.startsWith('连接与远程目标 › ')));
    for (const text of options) {
      const [parent, child] = text.split(' › ');
      assert.notEqual(child, parent, '分类与子组重名 ' + text);
    }
    await expect(settings.locator('.settings-category-context .settings-scope-button')).toHaveText('home');
    await providers.locator('.configuration-definition-selector nav button').first().click();
    await expect(providers.locator('.configuration-connection-section')).toBeVisible();
    await shot('settings-narrow-' + scheme, providers);
    await providers.locator('.configuration-provider-back').click();
    await expect(providers.locator('.configuration-definition-selector')).toBeVisible();
    await command('workbench.action.closeActiveEditor');
  }
  if (process.env.BACKYARD_ENTITIES_CONTRAST === '1') {
    result.phase = 'alpine-lake';
    await page.setViewportSize({ width: 1400, height: 800 });
    const selecting = command('backyard.appearance.selectPluginTheme');
    await quick.getByText('雪山湖泊 · Alpine Lake', { exact: true }).click();
    await selecting;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(/backyard-theme-composer-ornament/);
    await command('backyard.settings.modelsProviders', target);
    await expect(providers.locator('.configuration-connection-section')).toBeVisible();
    await expect(providers.locator('.configuration-connection-section')).not.toContainText('正在预检');
    await shot('settings-alpine', settings);
    await contrast('settings-alpine', '.settings-editor.backyard-settings');
    const readingPage = element => {
      const pane = getComputedStyle(element.closest('.editor-container'));
      return { background: pane.backgroundColor, color: pane.color };
    };
    const expected = await settings.evaluate(readingPage);
    await command('backyard.gateway.providerUsage');
    const usage = page.locator('.provider-usage-editor:visible');
    const panel = usage.locator('.provider-usage');
    await expect(panel.locator('h3').first()).toBeVisible();
    assert.deepEqual(await usage.evaluate(readingPage), expected);
    await expect(usage.locator('.backyard-react-surface')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await expect(panel.locator('h2')).toHaveCSS('color', expected.color);
    await expect(panel.locator('input[type=date]').first()).toHaveCSS('color-scheme', 'dark');
    await shot('usage-alpine', panel);
    await contrast('usage-alpine', '.provider-usage-editor .backyard-react-surface >> .provider-usage');
    await command('workbench.action.closeActiveEditor');
    await command('backyard.gateway.runtime', fixture.gatewayId, fixture.workspaceId);
    await expect(runtime.locator('[aria-current=true]')).toBeVisible();
    await shot('runtime-alpine', runtime);
    await contrast('runtime-alpine', '.part.panel .backyard-react-surface >> .gateway-runtime-summary');
    await runtime.getByRole('button', { name: '查看日志' }).click();
    await expect(logs.locator('.gateway-log-label').first()).toBeVisible();
    await shot('diagnostics-alpine', diagnostics);
    await contrast('diagnostics-alpine', '.part.panel .backyard-react-surface >> .gateway-diagnostics-panel');
  }
  assert.deepEqual(result.writes, []);
  result.phase = 'completed';
} catch (error) {
  await page.screenshot({ path: join(artifacts, 'layout-failure.png') });
  throw error;
} finally {
  await browser.close();
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
