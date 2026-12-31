import { writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../../harness/js/run-context.mjs';

const required = name => { const value = process.env[name]; if (!value) throw new Error(`缺少 ${name}`); return value; };
const output = required('BACKYARD_BROWSER_RESULT_PATH');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/resources/test_runtime_actions.py');
const result = { phase: 'initialize', pageErrors: [], requests: [], receipts: [], forbiddenWrites: [],
  boundary: '正式Workbench、真实Gateway与两个托管Backend；Session和运行资源由产品API创建；不替换响应或预写数据库，仅在真实Browser停止成功后丢弃一次HTTP回执；model_stream仅供启动' };
const pending = [], collectionErrors = [];
const phase = async value => { result.phase = value; await writeFile(output, JSON.stringify(result, null, 2) + '\n'); };
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'), headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('运行资源页面Chromium', () => browser.close());
  page = await browser.newPage({ viewport: { width: 1700, height: 1100 } }); page.setDefaultTimeout(20_000);
  page.on('pageerror', cause => result.pageErrors.push(String(cause)));
  page.on('request', request => {
    const path = new URL(request.url()).pathname, method = request.method(), headers = request.headers();
    if (path.startsWith('/api/v1/resources') || /^\/api\/v1\/sessions\/[^/]+\/resources/.test(path)) result.requests.push({ phase: result.phase, path, method,
      owner: { gateway_id: headers['x-backyard-target-gateway-id'], workspace_id: headers['x-backyard-workspace-id'] },
      body: method === 'POST' ? request.postDataJSON() : undefined });
    if (method === 'POST' && /\/(messages|jobs)(\/|$)/.test(path)) result.forbiddenWrites.push({ phase: result.phase, path });
  });
  page.on('requestfinished', request => {
    const path = new URL(request.url()).pathname;
    if (!path.startsWith('/api/v1/resources') && !/^\/api\/v1\/sessions\/[^/]+\/resources/.test(path)) return;
    const observedPhase = result.phase;
    pending.push((async () => { const response = await request.response(), body = await response.json();
      result.receipts.push({ phase: observedPhase, path, status: response.status(), request_id: body.request_id,
        header: response.headers()['x-request-id'], data: body.data, detail: body.detail });
    })().catch(cause => collectionErrors.push(String(cause))));
  });
  await page.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  // 准备、并发控制与只读核验只发一次HTTP请求，避免Chromium在408后隐式重发非幂等创建。
  const api = async (path, owner, body) => {
    const observedPhase = result.phase, method = body === undefined ? 'GET' : 'POST';
    const credential = await (await page.request.get(new URL('/api/gateway/auth/local-credential', page.url()).href, { maxRetries: 0 })).json();
    const recorded = path.startsWith('/api/v1/resources') || /^\/api\/v1\/sessions\/[^/]+\/resources/.test(path);
    if (recorded) result.requests.push({ phase: observedPhase, path, method, owner, body });
    const response = await page.request.fetch(new URL(path, page.url()).href, { method, data: body, maxRetries: 0,
      headers: { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json', ...(owner ? {
        'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id } : {}) } });
    const payload = await response.json();
    const status = response.status(), header = response.headers()['x-request-id'];
    if (recorded) result.receipts.push({ phase: observedPhase, path, status, request_id: payload.request_id, header, data: payload.data, detail: payload.detail });
    if (!response.ok() || payload.request_id !== header) throw new Error(JSON.stringify({ path, status, payload }));
    return payload.data;
  };
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const health = await api('/api/gateway/health'), registered = await api('/api/gateway/workspaces?check_health=false');
  await phase('prepare');
  const a = registered.items.find(item => item.workspace_id === required('BACKYARD_SOURCE_WORKSPACE_A_ID'));
  const b = registered.items.find(item => item.workspace_id === required('BACKYARD_SOURCE_OTHER_WORKSPACE_ID'));
  expect(a?.gateway_id).toBe(health.gateway_id); expect(b?.gateway_id).toBe(health.gateway_id);
  expect((await api('/api/v1/workspace', a)).workspace_id).toBe(a.workspace_id);
  const sessions = await Promise.all([a, b].map(async owner => {
    const session = await api('/api/v1/sessions', owner, { title: '运行资源来源', agent_id: 'default' });
    const main = await api(`/api/v1/sessions/${session.session_id}/main-thread`, owner);
    return { session_id: session.session_id, thread_id: main.thread_id };
  }));
  const terminals = await Promise.all([a, b].map(owner => api('/api/v1/resources/terminals', owner,
    { title: 'Needle 终端', retention_scope: 'workspace' })));
  const browserResource = await api('/api/v1/resources/browsers', a, { ...sessions[0], title: 'Needle 浏览器', retention_scope: 'thread', url: 'about:blank', viewport: { width: 640, height: 480 } });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  await command('workbench.action.closeAllEditors');
  const quick = page.locator('.quick-input-widget'), input = quick.locator('input').first();
  const camel = owner => ({ gatewayId: owner.gateway_id, workspaceId: owner.workspace_id });
  const rows = id => quick.locator('.monaco-list-row').filter({ has: page.locator(`[data-quick-input-id$="/${id}"]`) });
  const find = async (owner, id) => {
    await command('backyard.quickAccess.resources', camel(owner));
    await expect(input).toHaveValue('resource '); await input.fill(`resource ${id}`); await expect(rows(id)).toBeVisible();
  };
  const show = async (owner, id) => {
    await find(owner, id);
    await rows(id).hover();
    const actions = rows(id).getByRole('button', { name: '更多资源动作' });
    await expect(actions).toBeVisible();
    await actions.evaluate(element => element.click());
    await expect(quick.getByText('资源动作 ·')).toBeVisible();
  };
  const resourceActions = value => result.requests.filter(item => item.phase === value && item.method === 'POST'
    && /\/(promote|attach|detach|stop|delete)$/.test(item.path));
  const current = (owner, id) => api(`/api/v1/resources/${id}`, owner);
  const rowAction = async (row, label) => {
    await row.locator('.resource-tree-shortcut[aria-haspopup=menu]').first().click();
    await page.getByRole('menuitem', { name: label, exact: true }).click({ delay: 150 });
  };
  const settle = async (id, action, trigger) => {
    const received = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === `/api/v1/resources/${id}/${action}`, { timeout: 30_000 });
    await trigger();
    const response = await received, payload = await response.json();
    expect(response.status()).toBe(200); expect(payload.request_id).toBe(response.headers()['x-request-id']);
    return payload.data;
  };
  await phase('browse'); await command('backyard.quickAccess.resources', camel(a));
  await input.fill('resource Needle'); await expect(rows(terminals[0].resource_id)).toBeVisible();
  await page.keyboard.press('ArrowDown'); await page.keyboard.press('Escape'); expect(resourceActions(result.phase)).toEqual([]); result.browseOnly = true;
  const focus = async (owner, resourceId) => {
    await find(owner, resourceId);
    const expectedId = await rows(resourceId).locator('[data-quick-input-id]').getAttribute('data-quick-input-id');
    expect(expectedId).toBeTruthy();
    const focused = quick.locator('.monaco-list-row.focused [data-quick-input-id]');
    const rowCount = await quick.locator('.monaco-list-row').count();
    // 渐进发现会保留先到目标的焦点，按实际稳定身份导航，不能假定多按一次正好选中资源。
    for (let index = 0; index <= rowCount; index += 1) {
      if (await focused.count() === 1 && await focused.getAttribute('data-quick-input-id') === expectedId) break;
      await page.keyboard.press('ArrowDown');
    }
    await expect(focused).toHaveAttribute('data-quick-input-id', expectedId);
    await page.keyboard.press('Enter');
  };
  await phase('focus-B'); await focus(b, terminals[1].resource_id);
  const terminalPanel = page.locator('.native-workspace-panel[data-panel-kind="terminal"]:visible');
  await expect(terminalPanel).toHaveAttribute('data-workspace-id', b.workspace_id);
  await expect(terminalPanel.locator(`iframe[src*="workspaceId=${b.workspace_id}"][src*="terminalId=${terminals[1].resource_id}"]`)).toBeVisible();
  // 定位面板只切换查看目标，Gateway 的活动工作区不变。
  expect((await api('/api/gateway/workspaces?check_health=false')).active_workspace).toEqual(registered.active_workspace);
  expect(resourceActions(result.phase)).toEqual([]);
  expect((await current(b, terminals[1].resource_id)).source_thread).toBeNull();
  expect((await current(b, terminals[1].resource_id)).status).toBe('running'); result.focusOtherWorkspace = true;
  await phase('focus-A'); await focus(a, terminals[0].resource_id);
  await expect(terminalPanel).toHaveAttribute('data-workspace-id', a.workspace_id);
  await expect(terminalPanel.locator(`iframe[src*="workspaceId=${a.workspace_id}"][src*="terminalId=${terminals[0].resource_id}"]`)).toBeVisible();
  expect(resourceActions(result.phase)).toEqual([]);
  expect((await current(a, terminals[0].resource_id)).source_thread).toBeNull();
  expect((await current(a, terminals[0].resource_id)).status).toBe('running'); result.focusExactTerminal = true;
  await phase('terminal-appearance');
  const terminalId = terminals[0].resource_id;
  const terminalRow = terminalPanel.locator(`.terminal-panel-list-row[data-resource-id="${terminalId}"]`);
  const terminalLabel = terminalRow.locator('.terminal-panel-list-name');
  const terminalGlyph = terminalRow.locator('[data-terminal-icon]');
  const glyph = locator => locator.evaluate(element => getComputedStyle(element, '::before').content);
  const defaultGlyph = await glyph(terminalGlyph);
  const openTerminalAppearance = async name => {
    await terminalRow.locator('.terminal-panel-list-item').click({ button: 'right' });
    // 原生菜单延迟监听 mouseup，避免打开菜单的右键松开时误触。
    await page.getByRole('menuitem', { name, exact: true }).click({ delay: 150 });
  };
  const appearancePath = `/api/v1/resources/${terminalId}/terminal-appearance`;
  const updateAppearance = async (change, submit) => {
    const next = page.waitForResponse(response => response.request().method() === 'PATCH'
      && new URL(response.url()).pathname === appearancePath);
    await submit();
    const response = await next;
    expect(response.status(), await response.text()).toBe(200);
    const payload = await response.json();
    expect(payload.request_id).toBe(response.headers()['x-request-id']);
    expect(response.request().postDataJSON()).toEqual({ expected_revision: terminals[0].owner_revision, ...change });
    expect(response.request().headers()['x-backyard-workspace-id']).toBe(a.workspace_id);
    expect(response.request().headers()['x-backyard-target-gateway-id']).toBe(a.gateway_id);
    expect(payload.data).toMatchObject({ resource_id: terminalId, owner_revision: terminals[0].owner_revision, status: 'running' });
    return payload.data;
  };
  await openTerminalAppearance('重命名终端');
  const nameEditor = terminalRow.locator('.terminal-panel-name-input input');
  await expect(nameEditor).toHaveValue('Needle 终端');
  await nameEditor.fill('编译终端');
  expect((await updateAppearance({ title: '编译终端' }, () => nameEditor.press('Enter'))).metadata.title).toBe('编译终端');
  await expect(terminalLabel).toHaveText('编译终端');
  await openTerminalAppearance('更改图标');
  const iconGrid = quick.locator('.icon-select-box-container');
  await expect(iconGrid).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  expect(result.requests.filter(item => item.path === appearancePath)).toHaveLength(1);
  await openTerminalAppearance('更改图标');
  await iconGrid.locator('input').fill('rocket');
  const rocket = iconGrid.getByRole('option', { name: 'rocket', exact: true });
  expect((await updateAppearance({ icon: 'rocket' }, () => rocket.click())).metadata.icon).toBe('rocket');
  await expect(terminalGlyph).toHaveAttribute('data-terminal-icon', 'rocket');
  expect(await glyph(terminalGlyph)).not.toBe(defaultGlyph);
  expect(await glyph(terminalGlyph)).not.toBe('normal');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  await focus(a, terminalId);
  await expect(terminalLabel).toHaveText('编译终端');
  await expect(terminalGlyph).toHaveAttribute('data-terminal-icon', 'rocket');
  const persisted = await current(a, terminalId);
  expect(persisted.metadata).toMatchObject({ title: '编译终端', icon: 'rocket', os_pid: terminals[0].metadata.os_pid });
  await openTerminalAppearance('更改图标');
  const reset = iconGrid.locator('.icon-select-actions .codicon-discard');
  await expect(reset).toBeVisible();
  expect((await updateAppearance({ icon: '' }, () => reset.click())).metadata.icon).toBeUndefined();
  await expect(terminalGlyph).toHaveAttribute('data-terminal-icon', 'terminal');
  result.terminalAppearance = true;
  await phase('focus-browser'); await focus(a, browserResource.resource_id);
  const selectedBrowser = page.locator('.native-workspace-panel[data-panel-kind="browser"]:visible .resource-tree-item.is-selected');
  await expect(selectedBrowser).toHaveCount(1);
  await expect(selectedBrowser).toHaveAttribute('data-resource-id', browserResource.resource_id);
  const browserViewer = page.locator('.native-workspace-panel[data-panel-kind="browser"]:visible iframe');
  await expect(browserViewer).toHaveCount(1);
  await expect(browserViewer).toHaveAttribute('src', new RegExp(`browserId=${browserResource.resource_id}`));
  expect((await current(a, browserResource.resource_id)).source_thread).toEqual(sessions[0]);
  expect(resourceActions(result.phase)).toEqual([]); result.focusBrowserWithoutMutation = true;
  await phase('cancel'); await show(a, terminals[0].resource_id); await page.keyboard.press('Escape');
  await expect(input).toHaveValue(`resource ${terminals[0].resource_id}`); await page.keyboard.press('Escape'); expect(resourceActions(result.phase)).toEqual([]); result.cancelOnly = true;
  await phase('stop'); await show(a, terminals[0].resource_id);
  await expect(quick.getByText(/关联 Thread|解除关联/)).toHaveCount(0);
  expect((await settle(terminals[0].resource_id, 'stop', () => quick.getByText('停止资源', { exact: true }).click())).status).toBe('terminated');
  expect((await current(a, terminals[0].resource_id)).status).toBe('terminated');
  expect(resourceActions(result.phase)).toHaveLength(1); expect(resourceActions(result.phase)[0].body).toEqual({ expected_revision: terminals[0].owner_revision });
  expect((await current(a, terminals[0].resource_id)).source_thread).toBeNull();
  expect((await current(b, terminals[1].resource_id)).status).toBe('running'); result.directStop = true;
  await phase('delete'); await show(a, terminals[0].resource_id); await quick.getByText('删除资源', { exact: true }).click();
  const dialog = page.locator('.monaco-dialog-box'); await expect(dialog).toBeVisible();
  expect((await settle(terminals[0].resource_id, 'delete', () => dialog.getByRole('button', { name: '删除资源', exact: true }).click())).status).toBe('deleted');
  expect((await current(a, terminals[0].resource_id)).status).toBe('deleted');
  expect(resourceActions(result.phase)).toHaveLength(1); result.deletedSeparately = true;
  await phase('react'); await command('backyard.browser.focus');
  const panel = page.locator('.native-workspace-panel[data-panel-kind="browser"]:visible');
  const browserRows = panel.locator('.resource-tree-item[data-resource-kind="browser"]');
  await expect(browserRows).toHaveCount(1);
  const row = browserRows;
  await expect(row).toHaveAttribute("data-resource-id", browserResource.resource_id);
  expect((await settle(browserResource.resource_id, 'promote', () => rowAction(row, '保留到工作区'))).retention_scope).toBe('workspace');
  expect((await current(a, browserResource.resource_id)).retention_scope).toBe('workspace');
  expect(resourceActions(result.phase)).toHaveLength(1); expect(resourceActions(result.phase)[0].path).toBe(`/api/v1/resources/${browserResource.resource_id}/promote`); result.originalReact = true;

  await phase('session-prepare');
  // 收起底部预览，给右侧Session资源详情保留正常可操作的高度。
  await command('workbench.action.closePanel');
  const sessionTerminal = await api('/api/v1/resources/terminals', a, { ...sessions[0], title: 'Session 原资源', retention_scope: 'thread' });
  await command('_workbench.open', `backyard://${a.gateway_id}/workspace/${a.workspace_id}/resources/session/${sessions[0].session_id}/threads/${sessions[0].thread_id}`);
  const threadPane = page.locator(`section.backyard-thread[data-session-id="${sessions[0].session_id}"][data-thread-id="${sessions[0].thread_id}"]`).filter({ visible: true });
  await expect(threadPane.locator('textarea[data-testid="composer-input"]')).toBeEnabled();
  const toggle = threadPane.getByRole('button', { name: '切换会话资源', exact: true });
  if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
  const sessionPanel = threadPane.locator('.native-thread-resources');
  await sessionPanel.getByRole('tab', { name: '运行与连接', exact: true }).click();
  const sessionRow = sessionPanel.locator('.resource-tree-item[data-resource-kind="terminal"]');
  await expect(sessionRow).toHaveCount(1);
  await expect(sessionRow).toHaveAttribute('data-resource-id', sessionTerminal.resource_id);
  await expect(sessionRow).not.toContainText(sessionTerminal.resource_id);
  await phase('session-copy');
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(page.url()).origin });
  const copied = () => page.evaluate(() => navigator.clipboard.readText());
  const runtimeBase = `backyard://${a.gateway_id}/workspace/${a.workspace_id}/resources/`;
  const terminalCopy = sessionRow.getByRole('button', { name: '复制 URI', exact: true });
  await terminalCopy.focus();
  await terminalCopy.press('Enter');
  await expect.poll(copied).toBe(runtimeBase + 'terminal/' + sessionTerminal.resource_id);
  const browserItem = sessionPanel.locator(`[data-resource-id="${browserResource.resource_id}"]`);
  await expect(browserItem).not.toContainText(browserResource.resource_id);
  const chevron = browserItem.locator('button.resource-tree-chevron');
  await chevron.click();
  const tabRow = browserItem.locator('.resource-tree-tab');
  await expect(tabRow).toHaveCount(1);
  const tabCopy = tabRow.locator('.resource-tree-shortcut:not([aria-haspopup])');
  await tabRow.hover();
  await tabCopy.click();
  const browserUri = runtimeBase + 'browser/' + browserResource.resource_id;
  const pageUri = browserUri + '/tabs/' + browserResource.metadata.active_page_id;
  await expect.poll(copied).toBe(pageUri);
  await rowAction(browserItem, '复制浏览器 URI');
  await expect.poll(copied).toBe(browserUri);
  await rowAction(tabRow, '复制标签页 URI');
  await expect.poll(copied).toBe(pageUri);
  await page.screenshot({ path: join(dirname(output), 'thread-resources.png') });
  await chevron.click();
  await expect(tabRow).toHaveCount(0);
  expect(result.requests.filter(item => item.phase === result.phase)).toEqual([]);
  // 仅让两条剪贴板写入路径失败，产品菜单、提示和原剪贴板均保持真实。
  await page.evaluate(() => {
    Object.defineProperty(navigator.clipboard, 'writeText', { configurable: true, value: async () => { throw Error('clipboard-denied'); } });
    Object.defineProperty(document, 'execCommand', { configurable: true, value: () => false });
  });
  try {
    await sessionRow.hover();
    await terminalCopy.click();
    await sessionPanel.getByRole('button', { name: /复制失败/ }).click();
    await expect(page.locator('.panel-feedback-details')).toContainText('clipboard-denied');
    await page.keyboard.press('Escape');
    await expect.poll(copied).toBe(pageUri);
  } finally {
    await page.evaluate(() => { delete navigator.clipboard.writeText; delete document.execCommand; });
  }
  result.verifiedClipboard = { browserUri, pageUri, failedCopyPreserved: true };
  await phase('session-stale');
  // 在原 Command 读取详细 owner 前并发发布新版；不替换任何产品响应。
  await page.route(`**/api/v1/resources/${sessionTerminal.resource_id}`, async route => {
    expect(route.request().method()).toBe('GET');
    await api(`/api/v1/resources/${sessionTerminal.resource_id}/promote`, a, { expected_revision: sessionTerminal.owner_revision });
    await route.continue();
  }, { times: 1 });
  await rowAction(sessionRow, '终止');
  await sessionPanel.getByRole('button', { name: /未能终止/ }).click();
  await expect(page.locator('.panel-feedback-details')).toContainText('资源版本已变化');
  await page.keyboard.press('Escape');
  await expect(sessionRow).toHaveCount(1);
  expect(resourceActions(result.phase).map(item => item.path)).toEqual([`/api/v1/resources/${sessionTerminal.resource_id}/promote`]);
  const retained = await current(a, sessionTerminal.resource_id);
  expect(retained.source_thread).toEqual(sessions[0]); result.sessionOwnerConflict = true; result.sessionStopConflict = true;
  await phase('session-stop-prepare');
  const stopTerminal = await api('/api/v1/resources/terminals', a, { ...sessions[0], title: 'Session 停止终端', retention_scope: 'thread' });
  const stopBrowser = await api('/api/v1/resources/browsers', a, { ...sessions[0], title: 'Session 停止浏览器', retention_scope: 'thread',
    url: 'about:blank', viewport: { width: 640, height: 480 } });
  await sessionPanel.getByRole('button', { name: '刷新后台连接', exact: true }).click();
  const terminalStopRow = sessionPanel.locator(`[data-resource-id="${stopTerminal.resource_id}"]`);
  await expect(terminalStopRow).toBeVisible();
  await phase('session-stop-terminal');
  const stoppedTerminal = await settle(stopTerminal.resource_id, 'stop', () => rowAction(terminalStopRow, '终止'));
  expect(stoppedTerminal.status).toBe('terminated'); expect(stoppedTerminal.source_thread).toEqual(sessions[0]);
  expect(resourceActions(result.phase)).toHaveLength(1);
  expect(resourceActions(result.phase)[0].body).toEqual({ expected_revision: stopTerminal.owner_revision });
  await expect.poll(() => result.requests.some(item => item.phase === 'session-stop-terminal' && item.method === 'GET'
    && item.path === `/api/v1/sessions/${sessions[0].session_id}/resources`)).toBe(true);
  expect((await current(a, stopTerminal.resource_id)).status).toBe('terminated'); result.sessionStopTerminal = true;
  await phase('session-stop-browser-unknown');
  const browserStopRow = sessionPanel.locator(`[data-resource-id="${stopBrowser.resource_id}"]`);
  await expect(browserStopRow).toBeVisible();
  // 只丢弃这次真实写入的HTTP回执；后端确已停止，原Command与Session loader必须对账且不能重放。
  await page.route(`**/api/v1/resources/${stopBrowser.resource_id}/stop`, async route => {
    expect(route.request().postDataJSON()).toEqual({ expected_revision: stopBrowser.owner_revision });
    const response = await route.fetch(), payload = await response.json();
    expect(response.status()).toBe(200); expect(payload.request_id).toBe(response.headers()['x-request-id']);
    expect(payload.data.status).toBe('closed');
    result.sessionStopUnknownReceipt = { status: response.status(), request_id: payload.request_id, header: response.headers()['x-request-id'], data: payload.data };
    await route.abort('failed');
  }, { times: 1 });
  await rowAction(browserStopRow, '停止浏览器');
  await sessionPanel.getByRole('button', { name: /未能停止浏览器/ }).click();
  await expect(page.locator('.panel-feedback-details')).toContainText('fetch');
  await page.keyboard.press('Escape');
  await expect.poll(() => result.requests.some(item => item.phase === 'session-stop-browser-unknown' && item.method === 'GET'
    && item.path === `/api/v1/sessions/${sessions[0].session_id}/resources`)).toBe(true);
  const stoppedBrowser = await current(a, stopBrowser.resource_id);
  expect(stoppedBrowser.status).toBe('closed'); expect(stoppedBrowser.source_thread).toEqual(sessions[0]);
  expect(resourceActions(result.phase)).toHaveLength(1);
  expect(result.requests.filter(item => item.phase.startsWith('session-stop-') && item.method === 'POST' && item.path.includes('/control'))).toEqual([]);
  result.sessionStopBrowser = true; result.sessionStopUnknown = true;
  const conflictBrowser = await api('/api/v1/resources/browsers', a, { ...sessions[0], title: '并发保留', retention_scope: 'thread', url: 'about:blank' });
  await phase('conflict'); const before = await current(a, conflictBrowser.resource_id);
  await show(a, conflictBrowser.resource_id);
  const stopPath = `/api/v1/resources/${conflictBrowser.resource_id}/stop`;
  await page.route(`**${stopPath}`, async route => {
    expect(route.request().postDataJSON()).toEqual({ expected_revision: before.owner_revision });
    await api(`/api/v1/resources/${conflictBrowser.resource_id}/promote`, a,
      { expected_revision: before.owner_revision });
    const promoted = await current(a, conflictBrowser.resource_id);
    expect(promoted.status).toBe('running'); expect(promoted.source_thread).toEqual(sessions[0]);
    expect(promoted.owner_revision).toBeGreaterThan(before.owner_revision);
    await route.continue();
  });
  await quick.getByText('停止资源', { exact: true }).click();
  await expect.poll(() => result.receipts.some(item => item.phase === 'conflict' && item.status === 409)).toBe(true);
  expect(resourceActions(result.phase)).toHaveLength(2); expect(resourceActions(result.phase)[1].body.expected_revision).toBe(before.owner_revision);
  await expect(page.locator('.notification-list-item-message').filter({ hasText: /版本|revision/ }).first()).toBeVisible(); result.revisionConflict = true;
  const activeBeforeStop = (await api('/api/gateway/workspaces?check_health=false')).active_workspace;
  await phase('owner-B'); await show(b, terminals[1].resource_id);
  expect((await settle(terminals[1].resource_id, 'stop', () => quick.getByText('停止资源', { exact: true }).click())).status).toBe('terminated');
  expect((await current(b, terminals[1].resource_id)).status).toBe('terminated');
  expect(resourceActions(result.phase)).toHaveLength(1); expect(resourceActions(result.phase)[0].owner).toEqual({ gateway_id: b.gateway_id, workspace_id: b.workspace_id });
  expect((await api('/api/gateway/workspaces?check_health=false')).active_workspace).toEqual(activeBeforeStop); result.ownerB = true;
  await Promise.all(pending); expect(collectionErrors).toEqual([]); expect(result.pageErrors).toEqual([]); expect(result.forbiddenWrites).toEqual([]);
  expect(result.receipts.every(item => item.request_id && item.header === item.request_id)).toBe(true);
  await phase('complete');
} catch (cause) {
  failure = cause; result.error = cause.stack ?? String(cause);
  if (page) await page.screenshot({ path: join(dirname(output), 'runtime-actions-failure.png'), fullPage: false });
} finally {
  await Promise.all(pending); await writeFile(output, JSON.stringify(result, null, 2) + '\n'); await run.close();
}
if (failure) throw failure;
