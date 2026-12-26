import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { captureRealtimeSocket, observeRealtime } from '../../../../support/workbench/realtime.mjs';
import { pluginQuickOption, selectPluginScope, selectPluginWorkspace, waitForPluginWorkbench } from '../../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BACKYARD_PRESENTATION_INPUT);
const result = { images: [], lookups: [], external: [], errors: [], contrast: [], sent: [] };
let setupRequest;
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--remote-debugging-address=127.0.0.1', '--remote-debugging-port=' + input.cdpPort] });
const page = await browser.newPage({ viewport: { width: 1680, height: 950 } });
const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
page.setDefaultTimeout(12_000);
page.on('pageerror', error => result.errors.push(error.message));
page.on('request', request => {
  const url = new URL(request.url());
  if (url.hostname === 'example.invalid') result.external.push(url.href);
  if (url.pathname.endsWith('/presentation-image')) result.images.push(request.postDataJSON().image);
  if (url.pathname.endsWith('/composer-skills/setup')) {
    setupRequest = request;
    result.lookups.push(request.postDataJSON());
  }
  if (request.method() === 'POST' && url.pathname.endsWith('/messages')) result.sent.push(url.pathname);
});
try {
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  await page.locator(".part.sidebar").getByText("Guide workspace", { exact: true }).first().waitFor();
  await page.waitForFunction(() => performance.getEntriesByName("code/didHandleExtensionPoint/themes", "mark").length > 0);
  await command('workbench.action.quickOpen', input.sessionUri);
  await page.locator('[data-quick-input-id="link:' + input.sessionUri + '"]').click();
  const draft = page.getByTestId('composer-input').first();
  await draft.fill('Original');
  await command('workbench.action.splitEditorRight');
  await command('workbench.view.extensions');
  await selectPluginScope(page, 'gateway');
  const list = page.locator('.service-plugin-packages-view');
  await list.getByRole('listitem', { name: 'Guide gateway', exact: true }).click();
  const section = page.locator('.plugin-presentation:visible');
  await expect(section).toContainText('<script>visible text</script>');
  await expect(section).toContainText('#Guide');
  await expect(section).toContainText('Preview');
  assert(!result.images.includes('example.png'));
  await section.locator('summary').press('Enter');
  await expect.poll(() => section.locator('img').evaluate(node => node.naturalWidth)).toBe(42);
  for (const [theme, width] of [['Light Modern', 40], ['Dark Modern', 41]]) {
    const picker = page.locator('.quick-input-widget:visible');
    await Promise.all([command('workbench.action.selectTheme'), (async () => {
      await picker.locator('input:visible').fill(theme);
      await picker.locator('.quick-input-list .monaco-list-row').filter({ hasText: theme }).first().click();
    })()]);
    await expect.poll(() => page.locator('.plugin-presentation-icon').evaluate(node => node.naturalWidth)).toBe(width);
    result.contrast.push(await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + input.cdpPort, '--selector', '.plugin-presentation'], { timeout: 30_000 }));
    await page.screenshot({ path: join(input.artifacts, theme + '.png') });
  }
  const pick = async label => {
    await section.getByRole('button', { name: label }).click();
    await page.locator('.quick-input-widget:visible .monaco-list-row').filter({ hasText: 'Draft recipient' }).first().click();
  };
  await pick('将示例加入草稿');
  await expect(draft).toHaveValue('Original\nEditable example');
  assert.equal(result.lookups.length, 0);
  await pick('在对话中开始配置');
  await expect(draft).toHaveValue(/^Original\nEditable example\n.*Guide gateway/);
  await expect(page.locator('.composer-skill-chip-name:visible')).toHaveText('$gateway-guide');
  assert.equal(result.lookups.length, 1);
  const channel = list.getByRole('listitem', { name: 'fixture', exact: true });
  await channel.click();
  await expect(section).toContainText('尚未配置账号');
  await pick('在对话中开始配置');
  await expect(page.locator('.composer-skill-chip-name:visible')).toHaveText(['$gateway-guide', '$channel-provider-communication']);
  const protectedDraft = await draft.inputValue();
  assert.match(protectedDraft, /^Original\nEditable example\n.*Guide gateway[\s\S]*fixture/);
  assert.equal(result.lookups.length, 2);
  const identity = setupRequest.postDataJSON();
  assert.equal(identity.package_id, 'proof.channel-fixture');
  assert.equal(identity.contribution_id, 'channel-communication');
  const missing = await page.request.fetch(setupRequest, { data: { ...identity, contribution_id: 'missing' } });
  result.missing = missing.status();
  assert.equal(result.missing, 409);
  const denied = await page.request.post(setupRequest.url(), { data: identity, headers: { 'X-Local-Token': 'invalid' } });
  result.denied = denied.status();
  assert.ok([401, 403].includes(result.denied));
  for (let attempt = 0; attempt < 2; attempt++) {
    await section.getByRole('button', { name: '通道', exact: true }).click();
    const panel = page.locator('.gateway-settings-content .gateway-channels');
    await panel.getByRole('button', { name: '扫码注册', exact: true }).click();
    const dialog = page.getByRole('dialog').filter({ hasText: '添加账号' });
    await expect(dialog.getByAltText('扫码注册', { exact: true })).toBeVisible();
    await expect(dialog.getByRole('button', { name: '确认保存', exact: true })).toBeDisabled();
    await dialog.getByRole('button', { name: '取消', exact: true }).click();
    await expect(dialog).toHaveCount(0);
    await channel.click();
    await expect(section).toContainText('尚未配置账号');
    await expect(draft).toHaveValue(protectedDraft);
    result.cancellations = attempt + 1;
  }
  await selectPluginWorkspace(page, 'Guide workspace');
  await list.getByRole('listitem', { name: 'Guide workspace', exact: true }).click();
  await expect(section.getByRole('button', { name: '在对话中开始配置' })).toBeDisabled();
  await page.setViewportSize({ width: 930, height: 800 });
  await expect(section).toContainText('setup');
  await page.screenshot({ path: join(input.artifacts, 'workspace.png') });
  const peer = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const other = await peer.newPage();
  other.on('pageerror', error => result.errors.push(error.message));
  await other.addInitScript(captureRealtimeSocket);
  const monitor = observeRealtime(other);
  const subscriptions = () => [...monitor.active.keys()].filter(request =>
    new URL(request.url).pathname === '/api/v1/config/events/stream'
    && request.headers['x-backyard-workspace-id'] === input.workspaceId
    && request.headers['x-backyard-target-gateway-id'] === input.gatewayId).length;
  await other.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(other);
  await other.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  await selectPluginWorkspace(other, 'Guide workspace');
  await other.locator('.service-plugin-packages-view').getByRole('listitem', { name: 'Guide workspace', exact: true }).click();
  const peerSetup = other.locator('.plugin-presentation:visible').getByRole('button', { name: '在对话中开始配置' });
  await expect(peerSetup).toBeDisabled();
  await expect.poll(subscriptions).toBe(1);
  result.bindingWrites = [];
  const toggle = async enabled => {
    const editor = page.locator('.service-plugin-editor[data-plugin-id="workspace"]:visible');
    await editor.getByRole('button', { name: enabled ? '启用此范围' : '停用此范围', exact: true }).click();
    const saved = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname === '/api/v1/config/sources/workspace_root_mutable_override');
    await pluginQuickOption(page, '确认保存工作区插件绑定').click();
    const response = await saved;
    const body = await response.json();
    assert.equal(response.status(), 200);
    assert.equal(body.data.workspace_id, input.workspaceId);
    assert.equal(body.request_id, response.headers()['x-request-id']);
    result.bindingWrites.push({ enabled, workspace: body.data.workspace_id, requestId: body.request_id });
    await expect(section.getByRole('button', { name: '在对话中开始配置' })).toBeEnabled({ enabled });
  };
  await toggle(true);
  await expect(peerSetup).toBeEnabled();
  await peer.setOffline(true);
  await other.evaluate(() => window.observedRealtimeSocket.close());
  await expect.poll(subscriptions).toBe(0);
  await toggle(false);
  await expect(peerSetup).toBeEnabled();
  await peer.setOffline(false);
  await expect.poll(subscriptions, { timeout: 15000 }).toBe(1);
  await expect(peerSetup).toBeDisabled();
  // 先卸载工作台文档，让 Playwright 仍能收到真实 socket 的关闭事件。
  await other.goto('about:blank');
  await expect.poll(() => monitor.active.size).toBe(0);
  await peer.close();
  await toggle(true);
  await expect(draft).toHaveValue(protectedDraft);
  result.peerReleased = true;
  assert.deepEqual(result.external, []);
  assert.deepEqual(result.sent, []);
  assert.deepEqual(result.errors, []);
} finally {
  await page.screenshot({ path: join(input.artifacts, 'last.png') });
  await writeFile(join(input.artifacts, 'presentation.json'), JSON.stringify(result, null, 2));
  await browser.close();
}
