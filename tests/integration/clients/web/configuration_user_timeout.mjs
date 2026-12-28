import { userDataSelection } from './user_data_selection.mjs';
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const { baseUrl, gatewayId, remote } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const result = { phase: 'open', pageErrors: [], writes: [], reads: [], saves: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
const page = await browser.newPage();
const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
const form = page.locator('.settings-editor:visible .settings-user-data');
const action = name => form.getByRole('button', { name, exact: true });
const { selection, choose, applied } = userDataSelection(page);
const select = () => choose('开发机 B');
const editor = form.getByRole('textbox', { name: 'AGENTS.md' });
const edit = action('编辑用户级 AGENTS.md');
const save = async owner => {
  const pending = page.waitForResponse(response => response.request().method() === 'PUT' &&
    new URL(response.url()).pathname === '/api/gateway/config/sources/gateway_mutable_override');
  await command('workbench.action.files.save');
  const response = await pending;
  const { data, request_id } = await response.json();
  assert.equal(data.gateway_id, gatewayId);
  assert(data.edit.source_saved && !data.status.restart_required);
  result.saves.push(request_id);
  await applied(owner === gatewayId ? '本机' : '开发机 B');
};
try {
  page.setDefaultTimeout(20000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    if (new URL(request.url()).pathname !== '/api/gateway/config/user-data/files') return;
    (request.method() === 'GET' ? result.reads : result.writes).push(request.headers()['x-backyard-target-gateway-id']);
  });
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  await command('backyard.settings.openTarget', undefined, { source_key: 'gateway_mutable_override' }, { settingsCategory: 'userData' });
  await select();
  await save(remote.gateway_id);
  result.phase = 'timeout';
  const started = performance.now();
  await edit.click();
  await expect.poll(() => result.reads.length).toBe(1);
  const memory = form.getByRole('checkbox', { name: '个人记忆' });
  await memory.uncheck();
  await expect(memory).not.toBeChecked();
  await memory.check();
  await expect(selection).toBeEnabled();
  await expect(action('来源操作')).toBeEnabled();
  const failure = form.getByRole('alert');
  await expect(failure).toBeVisible({ timeout: 22000 });
  result.elapsedMs = performance.now() - started;
  result.error = await failure.innerText();
  assert(result.elapsedMs >= 14000 && result.elapsedMs < 23000);
  await expect(editor).toHaveCount(0);
  await expect(action('保存到当前来源')).toHaveCount(0);
  await action('关闭并清除草稿').click();

  result.phase = 'late-read';
  const held = Promise.withResolvers();
  const release = Promise.withResolvers();
  const done = Promise.withResolvers();
  await page.route('**/user-data/files?kind=instructions', async route => {
    try {
      const response = await route.fetch();
      held.resolve((await response.json()).data);
      await release.promise;
      await route.fulfill({ response });
      done.resolve();
    } catch (error) { held.reject(error); done.reject(error); }
  }, { times: 1 });
  await edit.click();
  try {
    const prior = await held.promise;
    assert.equal(prior.target_gateway_id, remote.gateway_id);
    assert.equal(prior.files[0].text, null);
    await action('关闭并清除草稿').click();
    await choose('本机');
    await save(gatewayId);
    await edit.click();
    await expect(editor).toHaveValue('消费端原件');
    await action('关闭并清除草稿').click();
    await select();
    await save(remote.gateway_id);
    await edit.click();
    await expect(editor).toHaveValue('');
    await editor.fill('重新选择后的未提交草稿');
  } finally { release.resolve(); }
  await done.promise;
  await expect(editor).toHaveValue('重新选择后的未提交草稿');
  assert.deepEqual(result.reads, Array(4).fill(gatewayId));
  assert.deepEqual(result.writes, []);
  result.phase = 'completed';
} catch (error) {
  await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  await browser.close();
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
