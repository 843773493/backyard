import { userDataSelection } from './user_data_selection.mjs';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { captureRealtimeSocket } from '../../../support/workbench/realtime.mjs';

const { baseUrl, gatewayId } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const profile = await mkdtemp(join(tmpdir(), 'user-import-'));
const browser = await chromium.launchPersistentContext(profile, {
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, args: ['--remote-debugging-port=0'],
  viewport: { width: 1400, height: 840 },
});
const page = browser.pages()[0];
const result = { phase: 'select', pageErrors: [], operations: [], layouts: [] };
const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
const form = page.locator('.settings-editor:visible .settings-user-data');
const action = name => form.getByRole('button', { name, exact: true });
const preview = action('导入本机数据到 开发机 B');
const group = form.locator('.settings-user-data-actions').filter({ hasText: '逐项对照' });
const item = name => group.locator('article').filter({ hasText: name });
const close = action('关闭并清除草稿');
try {
  page.setDefaultTimeout(20000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  await page.addInitScript(captureRealtimeSocket);
  page.on('request', request => {
    if (!request.url().endsWith('/import/confirm')) return;
    const payload = request.postDataJSON();
    result.operations.push({ id: payload.operation_id, replace: payload.replace,
      keys: Object.keys(payload).sort(), owner: request.headers()['x-backyard-target-gateway-id'] });
  });
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands && performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length);
  await command('backyard.settings.openTarget', undefined, { source_key: 'gateway_mutable_override' }, { settingsCategory: 'userData' });
  const { selection, choose, applied } = userDataSelection(page);
  await choose('开发机 B');
  await expect(preview).toHaveCount(0);
  await command('workbench.action.files.save');
  await applied('开发机 B');
  result.phase = 'preview';
  await preview.click();
  const replace = item('AGENTS.md').getByRole('checkbox');
  await expect(replace).not.toBeChecked();
  await expect(item('AGENTS.md')).toContainText('目标已有指令');
  await expect(item('AGENTS.md')).toContainText('本机指令原件');
  await expect(action('确认导入所选 0 项')).toBeDisabled();
  await replace.press('Space');
  await choose('本机');
  await expect(group).toHaveCount(0);
  await choose('开发机 B');
  await preview.click();
  await expect(replace).not.toBeChecked();
  const reconnect = page.waitForEvent('websocket', socket => new URL(socket.url()).pathname === '/api/gateway/realtime');
  await page.evaluate(() => globalThis.observedRealtimeSocket.close());
  await reconnect;
  await expect(group).toHaveCount(0);
  await preview.click();
  await expect(replace).not.toBeChecked();
  assert.deepEqual(result.operations, []);

  result.phase = 'themes';
  for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const quick = page.locator('.quick-input-widget:visible');
    const selecting = command('workbench.action.selectTheme');
    await quick.locator('input').first().fill(name);
    await quick.locator('.monaco-list-row').filter({ hasText: name }).first().click();
    await selecting;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
    for (const width of [1400, 620]) {
      await page.setViewportSize({ width, height: 820 });
      await replace.scrollIntoViewIfNeeded();
      const overflow = await group.evaluate(node => node.scrollWidth - node.clientWidth);
      result.layouts.push({ scheme, width, overflow });
      await page.screenshot({ path: join(artifacts, scheme + '-' + width + '.png') });
      assert(overflow <= 1);
    }
    if (process.env.BACKYARD_ENTITIES_CONTRAST === '1') {
      const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', 'http://127.0.0.1:' + port, '--selector', '.settings-management-body .backyard-react-surface >> .settings-user-data-actions article'], { timeout: 30000 });
      await writeFile(join(artifacts, scheme + '.log'), stdout + stderr);
    }
  }
  await page.setViewportSize({ width: 1400, height: 840 });
  result.phase = 'lost-receipt';
  // 原写入真实送达，只丢弃首次返回。后续只能按原操作核验。
  await page.route('**/import/confirm', async route => {
    const response = await route.fetch();
    assert.equal((await response.json()).data.state, 'committed');
    await route.abort('failed');
  }, { times: 1 });
  await item('面板手工记忆').getByRole('checkbox').check();
  await item('panel-example').getByRole('checkbox').check();
  await action('确认导入所选 2 项').click();
  await expect(group.getByRole('alert')).toBeVisible();
  assert.equal(result.operations.length, 1);
  await action('核验原回执').click();
  await expect(item('面板手工记忆')).toContainText('已提交');
  await close.click();
  await preview.click();
  await expect(item('面板手工记忆').getByRole('checkbox')).toBeDisabled();
  await expect(item('panel-example').getByRole('checkbox')).not.toBeChecked();
  await expect(replace).not.toBeChecked();
  result.phase = 'confirm';
  await item('panel-example').getByRole('checkbox').check();
  await replace.check();
  await action('确认导入所选 2 项').click();
  await expect(item('panel-example')).toContainText('已提交');
  await expect(item('AGENTS.md')).toContainText('已提交');
  assert.deepEqual(result.operations.map(item => item.replace), [false, false, true]);
  assert.equal(new Set(result.operations.map(item => item.id)).size, 3);
  for (const operation of result.operations) {
    assert.deepEqual(operation.keys, ['operation_id', 'preview_token', 'replace']);
    assert.equal(operation.owner, gatewayId);
  }
  await close.click();
  result.phase = 'management';
  await action('查看个人记忆').click();
  await expect(form.locator('pre')).toContainText('面板手工记忆');
  await close.click();
  await action('管理用户级 Skill').click();
  await expect(form.getByRole('textbox', { name: 'panel-example' })).toHaveValue(/本机技能原件/);
  await close.click();
  const editor = form.getByRole('textbox', { name: 'AGENTS.md' });
  await action('编辑用户级 AGENTS.md').click();
  await expect(editor).toHaveValue('本机指令原件');
  result.phase = 'isolate-draft';
  await editor.fill('不应跨来源保留的草稿');
  await choose('本机');
  await expect(editor).toHaveCount(0);
  await choose('开发机 B');
  await action('编辑用户级 AGENTS.md').click();
  await expect(editor).toHaveValue('本机指令原件');
  result.phase = 'late-save';
  // 目标已经提交，原页面收到回执前先切换，旧结果不能重开编辑器或覆盖新选择。
  const committed = Promise.withResolvers();
  const release = Promise.withResolvers();
  const delivered = Promise.withResolvers();
  await page.route('**/user-data/files', async route => {
    try {
      const response = await route.fetch();
      committed.resolve((await response.json()).data);
      await release.promise;
      await route.fulfill({ response });
      delivered.resolve();
    } catch (error) { committed.reject(error); delivered.reject(error); }
  }, { times: 1 });
  await editor.fill('编辑后的目标指令');
  await action('保存到当前来源').click();
  try {
    const receipt = await committed.promise;
    assert.equal(receipt.state, 'committed');
    result.saved = receipt.operation_id;
    await choose('本机');
    await expect(editor).toHaveCount(0);
  } finally { release.resolve(); }
  await delivered.promise;
  await expect(selection).toHaveText('本机');
  await expect(editor).toHaveCount(0);
  await choose('开发机 B');
  await action('编辑用户级 AGENTS.md').click();
  await expect(editor).toHaveValue('编辑后的目标指令');
  result.phase = 'completed';
} catch (error) {
  await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  await browser.close();
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
