import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';
import { testControl } from '../../../support/e2e_control/browser_client.mjs';

const input = JSON.parse(process.env.BOXTEAM_CHANNEL_BROWSER_INPUT);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_gateway_channels.py');
const result = { phase: 'initialize', pageErrors: [], samples: [], realtime: [], initialization: [] };
const gatewayTarget = { gateway_id: input.gatewayId };
let page, failure;
const command = (page, id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
const panel = page => page.locator('.gateway-channels');

async function api(page, route, body, workspace = false, method = body ? 'POST' : 'GET') {
  return page.evaluate(async ({ route, body, workspace, method, input }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(route, { method,
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential.data.token,
        ...(workspace ? { 'X-BoxTeam-Target-Gateway-Id': input.gatewayId, 'X-BoxTeam-Workspace-Id': input.workspaceId } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}) });
    const raw = await response.text(), envelope = JSON.parse(raw);
    if (!response.ok || !envelope.request_id || envelope.request_id !== response.headers.get('X-Request-ID')) {
      throw new Error(`${route}: ${response.status} ${raw}`);
    }
    return { data: envelope.data, requestId: envelope.request_id, bytes: new TextEncoder().encode(raw).byteLength };
  }, { route, body, workspace, method, input: { gatewayId: input.gatewayId, workspaceId: input.workspaceId } });
}
async function control(route, body) {
  const response = await fetch(`http://127.0.0.1:${input.pluginPort}/test/channels/${route}`, {
    method: body ? 'POST' : 'GET', headers: { 'Content-Type': 'application/json', 'X-Local-Token': input.pluginToken },
    ...(body ? { body: JSON.stringify(body) } : {}) });
  const value = await response.json();
  assert.equal(response.status, 200, JSON.stringify(value));
  return value;
}
async function initialize(page) {
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.setDefaultTimeout(20_000);
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  for (const route of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) {
    result.initialization.push({ route, ...await api(page, route, undefined, route.startsWith('/api/v1/')) });
  }
}
async function openChannels(page) {
  await command(page, 'boxteam.settings.openTarget', { ...gatewayTarget, name: '本机', connection_kind: 'local' },
    { source_scope: 'default' }, { settingsCategory: 'plugins', managementPage: 'channels' });
  await expect(panel(page)).toBeVisible();
  await expect(panel(page).getByRole('button', { name: '已有应用凭据', exact: true })).toBeEnabled();
}
async function selectTheme(page, name, scheme) {
  const selected = command(page, 'workbench.action.selectTheme');
  const picker = page.locator('.quick-input-widget input');
  await expect(picker).toBeVisible();
  await picker.fill(name);
  await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
  await selected;
  await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
}
async function inbound(accountId, sourceId, text) {
  const now = new Date().toISOString();
  return control('inbound', { provider_id: input.providerId, event: {
    event_id: randomUUID(), occurred_at: now, kind: 'message', account_id: accountId,
    message: { source_message_id: sourceId, platform_event_type: 'fixture.direct', occurred_at: now,
      conversation: { conversation_kind: 'direct', conversation_id: 'web-chat', display_name: 'Workbench 测试聊天' },
      sender: { sender_id: 'web-user', display_name: '测试用户', is_self: false, is_bot: false },
      text, trigger_kind: 'direct_text', mention_verified: false, historical: false },
  } });
}
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  const contexts = await Promise.all([browser.newContext({ viewport: { width: 1500, height: 1050 } }), browser.newContext({ viewport: { width: 1500, height: 1050 } })]);
  contexts.forEach((context, index) => run.addCleanup(`BrowserContext ${index}`, () => context.close()));
  page = await contexts[0].newPage();
  const second = await contexts[1].newPage();
  const observer = observeRealtime(page, {
    headers(request, frame) {
      if (request.path === '/api/gateway/channels/events') result.realtime.push({ type: 'headers', headers: frame.headers });
    },
  });
  run.addCleanup('Realtime observer', () => observer.dispose());
  await initialize(page);
  result.phase = 'cold-read';
  let started = performance.now();
  await openChannels(page);
  result.coldUiMs = performance.now() - started;
  await initialize(second); await openChannels(second);
  result.phase = 'qr-expiration-restart';
  await panel(page).getByRole('button', { name: '扫码注册', exact: true }).click();
  const qrDialog = page.getByRole('dialog').filter({ hasText: '添加账号' });
  await expect(qrDialog.getByAltText('扫码注册', { exact: true })).toBeVisible();
  await expect(qrDialog.getByRole('button', { name: '确认保存', exact: true })).toBeDisabled();
  await expect(qrDialog.getByText('已过期', { exact: true })).toBeVisible();
  await qrDialog.getByRole('button', { name: '重新授权', exact: true }).click();
  await expect(qrDialog.getByAltText('扫码注册', { exact: true })).toBeVisible();
  await qrDialog.getByRole('button', { name: '取消', exact: true }).click();
  await expect(qrDialog).toHaveCount(0);
  assert.equal((await api(page, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data.accounts.length, 0);
  result.phase = 'registration';
  const initialInstanceId = (await control('connections')).instance_id;
  await panel(page).getByRole('button', { name: '已有应用凭据', exact: true }).click();
  const registration = page.getByRole('dialog').filter({ hasText: '添加账号' });
  await registration.getByLabel('应用 ID', { exact: true }).fill('workbench-account');
  await registration.getByLabel('应用秘密', { exact: true }).fill('fixture-secret');
  await registration.getByRole('button', { name: '验证凭据', exact: true }).click();
  await expect(registration.getByRole('button', { name: '确认保存', exact: true })).toBeVisible();
  await expect(registration.getByLabel('应用秘密', { exact: true })).toHaveCount(0);
  await registration.getByRole('button', { name: '确认保存', exact: true }).click();
  const accountRow = p => panel(p).locator('.gateway-channel-account');
  await expect(accountRow(page)).toContainText('workbench-account');
  await expect(accountRow(second)).toContainText('workbench-account');
  const afterFirstSave = await control('connections');
  assert.equal(afterFirstSave.instance_id, initialInstanceId, '首次保存账号只能 reconcile，不得重启插件');
  assert.equal(afterFirstSave.starts, 0, '保存不能启动账号');
  await accountRow(page).getByRole('button', { name: '启动', exact: true }).click();
  await expect(accountRow(second)).toContainText('已连接');
  const snapshot = (await api(page, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data;
  const [account] = snapshot.accounts;
  assert.equal(snapshot.accounts.length, 1);
  result.accountId = account.account_id;
  const unboundId = randomUUID();
  await inbound(account.account_id, unboundId, '未绑定时只发现');
  await expect(panel(page)).toContainText('Workbench 测试聊天');
  await expect(panel(second)).toContainText('Workbench 测试聊天');
  assert.equal((await control('sends')).receipts.length, 0);
  result.phase = 'bind-from-session-tree';
  const session = (await api(page, '/api/v1/sessions', { title: '通道真实工作台闭环', agent_id: 'default' }, true)).data;
  result.sessionId = session.session_id;
  const mainThread = session.initial_thread_selection;
  assert.equal(mainThread.model_plan_id, 'default');
  assert.equal(mainThread.session_id, session.session_id);
  result.threadId = mainThread.thread_id;
  result.modelCallIds = await testControl({ action: 'plan_model', session_id: session.session_id,
    thread_id: mainThread.thread_id, interactions: input.modelInteractions });
  await page.locator(`button[data-session-id="${session.session_id}"]`).click({ button: 'right' });
  await page.getByRole('menuitem', { name: '绑定通道…', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '将聊天绑定到此会话', exact: true });
  await expect(dialog).toContainText('群内符合触发条件');
  await expect(dialog.getByRole('button', { name: '绑定通道…', exact: true })).toBeDisabled();
  await dialog.getByRole('radio').check();
  const otherSession = (await api(second, '/api/v1/sessions', { title: '并发改绑目标', agent_id: 'default' }, true)).data;
  const observed = (await api(second, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data;
  await api(second, '/api/gateway/channels/bindings', { target: gatewayTarget, action: 'bind', chat: observed.chats[0].identity,
    binding_target: { gateway_id: input.gatewayId, workspace_id: input.workspaceId, session_id: otherSession.session_id, thread_id: '' },
    expected_revision: 0 });
  const conflicted = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/channels/bindings'
    && response.request().method() === 'POST');
  await dialog.getByRole('button', { name: '绑定通道…', exact: true }).click();
  assert.equal((await conflicted).status(), 409, '选择后并发改绑必须冲突');
  await expect(dialog.getByRole('alert')).toBeVisible();
  await expect(dialog.getByRole('radio')).toBeChecked();
  // 再次选择代表用户已看到新目标，才取得新修订；冲突不静默自动重投。
  await dialog.getByText('当前绑定目标', { exact: true }).click();
  await expect(dialog).toContainText(otherSession.session_id);
  await dialog.getByRole('radio').click();
  await dialog.getByRole('button', { name: '绑定通道…', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(panel(second)).toContainText(session.session_id);
  const connections = await control('connections');
  assert.equal(connections.starts, 1); assert.equal(connections.active, 1);
  assert.equal(connections.event_stream_starts, 1); assert.equal(connections.event_stream_active, 1);
  result.phase = 'execute-and-reply';
  const sourceId = randomUUID();
  await inbound(account.account_id, sourceId, '请回复通道闭环成功');
  await expect.poll(async () => (await control('sends')).receipts.filter(item => item.source_message_id === sourceId).map(item => item.text).join(''),
    { timeout: 60_000 }).toContain(input.expectedReply);
  const before = (await control('sends')).receipts;
  await inbound(account.account_id, sourceId, '重复来源不能再次执行');
  await expect(panel(second)).toContainText('已发送');
  result.sent = before;
  // 同一聊天的发现、绑定和投递只有一行；筛选不能制造重复或改变业务状态。
  await expect(panel(second).locator('.gateway-channel-chat')).toHaveCount(1);
  await panel(second).getByLabel('筛选聊天', { exact: true }).selectOption('unbound');
  await expect(panel(second).locator('.gateway-channel-chat')).toHaveCount(0);
  await panel(second).getByLabel('筛选聊天', { exact: true }).selectOption('bound');
  await expect(panel(second).locator('.gateway-channel-chat')).toHaveCount(1);
  await panel(second).getByLabel('搜索聊天名称、标识或消息', { exact: true }).fill('不存在的聊天');
  await expect(panel(second).locator('.gateway-channel-chat')).toHaveCount(0);
  await panel(second).getByLabel('搜索聊天名称、标识或消息', { exact: true }).fill('');
  await panel(second).getByLabel('筛选聊天', { exact: true }).selectOption('all');
  await selectTheme(second, 'Dark Modern', 'vs-dark');
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-dark.png'), fullPage: true });
  await second.setViewportSize({ width: 760, height: 920 });
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-narrow-dark.png'), fullPage: true });
  await second.setViewportSize({ width: 1500, height: 1050 });

  result.phase = 'warm-reads';
  // 真实离开并重入管理内容：订阅首帧完成后，以可点击控件作为 UI 终点。
  for (let index = 0; index < 20; index++) {
    await page.getByRole('button', { name: '显示配置项', exact: true }).click();
    await expect(panel(page)).toHaveCount(0);
    started = performance.now();
    await page.getByRole('button', { name: '通道', exact: true }).click();
    await expect(panel(page).getByRole('button', { name: '已有应用凭据', exact: true })).toBeEnabled();
    const uiMs = performance.now() - started;
    const beganRead = performance.now();
    const receipt = await api(page, '/api/gateway/channels/snapshot', { target: gatewayTarget });
    result.samples.push({ index, uiMs, httpMs: performance.now() - beganRead, requestId: receipt.requestId, bytes: receipt.bytes });
  }
  result.phase = 'single-client-close-and-reconnect';
  await contexts[0].close(); page = second;
  assert.equal((await control('connections')).active, 1);
  await contexts[1].setOffline(true); await contexts[1].setOffline(false);
  await expect(accountRow(second)).toContainText('已连接');
  await accountRow(second).getByRole('button', { name: '停止', exact: true }).click();
  await expect.poll(async () => (await control('connections')).active).toBe(0);
  await accountRow(second).getByRole('button', { name: '启动', exact: true }).click();
  await expect.poll(async () => (await control('connections')).starts).toBe(2);
  assert.deepEqual((await control('sends')).receipts, before, '关闭/重连/重复事件不能重放回复');
  result.connections = await control('connections');
  // 次要账号操作沿原 Workbench 菜单，秘密不回填；关闭草稿不改变账号。
  await accountRow(second).getByRole('button', { name: '账号操作', exact: true }).click();
  // 原版 MenuItem 在 100ms 后启用 mouseup，避免菜单打开动作误选首项。
  await second.getByRole('menuitem', { name: '更换凭据', exact: true }).click({ delay: 150 });
  const replacement = second.getByRole('dialog').filter({ hasText: '更换凭据' });
  await expect(replacement.getByLabel('应用秘密', { exact: true })).toHaveValue('');
  await replacement.getByRole('button', { name: '取消', exact: true }).click();
  await expect(replacement).toHaveCount(0);
  await selectTheme(second, 'Light Modern', 'vs');
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-light.png'), fullPage: true });
  await second.setViewportSize({ width: 760, height: 920 });
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-narrow-light.png'), fullPage: true });
  await second.setViewportSize({ width: 1500, height: 1050 });
  await panel(second).getByRole('button', { name: '打开会话', exact: false }).click();
  await expect(second.locator(`[data-owner-thread-id="${mainThread.thread_id}"]`)).toBeVisible();

  assert.equal(result.connections.event_stream_starts, 1); assert.equal(result.connections.event_stream_active, 1);
  for (const metric of ['httpMs', 'uiMs']) {
    const sorted = result.samples.map(sample => sample[metric]).sort((a, b) => a - b);
    result[metric] = { p50: sorted[9], p95: sorted[18], max: sorted[19] };
    assert(result[metric].p95 <= 500 && result[metric].max <= 1500, JSON.stringify(result[metric]));
  }
  assert(result.samples.every(sample => sample.bytes <= 512 * 1024));
  assert(result.coldUiMs <= 3000, `冷读 ${result.coldUiMs}ms`);
  assert.deepEqual(result.pageErrors, []);
  result.phase = 'complete';
} catch (error) { failure = error; result.failure = String(error.stack ?? error); }
finally {
  const errors = failure ? [failure] : [];
  if (failure && page && !page.isClosed()) {
    try { await page.screenshot({ path: path.join(input.artifacts, 'failure.png'), fullPage: true }); } catch (error) { errors.push(error); }
  }
  try { await writeFile(path.join(input.artifacts, 'browser-result.json'), JSON.stringify(result, null, 2) + '\n'); } catch (error) { errors.push(error); }
  try { await run.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, '通道 Workbench 闭环失败');
}
