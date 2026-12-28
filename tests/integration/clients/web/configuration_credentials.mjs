import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const { baseUrl, gatewayId, workspaceId } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const result = { phase: 'open', pageErrors: [], requests: [], samples: [] };
const contexts = [];
const secret = 'vault-test-' + randomUUID();
const location = { version: 2, gateway_id: gatewayId, workspace_id: workspaceId, source_key: 'workspace_root_mutable_override', name: '定义管理工作区' };
const quick = page => page.locator('.quick-input-widget:visible');
const choice = (page, text) => quick(page).locator('.monaco-list-row').filter({ hasText: text });
const vault = page => page.locator('.settings-vault');
const openVault = page => page.locator('.settings-toc-container').getByText('凭据', { exact: true }).click();
const command = (page, id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
async function enter(page, value, password = false) {
  const field = quick(page).locator(password ? 'input[type=password]' : 'input').first();
  await expect(field).toBeFocused();
  await field.fill(value);
  await field.press('Enter');
}
async function workbench() {
  const profile = await mkdtemp(path.join(tmpdir(), 'credentials-'));
  const context = await chromium.launchPersistentContext(profile, { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, viewport: { width: 1360, height: 920 }, args: ['--remote-debugging-port=0'] });
  contexts.push(context);
  const page = context.pages()[0];
  const client = contexts.length;
  page.setDefaultTimeout(12000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (!url.pathname.startsWith('/api/')) return;
    result.requests.push({ client, path: url.pathname, method: request.method() });
  });
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command(page, 'backyard.settings.modelsProviders', location, 'mcp-plugin-replay');
  await expect(page.locator('.configuration-entities[data-definition-kind="providers"]')).toBeVisible();
  return { page, profile };
}
async function contrast(page, profile) {
  if (process.env.BACKYARD_ENTITIES_CONTRAST !== '1') return;
  const [port] = (await readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
  await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
  for (const [theme, css] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const selecting = command(page, 'workbench.action.selectTheme');
    await quick(page).locator('input').fill(theme);
    await choice(page, theme).first().click();
    await selecting;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + css + '(?: |$)'));
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + port, '--selector', '.backyard-react-surface >> .settings-vault'], { timeout: 25000 });
    await writeFile(path.join(artifacts, 'contrast-credentials-' + css + '.log'), stdout + stderr);
    await page.screenshot({ path: path.join(artifacts, 'credentials-' + css + '.png') });
    assert(!(stdout + stderr).includes('[低对比度]'));
  }
}
const receipt = (page, method) => page.waitForResponse(response => response.request().method() === method
  && new URL(response.url()).pathname.startsWith('/api/gateway/secrets')).then(metadata);
async function metadata(response) {
  const body = await response.text();
  assert(!body.includes(secret));
  assert.equal(response.status(), 200);
  const { data, request_id } = JSON.parse(body);
  assert.equal(request_id, response.headers()['x-request-id']);
  assert.equal(data.gateway_id, gatewayId);
  assert(!JSON.stringify(data).includes('"value":'));
  return data;
}

// 在真实服务提交后仅丢弃回执，客户端只能查询当前状态，不能自动重放。
async function loseReceipt(page, method, submit) {
  const path = '**/api/gateway/secrets**';
  let published;
  const intercept = async route => {
    if (route.request().method() !== method || published) return route.continue();
    published = await metadata(await route.fetch());
    await route.abort('failed');
  };
  await page.route(path, intercept);
  try {
    await submit();
    const notice = page.locator('.notification-list-item-message').filter({ hasText: method === 'POST' ? '密钥创建结果未知' : '原密钥操作未确认成功' });
    await expect(notice).toBeVisible();
    assert(published);
    await command(page, 'notifications.hideToasts');
    return published;
  } finally { await page.unroute(path, intercept); }
}

