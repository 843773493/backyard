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
  const terminals = await Promise.all([a, b].map((owner, i) => api('/api/v1/resources/terminals', owner,
    { ...sessions[i], title: 'Needle 终端', retention_scope: 'workspace' })));
  const unopenedSession = await api('/api/v1/sessions', b, { title: '运行资源关联目标', agent_id: 'default' });
  const unopened = { session_id: unopenedSession.session_id,
    thread_id: (await api(`/api/v1/sessions/${unopenedSession.session_id}/main-thread`, b)).thread_id };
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
  const revealResourceRow = async (rows, id) => {
    for (const candidate of await rows.all()) {
      const details = candidate.locator('.resource-tree-chevron');
      if (await details.getAttribute('aria-expanded') !== 'true') await details.click();
      const metadata = candidate.locator('details.resource-details');
      if (await metadata.getAttribute('open') === null) await metadata.locator('summary').click();
    }
    const row = rows.filter({ has: page.locator(`[title="${id}"]`) });
    await expect(row.locator(`[title="${id}"]`)).toBeVisible();
    return row;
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
  expect((await api('/api/gateway/workspaces?check_health=false')).active_workspace).toEqual({ gateway_id: b.gateway_id, workspace_id: b.workspace_id });
  expect(resourceActions(result.phase)).toEqual([]);
  expect((await current(b, terminals[1].resource_id)).thread_associations).toEqual([sessions[1]]);
  expect((await current(b, terminals[1].resource_id)).status).toBe('running'); result.focusOtherWorkspace = true;
  await phase('focus-A'); await focus(a, terminals[0].resource_id);
  await expect(terminalPanel).toHaveAttribute('data-workspace-id', a.workspace_id);
  await expect(terminalPanel.locator(`iframe[src*="workspaceId=${a.workspace_id}"][src*="terminalId=${terminals[0].resource_id}"]`)).toBeVisible();
  expect(resourceActions(result.phase)).toEqual([]);
  expect((await current(a, terminals[0].resource_id)).thread_associations).toEqual([sessions[0]]);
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
  await expect(input).toHaveValue('Needle 终端');
  await input.fill('编译终端');
  expect((await updateAppearance({ title: '编译终端' }, () => input.press('Enter'))).metadata.title).toBe('编译终端');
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
  const reset = quick.locator('.quick-input-list .monaco-list-row').filter({ hasText: /Reset to default|恢复默认|重置为默认/i });
  expect((await updateAppearance({ icon: '' }, () => reset.click())).metadata.icon).toBeUndefined();
  await expect(terminalGlyph).toHaveAttribute('data-terminal-icon', 'terminal');
  result.terminalAppearance = true;
  await phase('focus-browser'); await focus(a, browserResource.resource_id);
  const selectedBrowser = page.locator('.native-workspace-panel[data-panel-kind="browser"]:visible .resource-tree-item.is-selected');
  await expect(selectedBrowser).toHaveCount(1);
  const browserDetails = selectedBrowser.locator('.resource-tree-chevron');
  if (await browserDetails.getAttribute('aria-expanded') !== 'true') await browserDetails.click();
  const browserMetadata = selectedBrowser.locator('details.resource-details');
  if (await browserMetadata.getAttribute('open') === null) await browserMetadata.locator('summary').click();
  await expect(selectedBrowser.locator(`[title="${browserResource.resource_id}"]`)).toBeVisible();
  await expect(page.locator('.native-workspace-panel[data-panel-kind="browser"]:visible iframe')).toHaveCount(0);
  expect((await current(a, browserResource.resource_id)).thread_associations).toEqual([sessions[0]]);
  expect(resourceActions(result.phase)).toEqual([]); result.focusBrowserWithoutAttach = true;
  await phase('attach-cancel'); await show(b, terminals[1].resource_id);
  await quick.getByText('关联 Thread', { exact: true }).click();
  await expect(input).toHaveValue('thread '); await page.keyboard.press('Escape');
  await expect(quick).not.toBeVisible(); expect(resourceActions(result.phase)).toEqual([]);
  await expect(page.locator('.tabs-container .tab')).toHaveCount(0); result.attachSelectionCancelled = true;

  await phase('attach-unopened'); await show(b, terminals[1].resource_id);
  await quick.getByText('关联 Thread', { exact: true }).click();
  await expect(input).toHaveValue('thread '); await input.fill(`thread ${unopened.thread_id}`);
  const targetThread = quick.locator('.monaco-list-row').filter({ hasText: unopened.thread_id });
  await expect(targetThread).toHaveCount(1); await targetThread.hover();
  await expect(targetThread.locator('.quick-input-list-entry-action-bar .action-label')).toHaveCount(0);
  const associated = await settle(terminals[1].resource_id, 'attach', () => targetThread.click());
  expect(associated.thread_associations).toEqual([sessions[1], unopened]);
  expect(resourceActions(result.phase)).toHaveLength(1);
  expect(resourceActions(result.phase)[0]).toMatchObject({ owner: { gateway_id: b.gateway_id, workspace_id: b.workspace_id },
    body: { expected_revision: terminals[1].owner_revision, thread: unopened } });
  await expect(page.locator('.tabs-container .tab')).toHaveCount(0); result.attachUnopenedThread = true;

  await phase('detach-unopened'); await show(b, terminals[1].resource_id);
  await quick.getByText('解除关联', { exact: true }).click();
  const restored = await settle(terminals[1].resource_id, 'detach', () => quick.getByText(unopened.thread_id, { exact: true }).click());
  expect(restored.thread_associations).toEqual([sessions[1]]); expect(restored.status).toBe('running');
  expect(resourceActions(result.phase)).toHaveLength(1); result.detachSelectedThreadOnly = true;
  await phase('cancel'); await show(a, terminals[0].resource_id); await page.keyboard.press('Escape');
  await expect(input).toHaveValue(`resource ${terminals[0].resource_id}`); await page.keyboard.press('Escape'); expect(resourceActions(result.phase)).toEqual([]); result.cancelOnly = true;
  await phase('stop'); await show(a, terminals[0].resource_id);
  expect((await settle(terminals[0].resource_id, 'stop', () => quick.getByText('停止资源', { exact: true }).click())).status).toBe('terminated');
  expect((await current(a, terminals[0].resource_id)).status).toBe('terminated');
  expect(resourceActions(result.phase)).toHaveLength(1); expect(resourceActions(result.phase)[0].body).toEqual({ expected_revision: terminals[0].owner_revision });
  expect((await current(a, terminals[0].resource_id)).thread_associations).toEqual([sessions[0]]);
  expect((await current(b, terminals[1].resource_id)).status).toBe('running'); result.directStop = true;
  await phase('detach'); await show(a, terminals[0].resource_id); await quick.getByText('解除关联', { exact: true }).click();
  await expect(quick).toContainText('选择要解除的 Thread 关联');
  expect((await settle(terminals[0].resource_id, 'detach', () => quick.getByText(sessions[0].thread_id, { exact: true }).click())).thread_associations).toEqual([]);
  expect((await current(a, terminals[0].resource_id)).thread_associations).toEqual([]);
  expect((await current(a, terminals[0].resource_id)).status).toBe('terminated');
  expect(resourceActions(result.phase)).toHaveLength(1); expect(resourceActions(result.phase)[0].body.thread).toEqual(sessions[0]); result.detachedWithoutDelete = true;
  await phase('delete'); await show(a, terminals[0].resource_id); await quick.getByText('删除资源', { exact: true }).click();
  const dialog = page.locator('.monaco-dialog-box'); await expect(dialog).toBeVisible();
  expect((await settle(terminals[0].resource_id, 'delete', () => dialog.getByRole('button', { name: '删除资源', exact: true }).click())).status).toBe('deleted');
  expect((await current(a, terminals[0].resource_id)).status).toBe('deleted');
  expect(resourceActions(result.phase)).toHaveLength(1); result.deletedSeparately = true;
  await phase('react'); await command('backyard.browser.focus');
  const panel = page.locator('.native-workspace-panel[data-panel-kind="browser"]:visible');
  const browserRows = panel.locator('.resource-tree-item[data-resource-kind="browser"]');
  await expect(browserRows).toHaveCount(1);
  // 原资源ID位于展开详情，先只展开展示，再核精确ID后执行管理动作。
  const row = await revealResourceRow(browserRows, browserResource.resource_id);
  expect((await settle(browserResource.resource_id, 'promote', () => row.getByRole('button', { name: '保留到工作区', exact: true }).click())).retention_scope).toBe('workspace');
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
  await sessionRow.locator('.resource-tree-chevron').click();
  await sessionRow.locator('details.resource-details > summary').click();
  await expect(sessionRow.locator(`[title="${sessionTerminal.resource_id}"]`)).toBeVisible();
  await phase('session-stale');
  // 在原 Command 读取详细 owner 前并发发布新版；不替换任何产品响应。
  await page.route(`**/api/v1/resources/${sessionTerminal.resource_id}`, async route => {
    expect(route.request().method()).toBe('GET');
    await api(`/api/v1/resources/${sessionTerminal.resource_id}/promote`, a, { expected_revision: sessionTerminal.owner_revision });
    await route.continue();
  }, { times: 1 });
  await sessionRow.locator('.resource-action-cancel').click();
  await sessionPanel.getByRole('button', { name: /未能终止/ }).click();
  await expect(page.locator('.panel-feedback-details')).toContainText('资源版本已变化');
  await page.keyboard.press('Escape');
  // 原 loader 在强制重读时卸载资源行，刷新后重新展开权威版本。
  await expect(sessionRow).toHaveCount(1);
  await sessionRow.locator('.resource-tree-chevron').click();
  await expect(sessionRow.getByText('保留到工作区', { exact: true })).toBeVisible();
  expect(resourceActions(result.phase).map(item => item.path)).toEqual([`/api/v1/resources/${sessionTerminal.resource_id}/promote`]);
  const retained = await current(a, sessionTerminal.resource_id);
  expect(retained.thread_associations).toEqual([sessions[0]]); result.sessionOwnerConflict = true; result.sessionStopConflict = true;
  await phase('session-detach');
  const detachedSessionResource = await settle(sessionTerminal.resource_id, 'detach', () => sessionRow.getByRole('button', { name: '解除关联', exact: true }).click());
  expect(detachedSessionResource.thread_associations).toEqual([]);
  expect(detachedSessionResource.status).toBe('running');
  expect(resourceActions(result.phase)).toHaveLength(1);
  expect(resourceActions(result.phase)[0]).toMatchObject({ owner: { gateway_id: a.gateway_id, workspace_id: a.workspace_id },
    body: { expected_revision: retained.owner_revision, thread: sessions[0] } });
  await expect(sessionRow).toHaveCount(0); result.sessionDetach = true;
  await phase('session-stop-prepare');
  const stopTerminal = await api('/api/v1/resources/terminals', a, { ...sessions[0], title: 'Session 停止终端', retention_scope: 'thread' });
  const stopBrowser = await api('/api/v1/resources/browsers', a, { ...sessions[0], title: 'Session 停止浏览器', retention_scope: 'thread',
    url: 'about:blank', viewport: { width: 640, height: 480 } });
  await sessionPanel.getByRole('button', { name: '刷新后台连接', exact: true }).click();
  const terminalStopRows = sessionPanel.locator('.resource-tree-item[data-resource-kind="terminal"]');
  await expect(terminalStopRows).toHaveCount(1);
  const terminalStopRow = await revealResourceRow(terminalStopRows, stopTerminal.resource_id);
  await phase('session-stop-terminal');
  const stoppedTerminal = await settle(stopTerminal.resource_id, 'stop', () => terminalStopRow.locator('.resource-action-cancel').click());
  expect(stoppedTerminal.status).toBe('terminated'); expect(stoppedTerminal.thread_associations).toEqual([sessions[0]]);
  expect(resourceActions(result.phase)).toHaveLength(1);
  expect(resourceActions(result.phase)[0].body).toEqual({ expected_revision: stopTerminal.owner_revision });
  await expect.poll(() => result.requests.some(item => item.phase === 'session-stop-terminal' && item.method === 'GET'
    && item.path === `/api/v1/sessions/${sessions[0].session_id}/resources`)).toBe(true);
  expect((await current(a, stopTerminal.resource_id)).status).toBe('terminated'); result.sessionStopTerminal = true;
  await phase('session-stop-browser-unknown');
  const browserStopRows = sessionPanel.locator('.resource-tree-item[data-resource-kind="browser"]');
  await expect(browserStopRows).toHaveCount(2);
  const browserStopRow = await revealResourceRow(browserStopRows, stopBrowser.resource_id);
  // 只丢弃这次真实写入的HTTP回执；后端确已停止，原Command与Session loader必须对账且不能重放。
  await page.route(`**/api/v1/resources/${stopBrowser.resource_id}/stop`, async route => {
    expect(route.request().postDataJSON()).toEqual({ expected_revision: stopBrowser.owner_revision });
    const response = await route.fetch(), payload = await response.json();
    expect(response.status()).toBe(200); expect(payload.request_id).toBe(response.headers()['x-request-id']);
    expect(payload.data.status).toBe('closed');
    result.sessionStopUnknownReceipt = { status: response.status(), request_id: payload.request_id, header: response.headers()['x-request-id'], data: payload.data };
    await route.abort('failed');
  }, { times: 1 });
  await browserStopRow.locator('.resource-action-cancel').click();
  await sessionPanel.getByRole('button', { name: /未能关闭/ }).click();
  await expect(page.locator('.panel-feedback-details')).toContainText('fetch');
  await page.keyboard.press('Escape');
  await expect.poll(() => result.requests.some(item => item.phase === 'session-stop-browser-unknown' && item.method === 'GET'
    && item.path === `/api/v1/sessions/${sessions[0].session_id}/resources`)).toBe(true);
  const stoppedBrowser = await current(a, stopBrowser.resource_id);
  expect(stoppedBrowser.status).toBe('closed'); expect(stoppedBrowser.thread_associations).toEqual([sessions[0]]);
  expect(resourceActions(result.phase)).toHaveLength(1);
  expect(result.requests.filter(item => item.phase.startsWith('session-stop-') && item.method === 'POST' && item.path.includes('/control'))).toEqual([]);
  result.sessionStopBrowser = true; result.sessionStopUnknown = true;
  await command('backyard.browser.focus');
  // 恢复的 Browser attach 会聚焦地址栏；先正常结束预览，再进入独立资源管理场景。
  await page.locator('.workspace-browser-panel').getByRole('button', { name: '关闭运行时预览', exact: true }).click();
  await expect(page.locator('.workspace-browser-panel iframe')).toHaveCount(0);
  await phase('conflict'); const before = await current(a, browserResource.resource_id);
  await show(a, browserResource.resource_id);
  const stopPath = `/api/v1/resources/${browserResource.resource_id}/stop`;
  await page.route(`**${stopPath}`, async route => {
    expect(route.request().postDataJSON()).toEqual({ expected_revision: before.owner_revision });
    await api(`/api/v1/resources/${browserResource.resource_id}/detach`, a,
      { expected_revision: before.owner_revision, thread: sessions[0] });
    const detached = await current(a, browserResource.resource_id);
    expect(detached.status).toBe('running'); expect(detached.thread_associations).toEqual([]);
    expect(detached.owner_revision).toBeGreaterThan(before.owner_revision);
    await route.continue();
  });
  await quick.getByText('停止资源', { exact: true }).click();
  await expect.poll(() => result.receipts.some(item => item.phase === 'conflict' && item.status === 409)).toBe(true);
  expect(resourceActions(result.phase)).toHaveLength(2); expect(resourceActions(result.phase)[1].body.expected_revision).toBe(before.owner_revision);
  await expect(page.locator('.notification-list-item-message').filter({ hasText: /版本|revision/ }).first()).toBeVisible(); result.revisionConflict = true;
  await phase('owner-B'); await show(b, terminals[1].resource_id);
  expect((await settle(terminals[1].resource_id, 'stop', () => quick.getByText('停止资源', { exact: true }).click())).status).toBe('terminated');
  expect((await current(b, terminals[1].resource_id)).status).toBe('terminated');
  expect(resourceActions(result.phase)).toHaveLength(1); expect(resourceActions(result.phase)[0].owner).toEqual({ gateway_id: b.gateway_id, workspace_id: b.workspace_id });
  expect((await api('/api/gateway/workspaces?check_health=false')).active_workspace).toEqual({ gateway_id: a.gateway_id, workspace_id: a.workspace_id }); result.ownerB = true;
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
