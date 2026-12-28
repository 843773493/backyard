import { userDataSelection } from './user_data_selection.mjs';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { parse } from 'jsonc-parser';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { captureRealtimeSocket, observeRealtime } from '../../../support/workbench/realtime.mjs';

const { baseUrl, gatewayId, workspaceId, remote, alternate, sessions } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const remoteName = remote.connection_id.slice(-8) + ' · 开发机 B';
const alternateName = alternate.connection_id.slice(-8) + ' · 开发机 B';
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const result = { phase: 'opening', pageErrors: [], writes: [], layouts: [] };
const profile = await mkdtemp(join(tmpdir(), 'user-data-'));
const browser = await chromium.launchPersistentContext(profile, {
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, args: ['--remote-debugging-port=0'],
  hasTouch: true, permissions: ['clipboard-read', 'clipboard-write'], viewport: { width: 1400, height: 840 },
});
const page = browser.pages()[0];
const watch = viewer => {
  viewer.on('pageerror', error => result.pageErrors.push(error.message));
  const observation = observeRealtime(viewer);
  return () => Array.from(observation.active.keys()).filter(request =>
    new URL(request.url).pathname === '/api/gateway/config/user-data/events').length;
};
const observing = watch(page);
let peer;
try {
  page.setDefaultTimeout(15000);
  await page.addInitScript(captureRealtimeSocket);
  page.on('request', request => {
    if (request.method() === 'PUT' && request.url().includes('/config/sources/')) result.writes.push(new URL(request.url()).pathname);
  });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
    await globalThis.workbench.commands.executeCommand(id, ...args);
  }, { id, args });
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands && performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length);
  const source = 'gateway_mutable_override';
  const path = '/api/gateway/config/sources/' + source;
  const initial = page.waitForResponse(response => response.request().method() === 'GET' && new URL(response.url()).pathname === path);
  const open = source_key => command('backyard.settings.openTarget', undefined, { source_key }, { settingsCategory: 'userData' });
  const settings = page.locator('.settings-editor:visible');
  const form = settings.locator('.settings-user-data');
  const memory = form.getByRole('checkbox', { name: '个人记忆' });
  const { selection, applied } = userDataSelection(page);
  const shared = form.locator('.settings-user-data-shared');
  const other = form.locator('.settings-user-data-other');
  const menu = page.locator('.monaco-menu-container:visible');
  const checkMenu = async () => {
    await expect(menu.getByRole('menuitem')).toHaveText(['切换回本机', '让用户数据来源恢复继承', '刷新']);
  };
  await open(source);
  const original = parse((await (await initial).json()).data.jsonc).settings?.gateway?.user_data;
  const expected = { ...original, memory: { enabled: false } };
  await applied('本机');
  await expect(form).not.toContainText(gatewayId);
  await expect(shared.getByRole('heading')).toHaveText('记忆、技能与指令');
  await expect(shared.getByRole('checkbox')).toHaveCount(3);
  await expect(shared.getByText(/删除或停用后.*续聊时可能再次发给模型/)).toBeVisible();
  await expect(shared.getByRole('button', { name: '用户数据来源' })).toHaveCount(1);
  await expect(other.getByRole('heading')).toHaveText('其他数据');
  await expect(other.getByRole('button')).toHaveText([/模型与 Provider.*独立配置/, /模型方案.*独立配置/, /凭据.*当前 Gateway/]);
  const details = form.getByRole('button', { name: '来源详情' });
  const more = form.getByRole('button', { name: '来源操作' });
  await details.hover();
  await expect(page.getByRole('tooltip').filter({ hasText: '保留两端原数据' })).toBeVisible();
  await page.screenshot({ path: join(artifacts, 'hover.png') });
  await page.mouse.move(0, 0);
  await expect(page.getByRole('tooltip').filter({ hasText: '保留两端原数据' })).toBeHidden();
  await page.screenshot({ path: join(artifacts, 'local.png') });
  await expect(form.getByRole('checkbox')).toHaveCount(3);
  await expect(memory).toBeChecked();
  await memory.press('Space');
  await expect(memory).not.toBeChecked();
  await expect(memory).toBeFocused();

  result.phase = 'shared-draft';
  await command('settings.switchToJSON');
  const text = page.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  await text.click();
  await page.keyboard.press('Control+A');
  await page.keyboard.press('Control+C');
  const jsonc = await page.evaluate(() => navigator.clipboard.readText());
  assert.deepEqual(parse(jsonc).settings.gateway.user_data, expected);
  // 无效 JSONC 必须显示错误并保留原草稿，修正前不能保存。
  await command('editor.action.insertSnippet', { snippet: '{' });
  await open(source);
  const error = settings.getByRole('alert').filter({ hasText: '来源草稿 JSONC 无效' });
  await expect(error).toBeVisible();
  await expect(other.getByRole('button')).toHaveCount(3);
  result.invalidDraft = await error.innerText();
  await command('settings.switchToJSON');
  await text.click();
  // 只改未保存的 JSONC，模拟目录已移除的旧选择，不向该目标发起请求。
  const missing = { gateway_id: 'gateway_' + 'a'.repeat(32), connection_id: 'removed-route' };
  const changed = parse(jsonc);
  changed.settings.gateway.user_data.shared_source = missing;
  await page.keyboard.press('Control+A');
  // 按完整片段替换，避免逐字符输入触发 Monaco 自动补全括号。
  await command('editor.action.insertSnippet', { snippet: JSON.stringify(changed, null, 2).replaceAll('$', '\\$') });
  await expect(text).toContainText('removed-route');
  await open(source);
  await expect(selection).toHaveText('未登记的连接');
  await details.click();
  await expect(form).toContainText(missing.connection_id);
  await details.click();
  await expect(form.getByRole('status')).toContainText('当前生效来源为 本机');
  await expect(form).toContainText('其他设备');
  await selection.click({ button: 'right' });
  await page.getByRole('menuitem', { name: '切换回本机' }).click({ delay: 150 });
  await expect(selection).toHaveText('本机');
  assert.deepEqual(result.writes, []);

  result.phase = 'second-client';
  peer = await chromium.launchPersistentContext(await mkdtemp(join(tmpdir(), 'user-data-peer-')), {
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  const viewer = peer.pages()[0];
  const peerObserving = watch(viewer);
  await viewer.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await viewer.waitForFunction(() => !!globalThis.workbench?.commands);
  await viewer.evaluate(key => globalThis.workbench.commands.executeCommand(
    'backyard.settings.openTarget', undefined, { source_key: key }, { settingsCategory: 'userData' }), source);
  const otherMemory = viewer.locator('.settings-editor:visible .settings-user-data section').filter({ hasText: '个人记忆' });
  await expect(otherMemory.getByRole('checkbox')).toBeChecked();
  await expect.poll(observing).toBe(1);
  await expect.poll(peerObserving).toBe(1);
  await page.bringToFront();
  result.phase = 'hot-apply';
  await page.setViewportSize({ width: 560, height: 800 });
  await selection.press('Enter');
  const choices = page.locator('.backyard-search-dropdown:visible').getByRole('option');
  await expect(choices).toHaveCount(3);
  for (const label of [alternateName, remoteName]) {
    const option = choices.filter({ hasText: label });
    await expect(option).toContainText('已连接');
    await expect(option).toBeInViewport();
  }
  await page.screenshot({ path: join(artifacts, 'same-name.png') });
  await choices.filter({ hasText: remoteName }).tap();
  await expect(selection).toHaveText(remoteName);
  await details.press('Enter');
  await expect(form).toContainText(remote.connection_id);
  await expect(form).not.toContainText(alternate.connection_id);
  assert((await form.evaluate(node => node.scrollWidth - node.clientWidth)) <= 1);
  await page.screenshot({ path: join(artifacts, 'narrow-detail.png') });
  await details.press('Enter');
  await selection.click({ button: 'right' });
  await checkMenu();
  await page.keyboard.press('Escape');
  await more.tap();
  await checkMenu();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 1400, height: 840 });
  await expect(form.getByRole('status')).toContainText('当前生效来源为 本机');
  const receipt = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === path);
  await command('workbench.action.files.save');
  const response = await receipt;
  assert.equal(response.status(), 200, await response.text());
  const { data, request_id } = await response.json();
  assert.equal(request_id, response.headers()['x-request-id']);
  assert.equal(data.gateway_id, gatewayId);
  assert(data.edit.source_saved && data.edit.layer_imported && !data.status.restart_required);
  assert.deepEqual(parse(data.jsonc).settings.gateway.user_data,
    { ...expected, shared_source: remote });
  await expect(form.locator('section').filter({ hasText: '个人记忆' })).toContainText('已停用');
  await expect(form.getByRole('checkbox', { name: '用户级 Skill' })).toBeChecked();
  await expect(form.getByRole('checkbox', { name: '用户级 AGENTS.md' })).toBeChecked();
  result.saved = { request_id, state: data.edit.state, revision: data.active_revision };
  await expect(otherMemory).toContainText('已停用');
  await userDataSelection(viewer).applied(remoteName);
  await applied(remoteName);
  await expect(form).not.toContainText(remote.gateway_id);
  await expect(form).not.toContainText(remote.connection_id);
  await details.click();
  await expect(form).toContainText(remote.gateway_id);
  await expect(form).toContainText(remote.connection_id);
  await details.click();
  await page.mouse.move(0, 0);
  await expect(form.locator('.settings-user-data-details')).toHaveCount(0);
  await page.screenshot({ path: join(artifacts, 'remote.png') });
  await selection.click();
  await expect(page.getByRole('option', { selected: true }).filter({ hasText: '开发机 B' })).toBeVisible();
  await page.screenshot({ path: join(artifacts, 'picker.png') });
  await page.keyboard.press('Escape');
  result.phase = 'active-observers';
  await expect(shared.locator('section').filter({ hasText: '用户级 AGENTS.md' })).toContainText('已就绪');
  await other.locator('[data-category=vault]').press('Enter');
  await expect(settings.locator('.settings-vault')).toContainText(gatewayId);
  for (const id of sessions) {
    const row = page.getByTestId(`catalog-node-${JSON.stringify([gatewayId, workspaceId])}-${id}`);
    await row.locator(`button[data-session-id="${id}"]`).click();
    await expect(page.locator(`section.backyard-thread[data-session-id="${id}"]`).getByTestId('composer-input')).toBeVisible();
    await expect.poll(peerObserving).toBe(1);
  }
  await open(source);
  await applied(remoteName);
  await expect.poll(observing).toBe(1);
  result.phase = 'reconnect';
  const connected = page.waitForEvent('websocket', socket => new URL(socket.url()).pathname === '/api/gateway/realtime');
  await page.evaluate(() => globalThis.observedRealtimeSocket.close());
  await connected;
  await expect.poll(observing).toBe(1);
  await expect(form.locator('section').filter({ hasText: '个人记忆' })).toContainText('已停用');
  await applied(remoteName);
  await expect.poll(peerObserving).toBe(1);
  await peer.close();
  peer = undefined;
  await expect.poll(observing).toBe(1);
  await more.click();
  await expect(page.getByRole('menuitem', { name: '让用户数据来源恢复继承' })).toBeVisible();
  await page.screenshot({ path: join(artifacts, 'actions.png') });
  await page.getByRole('menuitem', { name: '切换回本机' }).click({ delay: 150 });
  await expect(selection).toHaveText('本机');
  await expect(form.getByRole('status')).toContainText('开发机 B');
  const restored = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === path);
  await command('workbench.action.files.save');
  const localResponse = await restored;
  assert.equal(localResponse.status(), 200);
  assert.deepEqual(parse((await localResponse.json()).data.jsonc).settings.gateway.user_data,
    { ...expected, shared_source: { gateway_id: null, connection_id: null } });
  await applied('本机');
  result.recovered = true;
  result.phase = 'inherit';
  const activeTab = page.locator('.tabs-container .tab.active');
  await expect(activeTab).not.toHaveClass(/\bdirty\b/);
  await more.press('Enter');
  await page.getByRole('menuitem', { name: '让用户数据来源恢复继承' }).click({ delay: 150 });
  // 父层同样选择本机，需要等菜单命令确实移除覆盖，不能凭选择器文本判定。
  await expect(activeTab).toHaveClass(/\bdirty\b/);
  const inherited = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === path);
  await settings.getByRole('button', { name: '保存来源', exact: true }).click();
  const inheritedResponse = await inherited;
  assert.equal(inheritedResponse.status(), 200);
  assert.deepEqual(parse((await inheritedResponse.json()).data.jsonc).settings.gateway.user_data, expected);
  await applied('本机');

  result.phase = 'themes';
  for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const quick = page.locator('.quick-input-widget:visible');
    const selecting = command('workbench.action.selectTheme');
    await quick.locator('input').first().fill(name);
    await quick.locator('.monaco-list-row').filter({ hasText: name }).first().click();
    await selecting;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
    for (const width of [1400, 560]) {
      await page.setViewportSize({ width, height: 800 });
      await expect(form).toBeVisible();
      const overflow = await form.evaluate(node => node.scrollWidth - node.clientWidth);
      result.layouts.push({ scheme, width, overflow });
      await page.screenshot({ path: join(artifacts, scheme + '-' + width + '.png') });
      assert(overflow <= 1);
    }
    if (process.env.BACKYARD_ENTITIES_CONTRAST === '1') {
      const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
      const contrast = async (suffix, selector) => {
        const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
          '--cdp', 'http://127.0.0.1:' + port, '--selector', selector], { timeout: 30000 });
        await writeFile(join(artifacts, scheme + suffix + '.log'), stdout + stderr);
      };
      await contrast('', '.settings-management-body .backyard-react-surface >> .settings-user-data');
      await selection.press('Enter');
      await expect(page.locator('.backyard-search-dropdown:visible')).toBeVisible();
      await contrast('-picker', '.backyard-search-dropdown');
      await page.keyboard.press('Escape');
      await more.press('Enter');
      await expect(page.getByRole('menuitem', { name: '刷新' })).toBeVisible();
      await contrast('-menu', '.monaco-menu-container');
      await page.keyboard.press('Escape');
    }
  }
  result.phase = 'readonly';
  await open('inline:0');
  await expect(selection).toBeDisabled();
  await expect(form.locator('input:disabled')).toHaveCount(3);
  await expect(memory).toBeChecked();
  assert.deepEqual(result.writes, [path, path, path]);
  result.phase = 'completed';
} catch (error) {
  await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  await peer?.close();
  await browser.close();
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
