// Integration：正式 Workbench／真实 Gateway 和 Backend；模型回放仅供启动，不替换响应或业务 writer。
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const required = name => {
  const value = process.env[name];
  if (!value) throw new Error(`工作区动作验收缺少 ${name}`);
  return value;
};
const output = required('BACKYARD_BROWSER_RESULT_PATH');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_workspace_actions.py');
const result = { classification: 'Integration', phase: 'prepare', pageErrors: [], discoveries: [], domainSearches: [],
  lifecycleWrites: [], receipts: [], apiReceipts: [], forbiddenWrites: [],
  boundary: '正式Workbench、真实Gateway／托管Backend和原React导航writer；B在准备阶段登记并停止；无响应替身或浏览器存储预写；模型回放仅供启动' };
const responseReads = [], responseErrors = [];
const checkpoint = async phase => {
  result.phase = phase;
  await writeFile(output, JSON.stringify(result, null, 2) + '\n');
};
let page, failure;
try {
  const profile = await mkdtemp(join(tmpdir(), 'workspace-actions-'));
  const context = await chromium.launchPersistentContext(profile, { executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=0'],
    viewport: { width: 1500, height: 1100 }, permissions: ['clipboard-read', 'clipboard-write'] });
  run.addCleanup('workspace-actions-context', () => context.close());
  page = context.pages()[0];
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  const lifecycle = request => request.method() === 'POST'
    && /\/api\/gateway\/workspaces\/[^/]+\/(activate|reconnect|runtime\/(start|stop))$/.test(new URL(request.url()).pathname);
  page.on('request', request => {
    const url = new URL(request.url()), headers = request.headers();
    const observed = { phase: result.phase, path: url.pathname, method: request.method(),
      owner: { gateway_id: headers['x-backyard-target-gateway-id'], workspace_id: headers['x-backyard-workspace-id'] },
      params: Object.fromEntries(url.searchParams) };
    if (url.pathname === '/api/gateway/search/workspaces') result.discoveries.push(observed);
    if (url.pathname === '/api/gateway/search' || /^\/api\/v1\/(session-catalog|session-threads)\/search$/.test(url.pathname)) result.domainSearches.push(observed);
    if (lifecycle(request)) result.lifecycleWrites.push(observed);
    if (request.method() !== 'GET' && /\/(messages|jobs)(\/|$)/.test(url.pathname)) result.forbiddenWrites.push(observed);
  });
  page.on('requestfinished', request => {
    if (!lifecycle(request)) return;
    const phase = result.phase;
    responseReads.push((async () => {
      const response = await request.response(), body = await response.json();
      result.receipts.push({ phase, path: new URL(request.url()).pathname, status: response.status(),
        header: response.headers()['x-request-id'], request_id: body.request_id });
    })().catch(error => responseErrors.push(String(error))));
  });
  const baseUrl = required('BACKYARD_BROWSER_BASE_URL');
  const api = async (path, owner, data, method = data === undefined ? 'GET' : 'POST') => {
    const credentialResponse = await context.request.get(new URL('/api/gateway/auth/local-credential', baseUrl).href);
    expect(credentialResponse.ok()).toBe(true);
    const credential = await credentialResponse.json();
    const response = await context.request.fetch(new URL(path, baseUrl).href, { method, data, headers: {
      'X-Local-Token': credential.data.token, 'Cache-Control': 'no-cache',
      ...(owner ? { 'X-Backyard-Workspace-Id': owner.workspace_id, 'X-Backyard-Target-Gateway-Id': owner.gateway_id } : {}),
    } });
    const receipt = { path, status: response.status(), header: response.headers()['x-request-id'], body: await response.json() };
    result.apiReceipts.push({ phase: result.phase, ...receipt });
    expect(receipt.status, JSON.stringify(receipt)).toBe(200);
    expect(receipt.body.request_id).toBe(receipt.header);
    return receipt.body.data;
  };
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const owner = ({ gateway_id, workspace_id }) => ({ gateway_id, workspace_id });
  const health = await api('/api/gateway/health'), initial = await api('/api/gateway/workspaces');
  const ownerA = initial.active_workspace, metadata = await api('/api/v1/workspace');
  expect(ownerA.gateway_id).toBe(health.gateway_id);
  expect(metadata.workspace_id).toBe(ownerA.workspace_id);
  await api('/api/gateway/managed-workspaces', undefined,
    { root_path: required('BACKYARD_ACTION_OTHER_WORKSPACE'), name: 'Workspace Actions B' });
  const registered = await api('/api/gateway/workspaces?check_health=false');
  const b = registered.items.find(item => item.name === 'Workspace Actions B');
  expect(b?.gateway_id).toBe(health.gateway_id);
  expect(b?.workspace_id).toBeTruthy();
  const ownerB = owner(b), key = target => JSON.stringify([target.gateway_id, target.workspace_id]);
  result.owners = { a: ownerA, b: ownerB };
  await api(`/api/gateway/workspaces/${ownerA.workspace_id}/activate`, ownerA, {});
  const stopped = await api(`/api/gateway/workspaces/${b.workspace_id}/runtime/stop`, ownerB, undefined, 'POST');
  expect(stopped.status).toBe('stopped');
  expect(stopped.affected_workspace_ids).toEqual([ownerB.workspace_id]);
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const current = () => api('/api/gateway/workspaces?check_health=false');
  const ready = await current();
  expect(ready.active_workspace).toEqual(ownerA);
  expect(ready.items.find(item => key(item) === key(ownerB)).status).toBe('offline');
  const quick = page.locator('.quick-input-widget'), input = quick.locator('input').first();
  const row = quick.locator('.monaco-list-row').filter({ hasText: 'Workspace Actions B' }).filter({ hasText: b.workspace_id });
  const show = async () => {
    await command('workbench.action.quickOpen', 'workspace Workspace Actions B');
    await expect(input).toHaveValue('workspace Workspace Actions B');
    await expect(row).toContainText('offline');
  };
  const activeId = () => quick.locator('.monaco-list-row.focused [data-quick-input-id]').getAttribute('data-quick-input-id');
  const phaseWrites = phase => result.lifecycleWrites.filter(item => item.phase === phase);
  const choose = async label => {
    await page.keyboard.press('Enter');
    await expect(quick).toContainText('工作区动作 · Workspace Actions B');
    await quick.locator('.monaco-list-row').filter({ hasText: label }).click();
  };

  await checkpoint('browse');
  await show();
  await expect.poll(activeId).toBe(key(ownerB));
  await page.keyboard.press('Escape');
  expect(phaseWrites(result.phase)).toEqual([]);
  expect(result.domainSearches.filter(item => item.phase === result.phase)).toEqual([]);
  expect((await current()).active_workspace).toEqual(ownerA);
  result.browseOnly = true;

  await checkpoint('scope-cancel');
  await show();
  await quick.getByRole('button', { name: '选择资源搜索范围', exact: true }).click();
  await expect(quick).toContainText('选择快速访问搜索范围');
  await quick.locator('.monaco-list-row').filter({ hasText: ownerB.gateway_id }).filter({ hasText: ownerB.workspace_id }).getByRole('checkbox').check();
  await page.keyboard.press('Escape');
  await expect(input).toHaveValue('workspace Workspace Actions B');
  await expect.poll(activeId).toBe(key(ownerB));
  expect(phaseWrites(result.phase)).toEqual([]);
  expect((await current()).active_workspace).toEqual(ownerA);
  result.scopeCancelRestored = true;

  await checkpoint('scope-only');
  await choose('在此工作区查找资源');
  await expect(input).toHaveValue('');
  await quick.getByRole('button', { name: '选择搜索范围', exact: true }).click();
  await expect(quick).toContainText('选择快速访问搜索范围');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: ownerB.gateway_id }).filter({ hasText: ownerB.workspace_id }).getByRole('checkbox')).toBeChecked();
  await expect(quick.locator('.monaco-list-row').filter({ hasText: ownerA.gateway_id }).filter({ hasText: ownerA.workspace_id }).getByRole('checkbox')).not.toBeChecked();
  await page.keyboard.press('Escape');
  await expect(input).toHaveValue('');
  await page.keyboard.press('Escape');
  expect(phaseWrites(result.phase)).toEqual([]);
  expect(result.domainSearches.filter(item => item.phase === result.phase)).toEqual([]);
  expect((await current()).active_workspace).toEqual(ownerA);
  result.scopeOnly = true;

  await checkpoint('open-backend-management');
  await show();
  await choose('管理后端');
  const runtime = page.locator('.part.panel').getByTestId('backyard.gatewayServices.runtime');
  const backend = runtime.locator('article');
  await expect(backend).toHaveCount(1);
  await expect(backend).toContainText('Workspace Actions B');
  await backend.getByRole('button', { name: '复制运行时诊断', exact: true }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(ownerB.workspace_id);
  expect(phaseWrites(result.phase)).toEqual([]);
  expect((await current()).active_workspace).toEqual(ownerA);

  await checkpoint('explicit-start');
  await backend.getByRole('button', { name: '加载工作区', exact: true }).click();
  await expect.poll(async () => (await current()).items.find(item => key(item) === key(ownerB)).status, { timeout: 40_000 }).toBe('ready');
  await expect(page.getByTestId(`workspace-node-${key(ownerB)}`).locator('button[aria-expanded]')).toBeEnabled();
  expect(phaseWrites(result.phase)).toEqual([expect.objectContaining({ path: `/api/gateway/workspaces/${b.workspace_id}/runtime/start`, owner: ownerB })]);
  expect((await current()).active_workspace).toEqual(ownerA);
  result.startedWithoutActivation = true;

  await checkpoint('create-folder-in-inactive-workspace');
  const rowB = page.getByTestId(`workspace-node-${key(ownerB)}`);
  const rowA = page.getByTestId(`workspace-node-${key(ownerA)}`);
  const folderDialog = page.getByRole('dialog', { name: '新建会话分组' });
  const openFolderDialog = async () => {
    await rowB.click({ button: 'right' });
    await page.getByRole('menuitem', { name: '新建会话分组', exact: true }).click();
    await expect(folderDialog).toContainText('创建位置：Workspace Actions B');
  };
  const [debugPort] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
  await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
  for (const [themeName, themeClass] of [['Light Modern', 'vs'], ['Dark Modern', 'vs-dark']]) {
    const selectTheme = command('workbench.action.selectTheme');
    await expect(input).toBeVisible();
    await input.fill(themeName);
    await quick.locator('.monaco-list-row').filter({ hasText: themeName }).first().click();
    await selectTheme;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${themeClass}(?: |$)`));
    await openFolderDialog();
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', `http://127.0.0.1:${debugPort}`, '--selector', '.backyard-react-surface >> .workspace-action-dialog'], { timeout: 20_000 });
    await writeFile(join(dirname(output), `workspace-folder-contrast-${themeClass}.log`), stdout + stderr);
    await folderDialog.getByRole('button', { name: '取消', exact: true }).click();
    await expect(folderDialog).toBeHidden();
    await rowB.locator('.session-resource-main-action').press('Control+x');
    await expect(rowB).toHaveAttribute('data-cut', 'true');
    const check = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', `http://127.0.0.1:${debugPort}`, '--selector', '.backyard-react-surface >> .session-resource-explorer'], { timeout: 20_000 });
    await writeFile(join(dirname(output), `tree-cut-${themeClass}.log`), check.stdout + check.stderr);
    await page.screenshot({ path: join(dirname(output), `tree-cut-${themeClass}.png`) });
    await page.keyboard.press('Escape');
    await expect(rowB).not.toHaveAttribute('data-cut', 'true');
  }
  await openFolderDialog();
  const folderName = 'Inactive workspace folder';
  const nameField = folderDialog.getByLabel('分组名称');
  await nameField.fill(folderName);
  await nameField.press('Control+a');
  await nameField.press('Control+x');
  await expect(nameField).toHaveValue('');
  await nameField.press('Control+v');
  await expect(nameField).toHaveValue(folderName);
  const enqueue = page.waitForResponse(response =>
    decodeURIComponent(new URL(response.url()).pathname) === '/api/v1/session-catalog/operations:enqueue'
    && response.request().method() === 'POST');
  await folderDialog.getByRole('button', { name: '创建', exact: true }).click();
  const accepted = await enqueue;
  expect(accepted.status()).toBe(202);
  expect((await accepted.json()).data.workspace_id).toBe(ownerB.workspace_id);
  await expect(folderDialog).toBeHidden();
  const folders = async target => (await api('/api/v1/session-catalog/roots', target)).items
    .filter(item => item.kind === 'folder' && item.name === folderName);
  await expect.poll(() => folders(ownerB)).toHaveLength(1);
  expect(await folders(ownerA)).toEqual([]);
  expect((await current()).active_workspace).toEqual(ownerA);
  expect(phaseWrites(result.phase)).toEqual([]);
  await expect(rowA).toHaveAttribute('aria-current', 'location');
  result.createdFolderWithoutActivation = true;

  await checkpoint('explicit-activate');
  await command('workbench.action.quickOpen', 'workspace Workspace Actions B');
  await expect(row).toContainText('ready');
  await choose('切换到此工作区');
  await expect.poll(async () => (await current()).active_workspace).toEqual(ownerB);
  await expect(rowB).toHaveAttribute('aria-current', 'location');
  expect(phaseWrites(result.phase)).toEqual([expect.objectContaining({ path: `/api/gateway/workspaces/${b.workspace_id}/activate`, owner: ownerB })]);
  result.activatedExplicitly = true;

  await checkpoint('original-menu');
  await page.getByTestId(`workspace-node-${key(ownerB)}`).click({ button: 'right' });
  const menu = page.locator('.agent-sessions-workspace-menu');
  await expect(menu.getByRole('menuitem', { name: '管理后端', exact: true })).toBeVisible();
  await expect(menu.getByRole('menuitem', { name: /^(加载|卸载)工作区$/ })).toHaveCount(0);
  await menu.getByRole('menuitem', { name: '管理后端', exact: true }).click();
  await expect(backend).toHaveCount(1);
  await backend.getByRole('button', { name: '复制运行时诊断', exact: true }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(ownerB.workspace_id);
  expect(phaseWrites(result.phase)).toEqual([]);
  await command('backyard.workspace.activate', { gatewayId: ownerA.gateway_id, workspaceId: ownerA.workspace_id });
  await expect.poll(async () => (await current()).active_workspace).toEqual(ownerA);
  expect(phaseWrites(result.phase)).toEqual([expect.objectContaining({ path: `/api/gateway/workspaces/${ownerA.workspace_id}/activate`, owner: ownerA })]);
  expect((await api('/api/v1/workspace')).workspace_id).toBe(ownerA.workspace_id);
  result.originalMenu = true;

  await checkpoint('tree-keyboard-moves');
  const child = await api('/api/v1/sessions', ownerB, { title: 'Keyboard child' });
  const parent = await api('/api/v1/sessions', ownerB, { title: 'Keyboard parent' });
  const folder = (await folders(ownerB))[0];
  const navigationPath = '/api/gateway/workspace-navigation';
  const makeGroup = async name => (await api(navigationPath + '/folders', undefined, { name })).nodes.find(node => node.name === name);
  const group = await makeGroup('Target group'), nested = await makeGroup('Nested group');
  await page.reload({ waitUntil: 'domcontentloaded' });
  const tree = page.getByTestId('workspace-navigation-root-drop-target');
  const expand = async row => {
    const toggle = row.locator('.session-resource-expand-toggle');
    await expect(toggle).toBeVisible({ timeout: 20000 });
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
  };
  await expand(rowB);
  const catalog = id => tree.getByTestId(`catalog-node-${key(ownerB)}-${id}`);
  const childRow = catalog(child.session_id), parentRow = catalog(parent.session_id);
  const groupRow = id => tree.getByTestId('workspace-folder-node-' + id);
  await childRow.click({ button: 'right' });
  await expect(page.getByRole('menuitem', { name: '复制 URI' })).toBeVisible();
  await expect(page.getByRole('menuitem', { name: '绑定为子会话' })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await childRow.locator('.session-resource-main-action').click();
  await expect(page.locator('.tabs-container .tab.active')).toContainText('Keyboard child');
  const clipboard = await page.evaluate(() => navigator.clipboard.readText());
  await page.keyboard.press('Control+x');
  await expect(childRow).toHaveAttribute('data-cut', 'true');
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(clipboard);
  await parentRow.locator('.session-resource-main-action').click();
  await expect(page.locator('.tabs-container .tab.active')).toContainText('Keyboard parent');
  await page.keyboard.press('Control+v');
  await expect.poll(async () => (await api('/api/v1/sessions/' + child.session_id, ownerB)).parent_session_id).toBe(parent.session_id);
  const move = async (from, to) => {
    await from.locator('button').first().press('Control+x');
    await expect(from).toHaveAttribute('data-cut', 'true');
    await to.press('Control+v');
    await expect(tree.locator('[data-cut]')).toHaveCount(0);
  };
  await move(catalog(folder.node_id), parentRow);
  await expand(parentRow);
  await expect(parentRow.locator('..').getByTestId(`catalog-node-${key(ownerB)}-${folder.node_id}`)).toBeVisible();
  const navigationParent = async id => (await api(navigationPath)).nodes.find(node => node.node_id === id).parent_node_id;
  await move(groupRow(nested.node_id), groupRow(group.node_id));
  await expect.poll(() => navigationParent(nested.node_id)).toBe(group.node_id);
  await expand(groupRow(group.node_id));
  await move(groupRow(nested.node_id), tree);
  await expect.poll(() => navigationParent(nested.node_id)).toBeNull();
  const ref = (await api(navigationPath)).nodes.find(node => node.workspace?.workspace_id === ownerB.workspace_id);
  await move(rowB, groupRow(group.node_id));
  await expect.poll(() => navigationParent(ref.node_id)).toBe(group.node_id);
  await move(rowB, rowA);
  await expect.poll(async () => (await current()).items.find(item => key(item) === key(ownerB)).parent_workspace).toEqual(ownerA);
  result.keyboardMoves = true;
  await Promise.all(responseReads);
  expect(responseErrors).toEqual([]);
  for (const receipt of result.receipts) {
    expect(receipt.status).toBe(200); expect(receipt.request_id).toBeTruthy(); expect(receipt.request_id).toBe(receipt.header);
  }
  expect(result.discoveries.some(item => item.params.query === 'Workspace Actions B')).toBe(true);
  expect(result.discoveries.every(item => item.method === 'GET')).toBe(true);
  expect(result.forbiddenWrites).toEqual([]);
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) { failure = error; }
finally {
  try { if (failure && page) await page.screenshot({ path: output.replace(/\.json$/, '.failure.png'), fullPage: true }); }
  catch (error) { failure = new AggregateError([failure, error], '场景与截图均失败'); }
  if (failure) result.error = String(failure.stack ?? failure);
  await writeFile(output, JSON.stringify(result, null, 2) + '\n');
  await run.close();
}
if (failure) throw failure;
console.log(JSON.stringify({ phase: result.phase, output }));
