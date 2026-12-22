import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const fixture = JSON.parse(process.env.BACKYARD_PORT_MANAGEMENT_FIXTURE);
const artifacts = process.env.BACKYARD_PORT_MANAGEMENT_ARTIFACTS;
assert(artifacts, '必须显式指定 Ports 验收产物目录');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_gateway_connection_management.py');
const result = { phase: 'initialization', pageErrors: [], receipts: [] };
const failures = [];
let page;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Ports Chromium', () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1600, height: 900 } });
  run.addCleanup('Ports BrowserContext', () => context.close());
  page = await context.newPage(); page.setDefaultTimeout(15_000);
  page.on('pageerror', cause => result.pageErrors.push(String(cause)));
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const api = path => page.evaluate(async path => {
    const auth = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(path, { headers: { 'X-Local-Token': auth.token } });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify({ path, status: response.status, body }));
    return body.data;
  }, path);
  const owner = (await api('/api/gateway/health')).gateway_id;
  await api('/api/gateway/workspaces?check_health=false');
  // 从实际工作台菜单进入，不先激活远端工作区或会话。
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.ports.focus'));
  const panel = page.locator('.host-ports-view');
  await expect(panel).toBeVisible();
  await expect(page.getByRole('button', { name: /^选择面板目标/ })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^选择面板工作区/ })).toHaveCount(0);
  const endpoint = '/api/gateway/port-forwards';
  const hosts = await api(endpoint + '/hosts'); result.hosts = hosts;
  assert(hosts.items.some(host => host.host_id === 'rgw_c3_b'), '装具的 SSH Host 必须由真实目录公布');
  const receipt = async (method, suffix, trigger) => {
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === method && new URL(response.url()).pathname === endpoint + suffix), trigger(),
    ]);
    const body = await response.json();
    assert.equal(response.status(), 200); assert.equal(body.request_id, response.headers()['x-request-id']);
    assert(!('x-backyard-workspace-id' in response.request().headers()));
    result.receipts.push({ method, path: endpoint + suffix, requestId: body.request_id, data: body.data });
    return body.data;
  };
  const cell = (id, field) => panel.locator(`.port-grid-cell[data-port-id="${id}"][data-field="${field}"]`);
  const valuePart = (id, side, field) => cell(id, 'route').locator(`.port-route-${side} .port-route-${field}`);
  const rowMenu = id => cell(id, 'actions').getByRole('button', { name: '更多操作', exact: true }).click();
  const invokeMenuItem = async item => {
    await item.hover();
    await page.keyboard.press('Enter');
  };
  const panelPart = page.locator('.part.panel');
  const refreshButton = page.getByRole('button', { name: '刷新端口转发', exact: true });
  const refresh = () => refreshButton.click();
  const row = id => cell(id, 'label').locator('xpath=ancestor::div[contains(concat(" ", normalize-space(@class), " "), " monaco-list-row ")]');
  const editor = page.locator('dialog.port-editor');
  const field = name => ['入口主机', '目标主机'].includes(name)
    ? editor.getByRole('button', { name, exact: true }) : editor.getByLabel(name, { exact: true });
  const remoteHost = hosts.items.find(host => host.host_id === 'rgw_c3_b');
  const add = () => page.getByRole('button', { name: '添加端口转发', exact: true }).first().click();
  const save = () => editor.getByRole('button', { name: '保存更改', exact: true }).click();
  const start = () => editor.getByRole('button', { name: '保存并启动', exact: true }).click();
  const editByKeyboard = async id => { await row(id).click(); await page.keyboard.press('F2'); };
  const editListenerPort = async (id, port) => {
    await editByKeyboard(id);
    await field('入口端口').fill(String(port));
    await save();
  };
  const mutations = [];
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET' && (path === endpoint || path.startsWith(endpoint + '/'))) {
      mutations.push({ method: request.method(), path, data: request.postDataJSON() });
    }
  });
  result.phase = 'create';
  await add();
  await expect(editor.getByRole('group', { name: '入口 · 从哪里访问' })).toBeVisible();
  await expect(editor.getByRole('group', { name: '目标 · 服务在哪里' })).toBeVisible();
  await expect(field('入口主机')).toBeFocused();
  await page.keyboard.press('Enter');
  const initialHostMenu = editor.locator('.backyard-search-dropdown');
  await expect(hosts.items.length > 8 ? initialHostMenu.getByRole('combobox')
    : initialHostMenu.getByRole('listbox', { name: '入口主机' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(editor).toBeVisible();
  await expect(field('入口主机')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(field('入口地址')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(field('入口端口')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(field('目标主机')).toBeFocused();
  await field('入口端口').fill('1234');
  await page.keyboard.press('Escape');
  await expect(editor).toBeHidden();
  assert.equal(mutations.length, 0, '取消不生成规则');
  await add();
  await expect(field('入口端口')).toHaveValue('');
  await expect(field('入口地址')).toHaveValue('127.0.0.1');
  await expect(field('目标地址')).toHaveValue('127.0.0.1');
  await field('入口端口').fill('1e3');
  await field('目标端口').fill(String(fixture.remotePort));
  await field('目标主机').click();
  const remoteChoice = editor.locator('.backyard-search-dropdown').getByRole('option')
    .filter({ has: page.getByText(remoteHost.label, { exact: true }) });
  await expect(remoteChoice).toContainText(remoteHost.description);
  await remoteChoice.click();
  await field('规则名称（可选）').fill('Host 间 SSH 转发');
  await start();
  await expect(editor.getByRole('alert')).toContainText('入口端口');
  assert.equal(mutations.length, 0, '无效端口不写入');
  await field('入口端口').fill(String(fixture.localPort));
  await expect(editor.getByRole('alert')).toHaveCount(0);
  await editor.screenshot({ path: artifacts + '/ports-editor-wide.png' });
  const createPath = url => url.pathname === endpoint;
  const failCreate = route => route.request().method() === 'POST' ? route.abort('connectionfailed') : route.continue();
  await page.route(createPath, failCreate);
  try {
    await start();
    await expect(editor.getByRole('alert')).toBeVisible();
    await expect(field('入口端口')).toHaveValue(String(fixture.localPort));
    await expect(field('目标主机')).toHaveText(remoteHost.label);
    assert.equal((await api(endpoint)).items.length, 0, '失败不生成假规则');
  } finally { await page.unroute(createPath, failCreate); }
  const countBeforeCreate = mutations.length;
  const created = await receipt('POST', '', start);
  await expect(editor).toBeHidden();
  assert.equal(mutations.length, countBeforeCreate + 1);
  assert.deepEqual(mutations.at(-1).data, {
    label: 'Host 间 SSH 转发', protocol: 'tcp', enabled: true,
    listener: { host_id: 'local', address: '127.0.0.1', port: fixture.localPort },
    destination: { host_id: 'rgw_c3_b', address: '127.0.0.1', port: fixture.remotePort },
  });
  const forward = created.items.find(item => item.listener.port === fixture.localPort);
  assert(forward); assert.equal(forward.status, 'active'); assert.equal(forward.gateway_id, owner);
  assert.equal(forward.destination.host_id, 'rgw_c3_b'); assert.equal(forward.destination.port, fixture.remotePort); assert(!('workspace_id' in forward));
  result.forward = forward;
  const runningIcon = cell(forward.forward_id, 'state').locator('.codicon-circle-filled');
  const runningColor = async () => {
    await expect(runningIcon).toBeVisible();
    const color = await runningIcon.evaluate(icon => getComputedStyle(icon, '::before').color);
    const [red, green, blue] = color.match(/\d+/g).map(Number);
    assert(green > Math.max(red, blue), `运行状态应显示绿色，实际为 ${color}`);
    return color;
  };
  result.runningIconColors = { light: await runningColor() };
  result.editorsAfterSave = await panel.locator('input,select').evaluateAll(nodes => nodes.map(node => ({ tag: node.tagName, value: node.value, parent: node.parentElement?.outerHTML })));
  await expect(panel.locator('input,select')).toHaveCount(0);
  result.phase = 'endpoint-guidance';
  await panel.locator('.monaco-table-th').filter({ hasText: /^转发路径$/ }).hover();
  const hover = text => page.locator('.monaco-hover:visible').filter({ hasText: text });
  await expect(hover('从入口访问，由转发连接目标')).toBeVisible();
  await panel.locator('.monaco-table-th').first().hover();
  result.phase = 'transmission';
  const forwarded = `http://127.0.0.1:${fixture.localPort}`;
  assert((await (await page.request.get(forwarded)).text()).includes(fixture.marker));
  result.openedThroughSsh = true;
  await page.evaluate(owner => globalThis.workbench.commands.executeCommand('backyard.workspace.activate', owner),
    { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId });
  await expect(cell(forward.forward_id, 'label')).toContainText('Host 间 SSH 转发');
  await page.screenshot({ path: artifacts + '/ports-normal.png' });
  result.phase = 'refresh-layout';
  const layout = () => panel.locator('.monaco-table').evaluate(node => {
    const box = node.getBoundingClientRect();
    return { top: box.top, left: box.left, width: box.width, height: box.height };
  });
  const stableLayout = await layout();
  const listRoute = url => url.pathname === endpoint;
  let releaseRead;
  const readGate = new Promise(resolve => { releaseRead = resolve; });
  const delayedRead = async route => {
    if (route.request().method() === 'GET') await readGate;
    await route.continue();
  };
  await page.route(listRoute, delayedRead);
  try {
    await Promise.all([
      page.waitForRequest(request => request.method() === 'GET' && listRoute(new URL(request.url()))),
      refresh(),
    ]);
    await expect(refreshButton).toBeDisabled();
    assert.deepEqual(await layout(), stableLayout);
    await expect(cell(forward.forward_id, 'label')).toContainText('Host 间 SSH 转发');
    await page.screenshot({ path: artifacts + '/ports-refresh-pending.png' });
    await editByKeyboard(forward.forward_id);
    const draftName = field('规则名称（可选）');
    await draftName.fill('刷新期间的转发草稿');
    const beforeRefresh = mutations.length;
    await receipt('GET', '', () => releaseRead());
    await expect(draftName).toHaveValue('刷新期间的转发草稿');
    await expect(field('入口端口')).toHaveValue(String(fixture.localPort));
    assert.equal(mutations.length, beforeRefresh, '刷新不能提交草稿');
    await page.keyboard.press('Escape');
    await expect(editor).toBeHidden();
    result.draftPreservedAfterOwnerRefresh = true;
  } finally { releaseRead(); await page.unroute(listRoute, delayedRead); }
  const failedRead = route => route.request().method() === 'GET' ? route.abort('connectionfailed') : route.continue();
  await page.route(listRoute, failedRead);
  try {
    await refresh();
    await expect(panel.locator('.host-ports-status')).toBeVisible();
    assert.deepEqual(await layout(), stableLayout);
    await expect(cell(forward.forward_id, 'label')).toContainText('Host 间 SSH 转发');
    await page.screenshot({ path: artifacts + '/ports-refresh-failed.png' });
  } finally { await page.unroute(listRoute, failedRead); }
  await receipt('GET', '', refresh);
  await expect(panel.locator('.host-ports-status')).toBeHidden();
  assert.deepEqual(await layout(), stableLayout);
  result.refreshLayoutStable = true;
  result.phase = 'stop-restart';
  const stopped = await receipt('POST', `/${forward.forward_id}/stop`, () => cell(forward.forward_id, 'state').getByRole('button', { name: '停止转发', exact: true }).click());
  assert.equal(stopped.items.length, 1); assert.equal(stopped.items[0].status, 'stopped');
  const unavailable = await page.request.get(forwarded, { timeout: 2000, maxRetries: 0 }).then(() => false, () => true);
  assert(unavailable, '停止后监听端口应关闭');
  const restarted = await receipt('POST', `/${forward.forward_id}/start`, () => cell(forward.forward_id, 'state').getByRole('button', { name: '启动转发', exact: true }).click());
  assert.equal(restarted.items[0].forward_id, forward.forward_id);
  assert((await (await page.request.get(forwarded)).text()).includes(fixture.marker));
  result.stoppedForwardOnly = true;
  result.phase = 'edit';
  await cell(forward.forward_id, 'label').dblclick();
  const name = field('规则名称（可选）');
  await name.fill('SSH 开发服务');
  await editor.getByRole('combobox', { name: /^协议标记/ }).selectOption('http');
  const updated = await receipt('PUT', `/${forward.forward_id}`, () => name.press('Enter'));
  await expect(editor).toBeHidden();
  assert.equal(updated.items[0].forward_id, forward.forward_id);
  assert.equal(updated.items[0].status, 'active');
  assert.equal(updated.items[0].protocol, 'http');
  await expect(cell(forward.forward_id, 'label')).toContainText('SSH 开发服务');
  result.phase = 'failure-recovery';
  // 与服务端相同入口形成必然冲突；错误状态可见，不增高行。
  await receipt('PUT', `/${forward.forward_id}`, () => editListenerPort(forward.forward_id, fixture.remotePort));
  await expect(cell(forward.forward_id, 'label').locator('.port-rule-status')).toHaveText('正在重连');
  const height = await row(forward.forward_id).evaluate(node => node.getBoundingClientRect().height);
  assert.equal(height, 26);
  await expect(cell(forward.forward_id, 'label')).toContainText('SSH 开发服务');
  await page.screenshot({ path: artifacts + '/ports-error.png' });
  const stoppedRetry = await receipt('POST', `/${forward.forward_id}/stop`, () =>
    cell(forward.forward_id, 'state').getByRole('button', { name: '停止转发', exact: true }).click());
  assert.equal(stoppedRetry.items[0].status, 'stopped');
  assert.equal(stoppedRetry.items[0].enabled, false);
  assert.equal(stoppedRetry.items[0].retrying, false);
  const repaired = await receipt('PUT', `/${forward.forward_id}`, () => editListenerPort(forward.forward_id, fixture.localPort));
  assert.equal(repaired.items[0].status, 'stopped');
  const restartedAfterRepair = await receipt('POST', `/${forward.forward_id}/start`, () =>
    cell(forward.forward_id, 'state').getByRole('button', { name: '启动转发', exact: true }).click());
  assert.equal(restartedAfterRepair.items[0].status, 'active');
  await expect(cell(forward.forward_id, 'state').getByRole('button', { name: '停止转发', exact: true })).toBeEnabled();
  result.phase = 'responsive-layout';
  const id = forward.forward_id;
  const checkVisibleBounds = async () => {
    const bounds = await panel.evaluate(node => ({ clientWidth: node.clientWidth, scrollWidth: node.scrollWidth }));
    assert.equal(bounds.scrollWidth, bounds.clientWidth, '端口面板不应出现横向滚动');
    await expect(cell(id, 'actions')).toBeInViewport();
    await expect(valuePart(id, 'listener', 'port')).toBeInViewport();
    return bounds;
  };
  result.wideLayout = await checkVisibleBounds();
  await expect(valuePart(id, 'listener', 'address')).toBeVisible();
  await expect(valuePart(id, 'destination', 'port')).toBeVisible();
  await expect(panel.locator('.monaco-table-th')).toHaveText(['', '规则名称', '转发路径', '']);
  await panelPart.click({ position: { x: 20, y: 150 } });
  await page.mouse.move(12, 80);
  await expect(page.locator('.monaco-hover:visible')).toHaveCount(0);
  await panelPart.screenshot({ path: artifacts + '/ports-wide.png' });
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeSidebar'));
  await page.setViewportSize({ width: 660, height: 560 });
  result.mediumLayout = await checkVisibleBounds();
  await expect(valuePart(id, 'listener', 'address')).toBeHidden();
  await expect(valuePart(id, 'destination', 'port')).toBeVisible();
  await page.setViewportSize({ width: 455, height: 560 });
  result.narrowLayout = await checkVisibleBounds();
  await expect(valuePart(id, 'destination', 'port')).toBeHidden();
  await expect(cell(id, 'route').locator('.port-route-arrow')).toBeHidden();
  await panelPart.screenshot({ path: artifacts + '/ports-narrow.png' });
  await cell(id, 'route').locator('.port-grid-label').hover();
  await expect(hover(`127.0.0.1:${fixture.remotePort}`)).toBeVisible();
  await panel.locator('.monaco-table-th').first().hover();
  await rowMenu(id);
  // 原生菜单会短暂忽略鼠标释放，以防打开菜单的同一次点击误触其首项。
  await invokeMenuItem(page.getByRole('menuitem', { name: '查看转发详情', exact: true }));
  await expect(page.getByRole('dialog')).toContainText(`127.0.0.1:${fixture.remotePort}`);
  await page.keyboard.press('Escape');
  await rowMenu(id);
  await invokeMenuItem(page.getByRole('menuitem', { name: '编辑转发', exact: true }));
  await expect(field('入口主机')).toBeFocused();
  await expect(field('目标端口')).toHaveValue(String(fixture.remotePort));
  await expect(editor.getByRole('group', { name: '入口 · 从哪里访问' })).toBeVisible();
  await expect(editor.getByRole('group', { name: '目标 · 服务在哪里' })).toBeVisible();
  await field('入口地址').fill('127.0.0.2');
  await field('目标地址').fill('localhost');
  const saveButton = editor.getByRole('button', { name: '保存更改', exact: true });
  await expect(saveButton).toBeInViewport({ ratio: 1 });
  await page.screenshot({ path: artifacts + '/ports-editor-narrow.png' });
  const countBeforeEdit = mutations.length;
  const narrowEdit = await receipt('PUT', `/${id}`, save);
  await expect(editor).toBeHidden();
  assert.equal(mutations.length, countBeforeEdit + 1);
  assert.equal(narrowEdit.items[0].listener.address, '127.0.0.2');
  assert.equal(narrowEdit.items[0].destination.address, 'localhost');
  assert.equal(narrowEdit.items[0].enabled, true);
  await page.setViewportSize({ width: 455, height: 360 });
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.toggleLightDarkThemes'));
  await expect(page.locator('.monaco-workbench.vs-dark')).toBeVisible();
  await rowMenu(id);
  await invokeMenuItem(page.getByRole('menuitem', { name: '编辑转发', exact: true }));
  await field('目标端口').focus();
  await expect(field('目标端口')).toBeInViewport();
  await expect(saveButton).toBeInViewport({ ratio: 1 });
  await page.screenshot({ path: artifacts + '/ports-editor-low-dark.png' });
  await page.keyboard.press('Escape');
  await expect(editor).toBeHidden();
  result.runningIconColors.dark = await runningColor();
  await page.screenshot({ path: artifacts + '/ports-low-dark.png' });
  result.phase = 'delete';
  await rowMenu(id);
  const remove = page.getByRole('menuitem', { name: '删除转发规则', exact: true });
  result.deleteMenuDisabled = await remove.getAttribute('aria-disabled');
  await expect(remove).toBeEnabled();
  const deleted = await receipt('DELETE', `/${forward.forward_id}`, () => invokeMenuItem(remove));
  assert.equal(deleted.items.length, 0);
  assert.equal((await api(endpoint)).items.length, 0);
  result.phase = 'completed';
} catch (cause) {
  failures.push(cause); result.failure = String(cause?.stack ?? cause);
  if (page) {
    try { await page.screenshot({ path: artifacts + '/failure.png', fullPage: true }); }
    catch (diagnosticError) { failures.push(diagnosticError); }
  }
} finally {
  try { await writeFile(artifacts + '/result.json', JSON.stringify(result, null, 2) + '\n'); }
  catch (diagnosticError) { failures.push(diagnosticError); }
  try { await run.close(); }
  catch (cleanupError) { failures.push(cleanupError); }
}
if (failures.length) throw new AggregateError(failures, 'Ports 产品验收失败');
