import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { captureRealtimeSocket, observeRealtime } from '../../../support/workbench/realtime.mjs';
import { testControl } from '../../../support/e2e_control/browser_client.mjs';

const input = JSON.parse(process.env.BACKYARD_CHANNEL_BROWSER_INPUT);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_gateway_channels.py');
const result = { phase: 'initialize', pageErrors: [], samples: [], realtime: [], initialization: [], contrast: {} };
const gatewayTarget = { gateway_id: input.gatewayId };
let page, failure;
const credentialsByClient = new WeakMap();
const command = (page, id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
const panel = page => page.locator('.gateway-settings-content .gateway-channels');
const bottom = page => page.getByTestId('backyard.gatewayServices.channels').locator('.gateway-channels');
const channelSubscriptions = observer => [...observer.active.keys()].filter(request => request.path === '/api/gateway/channels/events').length;
async function openBottom(page) {
  await command(page, 'backyard.gateway.channels');
  await expect(bottom(page)).toBeVisible();
  await expect(bottom(page).getByRole('button', { name: '管理通道', exact: true })).toBeVisible();
  await expect(bottom(page).locator('.gateway-channel-provider')).toHaveCount(0);
}
async function openBinding(page, sessionId) {
  await page.locator(`button[data-session-id="${sessionId}"]`).click({ button: 'right' });
  await page.getByRole('menuitem', { name: '绑定外部聊天…', exact: true }).click();
  return page.getByRole('dialog', { name: '将聊天绑定到此会话', exact: true });
}
const providerPanel = (page, id = input.providerId) => panel(page).locator('.gateway-channel-provider').filter({
  has: page.getByRole('heading', { name: id }),
});

async function api(page, route, body, workspace = false, method = body ? 'POST' : 'GET') {
  let credential = credentialsByClient.get(page);
  if (!credential) {
    credential = await page.evaluate(async () => {
      const response = await fetch('/api/gateway/auth/local-credential');
      if (!response.ok) throw new Error(`本机凭据读取失败 HTTP ${response.status}`);
      return (await response.json()).data.token;
    });
    assert(credential);
    credentialsByClient.set(page, credential);
  }
  return page.evaluate(async ({ route, body, workspace, method, input, credential }) => {
    const response = await fetch(route, { method,
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential,
        ...(workspace ? { 'X-Backyard-Target-Gateway-Id': input.gatewayId, 'X-Backyard-Workspace-Id': input.workspaceId } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}) });
    const raw = await response.text(), envelope = JSON.parse(raw);
    if (!response.ok || !envelope.request_id || envelope.request_id !== response.headers.get('X-Request-ID')) {
      throw new Error(`${route}: ${response.status} ${raw}`);
    }
    return { data: envelope.data, requestId: envelope.request_id, bytes: new TextEncoder().encode(raw).byteLength };
  }, { route, body, workspace, method, credential, input: { gatewayId: input.gatewayId, workspaceId: input.workspaceId } });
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
  await command(page, 'backyard.settings.channels');
  await expect(panel(page)).toBeVisible();
  await expect(providerPanel(page).getByRole('button', { name: '已有应用凭据', exact: true })).toBeEnabled();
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
async function checkContrast(page, theme, selector = '.settings-management-body > .backyard-react-surface >> .gateway-channels') {
  const { stdout, stderr } = await promisify(execFile)('bun', [
    'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${input.cdpPort}`,
    '--selector', selector,
  ], { timeout: 25_000 });
  result.contrast[theme] = stdout + stderr;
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
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${input.cdpPort}`] });
  run.addCleanup('Chromium', () => browser.close());
  const browserOptions = { baseURL: input.baseUrl, viewport: { width: 1500, height: 1050 } };
  const contexts = await Promise.all([browser.newContext(browserOptions), browser.newContext(browserOptions)]);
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
  await second.addInitScript(captureRealtimeSocket);
  const secondObserver = observeRealtime(second);
  run.addCleanup('Second realtime observer', () => secondObserver.dispose());
  await initialize(second);
  // 默认主题尚未使用插件素材。面板只观察通道，设置首次打开才需要库存。
  const inventoryCount = () => [...secondObserver.active.keys()].filter(item =>
    item.path === '/api/gateway/service-plugins/inventory/events').length;
  const baseline = inventoryCount();
  assert.equal(baseline, 0);
  await openBottom(second);
  assert.equal(inventoryCount(), baseline);
  assert.equal(channelSubscriptions(secondObserver), 1);
  await openChannels(second);
  await openBottom(page);
  await expect.poll(inventoryCount).toBe(1);
  result.subscriptions = { baseline, combined: inventoryCount(), channels: channelSubscriptions(secondObserver) };
  assert.equal(channelSubscriptions(observer), 1);
  assert.equal(channelSubscriptions(secondObserver), 1);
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
  await providerPanel(page).getByRole('button', { name: '已有应用凭据', exact: true }).click();
  const registration = page.getByRole('dialog').filter({ hasText: '添加账号' });
  await registration.getByLabel('App ID', { exact: true }).fill('workbench-account');
  await registration.getByLabel('App Secret', { exact: true }).fill('fixture-secret');
  const delayed = Promise.withResolvers();
  const accepted = Promise.withResolvers();
  await page.route('**/api/gateway/channels/registration-flows', async route => {
    try {
      const response = await route.fetch({ maxRetries: 0 });
      const { data } = await response.json();
      accepted.resolve(data.flow_id);
      await delayed.promise;
      await route.fulfill({ response });
    } catch (error) { accepted.reject(error); throw error; }
  }, { times: 1 });
  await registration.getByRole('button', { name: '验证凭据', exact: true }).click();
  const firstId = await accepted.promise;
  await providerPanel(second).getByRole('button', { name: '已有应用凭据', exact: true }).click();
  const otherRegistration = second.getByRole('dialog').filter({ hasText: '添加账号' });
  await otherRegistration.getByLabel('App ID', { exact: true }).fill('other-window-account');
  await otherRegistration.getByLabel('App Secret', { exact: true }).fill('fixture-secret');
  const secondAccepted = second.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/channels/registration-flows');
  await otherRegistration.getByRole('button', { name: '验证凭据', exact: true }).click();
  const secondId = (await (await secondAccepted).json()).data.flow_id;
  assert.notEqual(firstId, secondId);
  await expect(otherRegistration).toContainText('other-window-account');
  await otherRegistration.getByRole('button', { name: '取消', exact: true }).click();
  await expect(otherRegistration).toHaveCount(0);
  delayed.resolve();
  await expect(registration).toContainText('workbench-account');
  await expect(registration.getByRole('button', { name: '确认保存', exact: true })).toBeEnabled();
  await expect(registration.getByLabel('App Secret', { exact: true })).toHaveCount(0);
  await registration.getByRole('button', { name: '确认保存', exact: true }).click();
  const accountRow = p => providerPanel(p).locator('.gateway-channel-account');
  await expect(accountRow(page)).toContainText('workbench-account');
  await expect(accountRow(second)).toContainText('workbench-account');
  await expect(bottom(second)).toContainText('workbench-account');
  await bottom(second).getByRole('button', { name: '账号设置' }).click();
  await expect(accountRow(second).locator('.gateway-channel-account-expand')).toBeFocused();
  const afterFirstSave = await control('connections');
  assert.equal(afterFirstSave.instance_id, initialInstanceId, '首次保存账号只能 reconcile，不得重启插件');
  assert.equal(afterFirstSave.starts, 1, '新账号保存后自动连接一次');
  await expect(accountRow(second)).toContainText('已连接');
  const snapshot = (await api(page, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data;
  const [account] = snapshot.accounts;
  assert.equal(snapshot.accounts.length, 1);
  result.accountId = account.account_id;
  const unboundId = randomUUID();
  await inbound(account.account_id, unboundId, '未绑定时只发现');
  await expect(bottom(page)).toContainText('Workbench 测试聊天');
  await expect(bottom(second)).toContainText('Workbench 测试聊天');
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
  const dialog = await openBinding(page, session.session_id);
  await expect(dialog).toContainText('群内符合触发条件');
  await expect(dialog.getByRole('button', { name: '确认绑定', exact: true })).toBeDisabled();
  await dialog.getByRole('radio').check();
  const otherSession = (await api(second, '/api/v1/sessions', { title: '并发改绑目标', agent_id: 'default' }, true)).data;
  const observed = (await api(second, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data;
  await api(second, '/api/gateway/channels/bindings', { target: gatewayTarget, action: 'bind', chat: observed.chats[0].identity,
    binding_target: { gateway_id: input.gatewayId, workspace_id: input.workspaceId, session_id: otherSession.session_id, thread_id: '' },
    expected_revision: 0 });
  const conflicted = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/channels/bindings'
    && response.request().method() === 'POST');
  await dialog.getByRole('button', { name: '确认绑定', exact: true }).click();
  assert.equal((await conflicted).status(), 409, '选择后并发改绑必须冲突');
  const problem = dialog.locator('.panel-feedback-toggle');
  await expect(problem).toBeVisible();
  const confirmBinding = dialog.getByRole('button', { name: '确认绑定', exact: true });
  const position = await confirmBinding.boundingBox();
  await problem.press('Enter');
  await expect(page.locator('.panel-feedback-message')).toBeVisible();
  assert.deepEqual(await confirmBinding.boundingBox(), position);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('radio')).toBeChecked();
  // 再次选择代表用户已看到新目标，才取得新修订；冲突不静默自动重投。
  await dialog.getByText('当前绑定目标', { exact: true }).click();
  await expect(dialog).toContainText(otherSession.session_id);
  await dialog.getByRole('radio').click();
  await dialog.getByRole('button', { name: '确认绑定', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(bottom(page)).toContainText(session.session_id);
  const connections = await control('connections');
  assert.equal(connections.starts, 1); assert.equal(connections.active, 1);
  assert.equal(connections.event_stream_starts, 1); assert.equal(connections.event_stream_active, 1);
  result.phase = 'execute-and-reply';
  await expect(bottom(second)).toContainText(session.session_id);
  const controlPath = `/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${mainThread.thread_id}`;
  const pausedControl = await api(page, controlPath, { action: 'pause', operation_id: randomUUID().replaceAll('-', '') }, true);
  const sourceId = randomUUID();
  await inbound(account.account_id, sourceId, '请回复通道闭环成功');
  const chat = bottom(second).locator('.gateway-channel-chat');
  await chat.locator('.gateway-channel-details > summary').click();
  const incoming = chat.locator('[data-direction=inbound]');
  await expect(incoming).toContainText('已接收');
  await incoming.locator('summary').click();
  const threadReceipt = incoming.locator('[data-receipt-operation]');
  await expect(threadReceipt).toContainText('待开轮');
  await expect(threadReceipt).not.toContainText('Turn');
  result.operationId = await threadReceipt.getAttribute('data-receipt-operation');
  assert(result.operationId);
  await command(second, 'workbench.action.closePanel');
  await expect(bottom(second)).toHaveCount(0);
  assert.equal(channelSubscriptions(secondObserver), 1);
  await api(page, controlPath, { action: 'resume', expected_execution_id: null, expected_pause_id: pausedControl.data.pause_id }, true);
  await expect.poll(async () => (await control('sends')).receipts.filter(item => item.source_message_id === sourceId).map(item => item.text).join(''),
    { timeout: 60_000 }).toContain(input.expectedReply);
  const before = (await control('sends')).receipts;
  await inbound(account.account_id, sourceId, '重复来源不能再次执行');
  await expect(bottom(page)).toContainText('已发送');
  result.sent = before;
  await openBottom(second);
  await chat.locator('.gateway-channel-details > summary').click();
  await incoming.locator('summary').click();
  await expect(threadReceipt).toHaveAttribute('data-receipt-operation', result.operationId);
  await expect(threadReceipt).toContainText('首次封存采用');
  await expect(threadReceipt.locator('dt:has-text("Provider") + dd')).toHaveText('已完成');
  await expect(threadReceipt.locator('dt:has-text("执行结算") + dd')).toHaveText('已完成', { timeout: 60_000 });
  await expect(chat.locator('[data-direction=outbound]')).toHaveCount(1);
  result.receipt = await threadReceipt.innerText();
  await chat.locator('.gateway-channel-details > summary').click();
  const idleRequests = [];
  const observeIdle = request => { if (new URL(request.url()).pathname.startsWith('/api/')) idleRequests.push(request.url()); };
  second.on('request', observeIdle);
  await second.waitForTimeout(1200);
  second.off('request', observeIdle);
  assert.deepEqual(idleRequests, []);
  result.idleRequests = idleRequests;
  // 同一聊天的发现、绑定和投递只有一行；筛选不能制造重复或改变业务状态。
  await expect(bottom(second).locator('.gateway-channel-chat')).toHaveCount(1);
  await bottom(second).getByLabel('筛选聊天', { exact: true }).selectOption('unbound');
  await expect(bottom(second).locator('.gateway-channel-chat')).toHaveCount(0);
  await bottom(second).getByLabel('筛选聊天', { exact: true }).selectOption('bound');
  await expect(bottom(second).locator('.gateway-channel-chat')).toHaveCount(1);
  await bottom(second).getByLabel('搜索聊天名称、标识或消息', { exact: true }).fill('不存在的聊天');
  await expect(bottom(second).locator('.gateway-channel-chat')).toHaveCount(0);
  await bottom(second).getByLabel('搜索聊天名称、标识或消息', { exact: true }).fill('');
  await bottom(second).getByLabel('筛选聊天', { exact: true }).selectOption('all');
  await selectTheme(second, 'Dark Modern', 'vs-dark');
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-dark.png'), fullPage: true });
  await second.setViewportSize({ width: 760, height: 920 });
  for (const content of [panel(second), bottom(second)]) {
    const action = content.getByRole('button', { name: '账号操作', exact: true });
    await action.scrollIntoViewIfNeeded();
    await action.press('Enter');
    await expect(second.getByRole('menuitem', { name: '更换凭据', exact: true })).toBeVisible();
    await second.keyboard.press('Escape');
    await expect(action).toBeFocused();
    await expect.poll(() => content.evaluate(root => root.scrollWidth <= root.clientWidth + 1)).toBe(true);
  }
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-narrow-dark.png'), fullPage: true });
  await second.setViewportSize({ width: 1500, height: 1050 });

  result.phase = 'warm-reads';
  const warmTraffic = [];
  const observeWarmRequests = request => {
    const route = new URL(request.url()).pathname;
    if (route.startsWith('/api/')) warmTraffic.push({ method: request.method(), route });
  };
  await command(page, 'workbench.action.closePanel');
  await expect(bottom(page)).toHaveCount(0);
  page.on('request', observeWarmRequests);
  // 真实离开并重入管理内容：订阅首帧完成后，以可点击控件作为 UI 终点。
  for (let index = 0; index < 20; index++) {
    await page.locator('.settings-toc-container').getByText('插件', { exact: true }).click();
    await expect(panel(page)).toHaveCount(0);
    started = performance.now();
    await page.locator('.settings-toc-container').getByText('通道', { exact: true }).click();
    await expect(providerPanel(page).getByRole('button', { name: '已有应用凭据', exact: true })).toBeEnabled();
    const uiMs = performance.now() - started;
    const beganRead = performance.now();
    const receipt = await api(page, '/api/gateway/channels/snapshot', { target: gatewayTarget });
    result.samples.push({ index, uiMs, httpMs: performance.now() - beganRead, requestId: receipt.requestId, bytes: receipt.bytes });
  }
  page.off('request', observeWarmRequests);
  result.warmTraffic = warmTraffic;
  result.timing = Object.fromEntries(['httpMs', 'uiMs'].map(key => {
    const samples = result.samples.map(sample => sample[key]).sort((a, b) => a - b);
    return [key, { p50: samples[9], p95: samples[18], max: samples.at(-1) }];
  }));
  assert.equal(warmTraffic.filter(request => request.route === '/api/gateway/channels/snapshot').length, 20);
  assert(!warmTraffic.some(request => request.route === '/api/gateway/auth/local-credential'));
  result.phase = 'single-client-close-and-reconnect';
  await contexts[0].close(); page = second;
  assert.equal((await control('connections')).active, 1);
  const [oldSubscription] = [...secondObserver.active.keys()].filter(request => request.path === '/api/gateway/channels/events');
  assert(oldSubscription);
  await second.evaluate(() => window.observedRealtimeSocket.close());
  await expect.poll(() => !secondObserver.active.has(oldSubscription) && channelSubscriptions(secondObserver) === 1
    && inventoryCount() === 1).toBe(true);
  await expect(accountRow(second)).toContainText('已连接');
  await accountRow(second).getByRole('button', { name: '停止', exact: true }).click();
  await expect.poll(async () => (await control('connections')).active).toBe(0);
  await accountRow(second).getByRole('button', { name: '启动', exact: true }).click();
  await expect.poll(async () => (await control('connections')).starts).toBe(2);
  assert.deepEqual((await control('sends')).receipts, before, '关闭/重连/重复事件不能重放回复');
  result.connections = await control('connections');
  await checkContrast(second, 'dark');
  await checkContrast(second, 'panel-dark', '.part.panel .backyard-react-surface >> .gateway-service-view .gateway-channels');
  // 次要账号操作沿原 Workbench 菜单，秘密不回填；关闭草稿不改变账号。
  await accountRow(second).getByRole('button', { name: '账号操作', exact: true }).click();
  // 原版 MenuItem 在 100ms 后启用 mouseup，避免菜单打开动作误选首项。
  await second.getByRole('menuitem', { name: '更换凭据', exact: true }).click({ delay: 150 });
  const replacement = second.getByRole('dialog').filter({ hasText: '更换凭据' });
  await expect(replacement.getByLabel('App Secret', { exact: true })).toHaveValue('');
  await replacement.getByRole('button', { name: '取消', exact: true }).click();
  await expect(replacement).toHaveCount(0);
  await selectTheme(second, 'Light Modern', 'vs');
  await checkContrast(second, 'light');
  await checkContrast(second, 'panel-light', '.part.panel .backyard-react-surface >> .gateway-service-view .gateway-channels');
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-light.png'), fullPage: true });
  await second.setViewportSize({ width: 760, height: 920 });
  await second.screenshot({ path: path.join(input.artifacts, 'channels-redesign-narrow-light.png'), fullPage: true });
  await second.setViewportSize({ width: 1500, height: 1050 });
  await bottom(second).getByRole('button', { name: '打开会话', exact: false }).click();
  await expect(second.locator(`[data-owner-thread-id="${mainThread.thread_id}"]`)).toBeVisible();

  result.phase = 'telegram-token';
  await openChannels(second);
  const telegram = providerPanel(second, 'telegram.mock');
  const beforeTheme = await control('connections');
  const themeSelection = command(second, 'backyard.appearance.selectPluginTheme');
  await second.locator('.quick-input-widget').getByText('通透 · Clear', { exact: true }).click();
  await themeSelection;
  await expect(bottom(second)).toBeVisible();
  assert.deepEqual(await control('connections'), beforeTheme, '换肤不能重启插件连接');
  assert.deepEqual((await control('sends')).receipts, before, '换肤不能重放投递');
  await bottom(second).getByRole('button', { name: '管理通道', exact: true }).click();
  const tokenDialog = second.getByRole('dialog').filter({ hasText: 'telegram.mock' });
  const activate = telegram.getByRole('button', { name: '启用并添加凭据', exact: true });
  await expect(activate).toBeEnabled();
  await activate.click();
  await expect(tokenDialog).toBeVisible({ timeout: 15000 });
  await tokenDialog.getByRole('button', { name: '取消', exact: true }).click();
  await expect(activate).toBeEnabled({ timeout: 15000 });
  assert.equal((await control('connections')).active, 1, '撤回另一插件的首次启用不影响已连接账号');
  await activate.click();
  await expect(tokenDialog).toBeVisible({ timeout: 15000 });
  const telegramProvider = (await api(second, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data.providers
    .find(item => item.identity.provider_id === 'telegram.mock');
  const badToken = '12345:rejected-telegram-token';
  const tokenPayload = { target: gatewayTarget, action: 'begin', provider: telegramProvider.identity,
    registration_method: 'credentials' };
  for (const credentials of [{}, { bot_token: badToken, app_secret: 'extra-fixture-secret' }]) {
    const rejected = await second.evaluate(async ({ payload, credential }) => {
      const response = await fetch('/api/gateway/channels/registration-flows', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential },
        body: JSON.stringify(payload),
      });
      return { status: response.status, text: await response.text() };
    }, { payload: { ...tokenPayload, credentials }, credential: credentialsByClient.get(second) });
    assert.equal(rejected.status, 422);
    assert(!rejected.text.includes(badToken));
  }
  const field = tokenDialog.getByLabel('Bot token', { exact: true });
  await expect(tokenDialog.locator('input')).toHaveCount(1);
  await expect(field).toHaveAttribute('type', 'password');
  await expect(tokenDialog.getByRole('button', { name: '验证凭据', exact: true })).toBeDisabled();
  await field.fill(badToken);
  await tokenDialog.getByRole('button', { name: '验证凭据', exact: true }).click();
  await tokenDialog.locator('.panel-feedback-toggle').click();
  await expect(second.locator('.panel-feedback-message')).toContainText('401');
  await expect(second.locator('.panel-feedback-message')).not.toContainText(badToken);
  await second.keyboard.press('Escape');
  assert(!(await tokenDialog.innerText()).includes(badToken));
  await tokenDialog.getByRole('button', { name: '重新授权', exact: true }).click();
  await field.fill('12345:fixture-telegram-token');
  await tokenDialog.getByRole('button', { name: '验证凭据', exact: true }).click();
  await expect(tokenDialog).toContainText('telegram-fixture-bot');
  const pending = telegram.locator('.gateway-channel-pending');
  await expect(pending).toContainText('继续授权');
  const themeColor = (locator, variable) => locator.evaluate((node, name) => {
    const sample = node.ownerDocument.createElement('span');
    sample.style.color = `var(${name})`;
    node.append(sample);
    const color = getComputedStyle(sample).color;
    sample.remove();
    return color;
  }, variable);
  await expect(pending).toHaveCSS('background-color', await themeColor(pending, '--bkyd-highlight-soft'));
  await tokenDialog.getByText('高级设置', { exact: true }).click();
  const source = tokenDialog.getByRole('button', { name: '配置来源', exact: true });
  await source.click();
  await tokenDialog.getByRole('option', { selected: true }).click();
  await expect(source).toHaveAttribute('aria-expanded', 'false');
  await second.mouse.move(0, 0);
  await expect(source).toHaveCSS('background-color', await themeColor(source, '--bkyd-dropdown-background'));
  await second.screenshot({ path: path.join(input.artifacts, 'channels-registration-clear.png') });
  await checkContrast(second, 'registration-clear', '.settings-management-body > .backyard-react-surface >> .gateway-channel-registration');
  await tokenDialog.getByRole('button', { name: '确认保存', exact: true }).click();
  const telegramAccount = telegram.locator('.gateway-channel-account');
  await expect(telegramAccount).toContainText('已连接');
  assert(!(JSON.stringify((await api(second, '/api/gateway/channels/snapshot', { target: gatewayTarget })).data)
    .includes('12345:fixture-telegram-token')));
  result.telegram = { field: 'bot_token', connected: true, rejectsMissingAndExtra: true };
  result.phase = 'binding-theme';
  const binding = await openBinding(second, session.session_id);
  await expect(binding.getByText('当前绑定目标', { exact: true })).toBeVisible();
  const target = binding.locator('.gateway-channel-bind-target');
  await expect(target).toHaveCSS('background-color', await themeColor(target, '--bkyd-highlight-soft'));
  await expect(target.locator('strong')).toHaveCSS('color', await themeColor(target, '--bkyd-text-primary'));
  await expect(target.locator('small').last()).toHaveCSS('color', await themeColor(target, '--bkyd-text-muted'));
  await second.screenshot({ path: path.join(input.artifacts, 'channels-binding-clear.png') });
  await checkContrast(second, 'binding-clear', '.part.sidebar .backyard-react-surface >> .gateway-channel-bind-target');
  await binding.getByRole('button', { name: '取消', exact: true }).click();
  await expect(binding).toHaveCount(0);
  result.phase = 'legacy-registration-receipt';
  let legacyRequests = 0;
  const registrationRoute = '**/api/gateway/channels/registration-flows';
  await second.route(registrationRoute, async route => {
    legacyRequests += 1;
    // 让原 Gateway 真正受理，再仅在边界上投影旧版回执。
    const response = await route.fetch();
    const current = await response.json();
    await route.fulfill({ response, json: { ...current, data: current.data.snapshot } });
  });
  await providerPanel(second).getByRole('button', { name: '已有应用凭据', exact: true }).click();
  const legacyDialog = second.getByRole('dialog').filter({ hasText: input.providerId });
  await legacyDialog.getByLabel('App ID', { exact: true }).fill('legacy-receipt');
  await legacyDialog.getByLabel('App Secret', { exact: true }).fill('fixture-secret');
  await legacyDialog.getByRole('button', { name: '验证凭据', exact: true }).click();
  await legacyDialog.locator('.panel-feedback-toggle').click();
  await expect(second.locator('.panel-feedback-message')).toContainText('通道注册回执与本次操作或当前协议版本不匹配');
  await second.keyboard.press('Escape');
  await legacyDialog.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(legacyRequests, 1, '旧版回执不得触发原操作自动重发');
  await second.unroute(registrationRoute);
  result.legacyReceipt = { submitted: legacyRequests, incompatible: true };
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
