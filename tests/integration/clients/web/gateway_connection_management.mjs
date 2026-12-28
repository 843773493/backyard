import assert from 'node:assert/strict';
import { verifyConnectionThemes } from '../../../support/workbench/scenarios/gateway_connections.mjs';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BACKYARD_CONNECTION_MANAGEMENT_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, '必须设置正式测试产物目录');
const result = { phase: 'initialization', pageErrors: [], unexpectedCalls: [], requests: [], route_stubs: [], settingsSessionReads: [] };
let browser, context, page;
const pending = new Set(), cleanupErrors = [];
let failure;

try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    args: [`--remote-debugging-port=${fixture.cdpPort}`] });
  context = await browser.newContext({ viewport: { width: 1450, height: 1000 } });
  page = await context.newPage();
  page.setDefaultTimeout(15000);
  let measureSettings = false;
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    if (measureSettings && new URL(request.url()).pathname === '/api/v1/sessions') result.settingsSessionReads.push(request.url());
    if (/tool-approvals|\/messages(?:$|\?)|\/chat\/completions|\/responses(?:$|\?)/.test(new URL(request.url()).pathname)) {
      result.unexpectedCalls.push(request.url());
    }
  });
  page.on('response', response => {
    const pathname = new URL(response.url()).pathname;
    if (pathname !== '/api/gateway/management/gateways' && !pathname.startsWith('/api/gateway/remote-gateways')) return;
    const operation = (async () => {
      const envelope = await response.json(), requestId = response.headers()['x-request-id'];
      assert(requestId);
      if (envelope.request_id) assert.equal(envelope.request_id, requestId);
      result.requests.push({ path: pathname, method: response.request().method(), status: response.status(), requestId });
    })();
    pending.add(operation);
    void operation.finally(() => pending.delete(operation)).catch(error => cleanupErrors.push(error.stack));
  });
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (url, method = 'GET', expectedStatus = 200) => page.evaluate(async ({ url, method, expectedStatus }) => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(url, { method, headers: { 'X-Local-Token': credential.token } });
    const envelope = await response.json(), requestId = response.headers.get('X-Request-ID');
    if (response.status !== expectedStatus || !requestId || (envelope.request_id && envelope.request_id !== requestId)) {
      throw new Error(`${url}: ${response.status} ${JSON.stringify(envelope)}`);
    }
    return { status: response.status, requestId, data: envelope.data };
  }, { url, method, expectedStatus });
  const control = page.locator('.settings-editor:visible');
  const close = async () => {
    await command('workbench.action.closeActiveEditor');
    await expect(page.locator('.settings-management-view:visible')).toHaveCount(0);
  };
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const localWorkspace = page.getByTestId('workspace-node-' + JSON.stringify([fixture.gatewayA, fixture.workspaceId]));
  await expect(localWorkspace).toBeVisible({ timeout: 30000 });
  result.initialization = [];
  for (const url of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) result.initialization.push(await api(url));
  assert.equal(result.initialization[0].data.gateway_id, fixture.gatewayA);
  assert.deepEqual(result.initialization[1].data.active_workspace, { gateway_id: fixture.gatewayA, workspace_id: fixture.workspaceId });
  assert.equal(result.initialization[2].data.workspace_id, fixture.workspaceId);

  result.phase = 'config-owner-and-first-open';
  const sidebar = page.locator('.part.sidebar');
  if (await sidebar.isVisible()) await command('workbench.action.toggleSidebarVisibility');
  await expect(sidebar).toBeHidden();
  // 记录短暂展开也算失败，不只比较动作结束时的最终布局。
  await page.evaluate(() => {
    const workbench = document.querySelector('.monaco-workbench');
    const state = window.__connectionSettingsLayout = { exposed: false };
    const observer = new MutationObserver(() => {
      if (!workbench.classList.contains('nosidebar')) state.exposed = true;
    });
    observer.observe(workbench, { attributes: true, attributeFilter: ['class'] });
    state.dispose = () => observer.disconnect();
  });
  measureSettings = true;
  const firstStarted = performance.now();
  await command('backyard.gateway.connections');
  const settings = control.locator('[data-management-page="connections"]');
  const connections = settings.locator('.gateway-connections-list');
  const detail = settings.locator('.gateway-connection-detail');
  const form = detail.locator('.gateway-connection-editor');
  const row = (name) => connections.getByRole('button').filter({ has: page.getByText(name, { exact: true }) });
  const configRow = row('配置连接 B');
  await expect(configRow).toBeVisible();
  await configRow.click();
  result.firstAvailableMs = performance.now() - firstStarted;
  assert(result.firstAvailableMs <= 3000, `连接目录首开 ${result.firstAvailableMs}ms`);
  result.phase = 're-pair';
  const pair = detail.getByRole('button', { name: '重新配对', exact: true });
  await expect(pair).toBeEnabled();
  await verifyConnectionThemes(page, artifacts, fixture.cdpPort);
  await configRow.click();
  const dialog = page.getByRole('dialog', { name: '重新配对', exact: true });
  await pair.click();
  await expect(dialog).toContainText(fixture.gatewayB);
  await dialog.getByRole('button', { name: '取消', exact: true }).click();
  await expect(dialog).toBeHidden();
  const repairPath = '/api/gateway/remote-gateways/' + fixture.configConnectionId + '/reconnect';
  assert(!result.requests.some(item => item.path === repairPath));
  await pair.click();
  const verified = page.waitForResponse(response => new URL(response.url()).pathname === repairPath);
  await dialog.getByRole('button', { name: '重新配对', exact: true }).click();
  const repaired = await verified;
  assert.equal(repaired.status(), 200, await repaired.text());
  assert.match(new URL(repaired.url()).searchParams.get('re_pair_revision'), /^[0-9a-f]{64}$/);
  await expect(detail.getByRole('button', { name: '重新连接', exact: true })).toBeEnabled();
  await detail.getByText('连接详情', { exact: true }).click();
  await expect(detail).toContainText(fixture.configConnectionId);
  await expect(detail).toContainText(fixture.gatewayB);
  await expect(detail).toContainText('来源：Gateway 配置');
  await expect(detail.getByRole('button', { name: '编辑连接', exact: true })).toHaveCount(0);
  result.configManualDelete = await api('/api/gateway/remote-gateways/' + fixture.configConnectionId, 'DELETE', 403);
  await detail.getByRole('button', { name: '打开 Gateway 来源设置', exact: true }).click();
  await expect(settings).toBeHidden();
  const settingsHeader = page.locator('.settings-context-label:visible');
  await expect(settingsHeader).toContainText(fixture.gatewayA);
  await expect(page.locator('.settings-category-context:visible .settings-scope-button')).toHaveText('Gateway 设置');
  await settingsHeader.getByLabel('来源、保存与生效状态', { exact: true }).click();
  await expect(settingsHeader).toContainText('来源 gateway_local_mutable_override');
  result.configSettingsOwner = fixture.gatewayA;

  const refresh = async () => {
    await control.locator('.settings-management-actions').getByRole('button', { name: '更多操作...', exact: true }).click();
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/gateway/workspaces'),
      page.locator('.monaco-menu-container:visible').getByText('刷新', { exact: true }).click({ delay: 150 }),
    ]);
    assert.equal(response.status(), 200, await response.text());
    await expect(sidebar).toBeHidden();
  };
  result.phase = 'manual-create-cancel';
  await command('backyard.gateway.connections');
  await refresh();
  const directoryCount = () => result.requests.filter(item => item.method === 'POST' && item.path === '/api/gateway/remote-gateways').length;
  const add = () => control.getByRole('button', { name: '添加 SSH 连接', exact: true }).click();
  await add();
  await form.getByLabel('连接名称', { exact: true }).fill('取消连接');
  await form.getByRole('button', { name: '取消', exact: true }).click();
  await expect(form).toBeHidden();
  assert.equal(directoryCount(), 0);

  const create = async () => {
    await add();
    for (const [label, value] of [['连接名称', '手动连接 B'], ['SSH 主机', '127.0.0.1'],
      ['用户名', 'connection-manual'], ['SSH 私钥路径（Gateway 主机）', fixture.privateKeyPath], ['远程 Gateway 端口', String(fixture.remoteGatewayPort)]]) {
      await form.getByLabel(label, { exact: true }).fill(value);
    }
    const receipt = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/gateway/remote-gateways');
    await form.getByRole('button', { name: '添加并连接', exact: true }).click();
    const response = await receipt;
    assert.equal(response.status(), 200, await response.text());
    const workspaces = (await response.json()).data;
    await expect(form).toBeHidden();
    const manualRow = row('手动连接 B');
    await expect(manualRow).toBeVisible();
    await manualRow.click();
    const directory = (await api('/api/gateway/management/gateways')).data;
    const target = directory.items.find(item => item.source_owner === 'manual');
    assert(target && target.gateway_id === fixture.gatewayB && target.remote_gateway_port === fixture.remoteGatewayPort);
    const member = workspaces.items.find(item => item.gateway_id === fixture.gatewayB && item.workspace_id === fixture.workspaceId);
    assert(member, '完整操作回执必须包含远程登记');
    await expect(detail.getByRole('listitem')).toContainText(member.name);
    await expect(sidebar).toBeHidden();
    return target;
  };
  result.phase = 'manual-create-and-edit';
  const target = await create();
  const connectionId = target.gateway_connection_id;
  result.connectionId = connectionId;
  await detail.getByText('连接详情', { exact: true }).click();
  await expect(detail).toContainText('来源：手动登记');
  const edit = () => detail.getByRole('button', { name: '编辑连接', exact: true }).click();
  await edit();
  await form.getByLabel('连接名称', { exact: true }).fill('不会保存的名称');
  await form.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(directoryCount(), 1);
  await edit();
  await form.getByLabel('连接名称', { exact: true }).fill('改名连接 B');
  const renamed = page.waitForResponse(response => response.request().method() === 'PATCH'
    && new URL(response.url()).pathname === '/api/gateway/remote-gateways/' + connectionId);
  await form.getByRole('button', { name: '保存', exact: true }).click();
  const renameResponse = await renamed;
  assert.equal(renameResponse.status(), 200, await renameResponse.text());
  assert.deepEqual(renameResponse.request().postDataJSON(), { name: '改名连接 B', expected_revision: target.configuration_revision });
  await expect(row('改名连接 B')).toBeVisible();
  const renamedTarget = (await api('/api/gateway/management/gateways')).data.items.find(item => item.gateway_connection_id === connectionId);
  assert.equal(renamedTarget.name, '改名连接 B');
  assert.equal(renamedTarget.source_owner, 'manual');

  result.phase = 'reconnect';
  const reconnect = detail.getByRole('button', { name: '重新连接', exact: true });
  const reconnected = page.waitForResponse(response => new URL(response.url()).pathname.endsWith(`/${connectionId}/reconnect`));
  await reconnect.click();
  assert.equal((await reconnected).status(), 200);
  await expect(reconnect).toBeEnabled();
  await expect(sidebar).toBeHidden();

  const confirm = page.getByRole('dialog', { name: '移除远端连接', exact: true });
  const remove = async () => {
    await detail.getByRole('button', { name: '更多连接操作', exact: true }).click();
    await page.getByRole('menuitem', { name: '移除连接', exact: true }).click({ delay: 150 });
  };
  result.phase = 'remove-cancel-and-real-conflict';
  await remove();
  await expect(confirm).toContainText('不会停止远端机器、删除远端工作区、会话或磁盘数据');
  await confirm.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(result.requests.filter(item => item.method === 'DELETE' && item.path.endsWith(connectionId)).length, 0);
  await remove();
  await expect(confirm).toBeVisible();
  await api('/api/gateway/remote-gateways/' + connectionId, 'DELETE');
  const rejected = page.waitForResponse(response => response.request().method() === 'DELETE' && new URL(response.url()).pathname.endsWith(connectionId) && response.status() === 404);
  await confirm.getByRole('button', { name: '移除连接', exact: true }).click();
  const conflict = await rejected;
  const conflictBody = await conflict.json();
  assert.equal(conflictBody.request_id, conflict.headers()['x-request-id']);
  const removalError = settings.getByRole('alert').filter({ hasText: '未知远程 Gateway 连接' });
  await expect(removalError).toBeVisible();
  await expect(row('改名连接 B')).toHaveCount(0);
  result.conflict = { requestId: conflictBody.request_id, status: conflict.status(), reason: await removalError.textContent() };
  await refresh();
  await expect(removalError).toHaveCount(0);

  result.phase = 'manual-remove';
  assert.equal((await create()).gateway_connection_id, connectionId, '同一 SSH 入口应沿原稳定连接身份重新登记');
  await remove();
  const removed = page.waitForResponse(response => response.request().method() === 'DELETE' && new URL(response.url()).pathname.endsWith(connectionId));
  await confirm.getByRole('button', { name: '移除连接', exact: true }).click();
  assert.equal((await removed).status(), 200);
  await expect(row('手动连接 B')).toHaveCount(0);
  await expect(configRow).toBeVisible();
  assert.deepEqual((await api('/api/gateway/workspaces')).data.active_workspace, { gateway_id: fixture.gatewayA, workspace_id: fixture.workspaceId });
  result.sidebarOpened = await page.evaluate(() => {
    const state = window.__connectionSettingsLayout;
    state.dispose();
    return state.exposed;
  });
  assert.equal(result.sidebarOpened, false);
  assert.deepEqual(result.settingsSessionReads, []);
  measureSettings = false;

  result.phase = 'representative-warm-directory';
  // 本次改变连接目录投影，唯一代表列表使用真实目录；没有新增详情API。
  result.apiSamples = await page.evaluate(async () => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token, samples = [];
    for (let index = 0; index < 21; index++) {
      const started = performance.now();
      const response = await fetch('/api/gateway/management/gateways', { headers: { 'X-Local-Token': token } });
      const text = await response.text(), elapsedMs = performance.now() - started, body = JSON.parse(text);
      if (!response.ok || response.headers.get('X-Request-ID') !== body.request_id) throw new Error(text);
      samples.push({ elapsedMs, requestId: body.request_id, bytes: new TextEncoder().encode(text).length, count: body.data.items.length });
    }
    return samples;
  });
  const warm = result.apiSamples.slice(1).map(sample => sample.elapsedMs).sort((a, b) => a - b);
  result.apiBudget = { p50: warm[Math.ceil(warm.length * .5) - 1], p95: warm[Math.ceil(warm.length * .95) - 1], max: warm.at(-1) };
  assert(result.apiBudget.p95 <= 500 && result.apiBudget.max <= 1500, JSON.stringify(result.apiBudget));
  await page.screenshot({ path: path.join(artifacts, 'gateway-connections.png') });
  await close();
  await Promise.all([...pending]);
  const reads = result.requests.length;
  await page.waitForTimeout(600);
  assert.equal(result.requests.length, reads, '关闭连接页后不能继续轮询目录');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible();
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command('backyard.gateway.connections');
  await expect(configRow).toBeVisible();
  await expect(row('手动连接 B')).toHaveCount(0);
  assert.deepEqual(result.pageErrors, []);
  assert.deepEqual(result.unexpectedCalls, []);
  assert.equal(result.requests.filter(item => item.path === repairPath).length, 1);
  result.phase = 'completed';
} catch (error) {
  failure = error;
  result.error = error.stack ?? String(error);
} finally {
  await Promise.allSettled([...pending]);
  if (page && failure) {
    try { await page.screenshot({ path: path.join(artifacts, 'failure.png') }); }
    catch (error) { cleanupErrors.push(error.stack ?? String(error)); }
  }
  try { await context?.close(); } catch (error) { cleanupErrors.push(error.stack ?? String(error)); }
  try { await browser?.close(); } catch (error) { cleanupErrors.push(error.stack ?? String(error)); }
  if (cleanupErrors.length) result.cleanupErrors = cleanupErrors;
  await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2) + '\n');
  if (failure || cleanupErrors.length) throw new AggregateError([...(failure ? [failure] : []), ...cleanupErrors], 'Gateway连接管理验收失败');
}