try {
  const { page: owner, profile } = await workbench();
  const { page: editor } = await workbench();
  result.phase = 'create';
  const first = receipt(owner, 'GET');
  await openVault(owner);
  await first;
  await expect(vault(owner)).toContainText(gatewayId);
  await owner.getByRole('button', { name: '管理凭据', exact: true }).click();
  await choice(owner, '新建凭据 · 模型服务').click();
  await enter(owner, '模型凭据一');
  const { item } = await loseReceipt(owner, 'POST', () => enter(owner, secret, true));
  await owner.getByRole('button', { name: '管理凭据', exact: true }).click();
  await choice(owner, '查询未确认的创建').filter({ hasText: item.id }).click();
  await expect(quick(owner)).toContainText('已确认密钥资源存在');
  await choice(owner, item.id).click();
  assert.equal(item.purpose, 'model');
  assert.deepEqual(item.bindings, []);
  await choice(owner, item.name).click();
  await choice(owner, '重命名密钥').click();
  await enter(owner, '模型凭据二');
  await choice(owner, '模型凭据二').click();
  await choice(owner, '更换凭据值').click();
  await enter(owner, secret + '-rotated', true);
  await expect(choice(owner, '模型凭据二')).toContainText('版本 3');
  await owner.keyboard.press('Escape');
  await expect(vault(owner)).toContainText('版本 3');
  result.phase = 'binding';
  const form = editor.locator('.configuration-entities[data-definition-kind="providers"]');
  const advanced = form.locator('.configuration-probe-more').filter({ hasText: '测试选项与诊断' });
  if (!(await advanced.evaluate(element => element.open))) await advanced.locator(':scope > summary').press('Enter');
  await form.getByLabel('连接编辑结束后自动获取一次模型', { exact: true }).uncheck();
  await form.getByRole('button', { name: '设置 API 密钥', exact: true }).first().click();
  await choice(editor, '模型凭据二').click();
  await expect(choice(editor, '绑定到此目标')).toContainText('https://provider.invalid/v1');
  const bound = await loseReceipt(editor, 'PUT', () => choice(editor, '绑定到此目标').click());
  const binding = bound.items.find(entry => entry.id === item.id);
  await expect(form.locator('[data-credential-scope="provider"]')).not.toContainText('模型凭据二');
  await form.getByRole('button', { name: '设置 API 密钥', exact: true }).first().click();
  await choice(editor, '模型凭据二').click();
  await expect(form.locator('[data-credential-scope="provider"]')).toContainText('模型凭据二');
  assert.deepEqual(binding.bindings.map(entry => [entry.provider_id, entry.target]), [['mcp-plugin-replay', 'https://provider.invalid/v1']]);
  await owner.locator('.settings-management-actions').getByRole('button', { name: '刷新' }).click();
  await expect(vault(owner)).toContainText('版本 4');
  await expect(vault(owner)).toContainText('mcp-plugin-replay');
  await contrast(owner, profile);
  result.phase = 'filter';
  await owner.setViewportSize({ width: 730, height: 860 });
  const query = vault(owner).getByRole('searchbox');
  await query.fill('没有此凭据');
  await expect(vault(owner).locator('article')).toHaveCount(0);
  await query.fill('mcp-plugin-replay');
  await expect(vault(owner).locator('article')).toHaveCount(1);
  await owner.screenshot({ path: path.join(artifacts, 'credentials-narrow.png') });
  await query.fill('');
  const row = vault(owner).getByRole('button', { name: '模型凭据二', exact: true });
  await row.focus();
  await row.press('Enter');
  await choice(owner, '解除此绑定').click();
  const unbound = receipt(owner, 'PUT');
  await owner.locator('.monaco-dialog-box').getByRole('button', { name: '解除此绑定' }).click();
  assert.deepEqual((await unbound).items.find(entry => entry.id === item.id).bindings, []);
  await expect(vault(owner)).toContainText('版本 5');
  result.phase = 'metadata';
  result.samples = await owner.evaluate(async gateway => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const samples = [];
    for (let i = 0; i <= 20; i++) {
      const start = performance.now();
      const response = await fetch('/api/gateway/secrets', { cache: 'no-store', headers: { 'X-Local-Token': token, 'X-Backyard-Target-Gateway-Id': gateway } });
      const raw = await response.text(), body = JSON.parse(raw);
      if (!response.ok || !body.request_id || body.request_id !== response.headers.get('X-Request-ID')) throw new Error('元数据读取失败');
      samples.push({ ms: performance.now() - start, bytes: new TextEncoder().encode(raw).length, count: body.data.items.length, request_id: body.request_id });
    }
    return samples;
  }, gatewayId);
  result.first = result.samples.shift();
  const sorted = result.samples.map(sample => sample.ms).sort((a, b) => a - b);
  result.warm = { p50: sorted[9], p95: sorted[18], max: sorted[19] };
  const before = result.requests.length;
  await owner.waitForTimeout(1500);
  result.idle = result.requests.slice(before);
  assert.deepEqual(result.idle, []);
  result.phase = 'delete';
  await row.click();
  await choice(owner, '删除密钥').click();
  const deleted = await loseReceipt(owner, 'DELETE',
    () => owner.locator('.monaco-dialog-box').getByRole('button', { name: '删除密钥' }).click());
  assert(!deleted.items.some(entry => entry.id === item.id));
  result.writes = result.requests.filter(request => request.path.startsWith('/api/gateway/secrets') && request.method !== 'GET');
  assert.deepEqual(result.writes.map(request => request.method), ['POST', 'PUT', 'PUT', 'PUT', 'PUT', 'DELETE']);
  await expect(vault(owner).locator('article')).toHaveCount(0);
  assert(!result.requests.some(request => request.path.endsWith('/llm/discover') || request.path.endsWith('/llm/test')));
  result.phase = 'completed';
} catch (error) {
  console.error(result.phase, String(error).replaceAll(secret, '[redacted]'));
  process.exitCode = 1;
  for (const [i, context] of contexts.entries()) await context.pages()[0].screenshot({ path: path.join(artifacts, 'failure-' + i + '.png') });
} finally {
  await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
  await Promise.all(contexts.map(context => context.close()));
}
