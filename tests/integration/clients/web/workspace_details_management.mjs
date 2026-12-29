import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BACKYARD_WORKSPACE_DETAILS_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, '必须设置正式测试产物目录');
const result = { phase: 'initialization', pageErrors: [], unexpectedCalls: [], requests: [], route_stubs: [], boundary: fixture.transportBoundary };
let browser, context, page, failure;
const pending = new Set(), cleanupErrors = [];
const key = (gatewayId, workspaceId) => JSON.stringify([gatewayId, workspaceId]);
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  context = await browser.newContext({ permissions: ['clipboard-read', 'clipboard-write'], viewport: { width: 1500, height: 1000 } });
  page = await context.newPage();
  page.setDefaultTimeout(20000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    if (/tool-approvals|\/messages(?:$|\?)|\/chat\/completions|\/responses(?:$|\?)/.test(new URL(request.url()).pathname)) result.unexpectedCalls.push(request.url());
  });
  page.on('response', response => {
    const request = response.request(), url = new URL(response.url());
    const mutation = request.method() !== 'GET' && (url.pathname === '/api/gateway/managed-workspaces'
      || /^\/api\/gateway\/workspaces\/[^/]+(?:\/activate)?$/.test(url.pathname));
    if (!mutation && !['/api/gateway/local-directories', '/api/gateway/diagnostics', '/api/v1/workspace'].includes(url.pathname)) return;
    const operation = (async () => {
      const payload = await response.json(), requestId = response.headers()['x-request-id'];
      assert(requestId);
      assert.equal(payload.request_id, requestId);
      result.requests.push({ phase: result.phase, path: url.pathname, query: url.search, method: request.method(), status: response.status(), requestId,
        targetGateway: request.headers()['x-backyard-target-gateway-id'], workspaceId: request.headers()['x-backyard-workspace-id'],
        body: request.postData() ? request.postDataJSON() : undefined });
    })();
    pending.add(operation); void operation.finally(() => pending.delete(operation)).catch(error => cleanupErrors.push(error.stack));
  });
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (url, { gatewayId = fixture.gatewayA, workspaceId = fixture.workspaceId, method = 'GET', body } = {}) => page.evaluate(async ({ url, gatewayId, workspaceId, method, body }) => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(url, { method, headers: { 'X-Local-Token': credential.token, 'X-Backyard-Target-Gateway-Id': gatewayId,
      'X-Backyard-Workspace-Id': workspaceId, ...(body ? { 'Content-Type': 'application/json' } : {}) }, ...(body ? { body: JSON.stringify(body) } : {}) });
    const payload = await response.json(), requestId = response.headers.get('X-Request-ID');
    if (!response.ok || !requestId || payload.request_id && payload.request_id !== requestId) throw new Error(`${url}: ${response.status} ${JSON.stringify(payload)}`);
    return payload.data;
  }, { url, gatewayId, workspaceId, method, body });
  const details = page.getByRole('dialog', { name: '工作区详情', exact: true });
  const workspaceUri = (gatewayId, workspaceId) => `backyard://${gatewayId}/workspace/${workspaceId}`;
  const clipboard = () => page.evaluate(() => navigator.clipboard.readText());
  const copyFromMenu = async (row, uri) => {
    await row.click({ button: 'right' });
    await page.getByRole('menuitem', { name: '复制 URI', exact: true }).click();
    await expect.poll(clipboard).toBe(uri);
  };
  const showDetails = async (gatewayId, workspaceId) => {
    await command('backyard.workspace.details', { gatewayId, workspaceId });
    await expect(details).toBeVisible();
    await expect(details).toContainText(gatewayId);
    await expect(details).toContainText(workspaceUri(gatewayId, workspaceId));
    // 等详情读取完成，再切换到重命名或设置，避免弹窗关闭时取消尚未读完的响应。
    await expect(details).toContainText(path.join(gatewayId === fixture.gatewayB ? fixture.remoteRoot : fixture.workspaceRoot, '.bkyd'));
  };
  const closeDetails = () => details.getByRole('button', { name: '关闭工作区详情', exact: true }).first().click();
  const addDialog = page.getByRole('dialog', { name: '选择工作区所在设备', exact: true });
  const directories = page.getByRole('dialog', { name: '选择工作区文件夹', exact: true });
  const browseDirectory = async (device, root) => {
    await page.locator('.pane-header').filter({ has: page.getByText('会话', { exact: true }) }).hover();
    await page.getByRole('toolbar', { name: '会话操作', exact: true })
      .getByRole('button', { name: '添加工作区', exact: true }).click();
    await addDialog.getByRole('button').filter({ hasText: device }).click();
    const address = directories.getByRole('textbox', { name: '目标主机目录路径', exact: true });
    await expect(address).toBeEnabled();
    // 等初始目录回填完成，避免路径全选与主目录回填交错。
    if (device === '当前电脑') await expect(address).not.toHaveValue('');
    else await expect(directories.locator('.workspace-add-results')).toHaveAttribute('aria-busy', 'false');
    const directoryPath = root + '/';
    const read = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/local-directories' && new URL(response.url()).searchParams.get('path') === directoryPath);
    await address.fill(directoryPath);
    await expect(address).toHaveValue(directoryPath);
    await address.press('Enter');
    return read;
  };
  const chooseDirectory = async (device, root) => {
    const response = await browseDirectory(device, root);
    assert.equal(response.status(), 200, await response.text());
    const directory = (await response.json()).data;
    assert(directory.path.startsWith('backyard://gateway/'), directory.path);
    assert(directory.path.includes(device === '当前电脑' ? fixture.gatewayA : fixture.gatewayB), directory.path);
    await expect(directories.getByRole('button', { name: '添加工作区', exact: true })).toBeEnabled();
    return directory.path;
  };
  const submitRegistration = async binding => {
    const response = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/managed-workspaces' && response.request().method() === 'POST', { timeout: 150000 });
    await directories.getByRole('button', { name: '添加工作区', exact: true }).click();
    const receipt = await response;
    assert.equal(receipt.request().postDataJSON().root_path, binding);
    assert.equal(receipt.request().postDataJSON().create_directory, false);
    return receipt;
  };
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const primaryRow = page.getByTestId('workspace-node-' + key(fixture.gatewayA, fixture.workspaceId));
  await expect(primaryRow).toBeVisible({ timeout: 30000 });
  result.initialization = { health: await api('/api/gateway/health'), workspaces: await api('/api/gateway/workspaces'), workspace: await api('/api/v1/workspace') };
  assert.equal(result.initialization.health.gateway_id, fixture.gatewayA);
  assert.equal(result.initialization.workspace.workspace_id, fixture.workspaceId);

  await copyFromMenu(primaryRow, workspaceUri(fixture.gatewayA, fixture.workspaceId));
  result.phase = 'remote-details-owner';
  const firstStarted = performance.now();
  await showDetails(fixture.gatewayB, fixture.workspaceId);
  result.firstAvailableMs = performance.now() - firstStarted;
  assert(result.firstAvailableMs <= 3000);
  await details.getByRole('button', { name: '复制 URI', exact: true }).click();
  await expect.poll(clipboard).toBe(workspaceUri(fixture.gatewayB, fixture.workspaceId));
  const remote = result.initialization.workspaces.items.find(item => item.gateway_id === fixture.gatewayB);
  await expect(details).toContainText(fixture.gatewayA);
  await expect(details).toContainText(remote.backend_id ?? '未分配');
  await expect(details).toContainText(fixture.connectionId);
  result.remoteDataDirectory = path.join(fixture.remoteRoot, '.bkyd');
  await details.locator('.workspace-details-help > summary').click();
  await expect(details.getByText(/移除只注销登记/)).toBeVisible();
  assert.deepEqual((await api('/api/gateway/workspaces')).active_workspace, { gateway_id: fixture.gatewayA, workspace_id: fixture.workspaceId });
  const [remoteSettings] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/config/sources'),
    details.getByRole('button', { name: '工作区设置', exact: true }).click(),
  ]);
  assert.equal(remoteSettings.status(), 200, await remoteSettings.text());
  const quick = page.locator('.quick-input-widget');
  await expect(quick.getByText('工作区专属设置', { exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  await expect(details).toBeHidden();

  result.phase = 'remote-directory-browse';
  const remoteDirectory = await browseDirectory('详情目标 B', fixture.remoteRoot);
  assert.equal(remoteDirectory.status(), 200, await remoteDirectory.text());
  await directories.getByRole('button', { name: '取消', exact: true }).click();

  result.phase = 'local-registration-cancel';
  let binding = await chooseDirectory('当前电脑', fixture.workspaceRoot);
  await directories.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(result.requests.filter(item => item.method === 'POST' && item.path === '/api/gateway/managed-workspaces').length, 0);
  result.phase = 'local-registration';
  binding = await chooseDirectory('当前电脑', fixture.workspaceRoot);
  const created = await submitRegistration(binding);
  assert.equal(created.status(), 200, await created.text());
  await expect(directories).toBeHidden({ timeout: 30000 });
  const registered = (await api('/api/gateway/workspaces')).items.find(item => item.gateway_id === fixture.gatewayA && item.workspace_id !== fixture.workspaceId);
  assert(registered && registered.backend_id && registered.backend_generation);
  result.workspaceId = registered.workspace_id;
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await expect(details).toContainText(registered.backend_id);
  await expect(details).toContainText(registered.backend_generation);
  await expect(details.locator('li')).toContainText(registered.workspace_id);
  result.phase = 'rename-cancel-and-save';
  await details.getByRole('button', { name: '重命名', exact: true }).click();
  const rename = page.getByRole('dialog', { name: '重命名工作区', exact: true });
  await rename.getByRole('textbox', { name: '工作区名称', exact: true }).fill('取消工作区名称');
  await rename.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(result.requests.filter(item => item.method === 'PATCH').length, 0);
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await details.getByRole('button', { name: '重命名', exact: true }).click();
  const renamedWorkspace = '详情注册工作区';
  await rename.getByRole('textbox', { name: '工作区名称', exact: true }).fill(renamedWorkspace);
  const renamed = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/workspaces/' + registered.workspace_id && response.request().method() === 'PATCH');
  await rename.getByRole('button', { name: '保存', exact: true }).click();
  assert.equal((await renamed).status(), 200);
  await expect(rename).toBeHidden();
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await expect(details).toContainText(renamedWorkspace);
  result.localDataDirectory = path.join(fixture.workspaceRoot, '.bkyd');

  result.phase = 'frozen-local-settings';
  await details.getByRole('button', { name: '工作区设置', exact: true }).click();
  await expect(details).toBeHidden();
  await expect(quick).toContainText('workspace_root_mutable_override');
  await quick.locator('.monaco-list-row').filter({ hasText: 'workspace_root_mutable_override' }).click();
  await expect(details).toBeHidden();
  const header = page.locator('.settings-context-label:visible');
  await expect(header).toContainText(fixture.gatewayA);
  await expect(page.locator('.settings-category-context:visible .settings-scope-button')).toHaveText(renamedWorkspace);
  await header.locator('summary').first().click();
  const inheritance = header.locator('.configuration-source-inheritance');
  await inheritance.locator('summary').first().click();
  await expect(inheritance.locator('button[aria-current="true"]')).toContainText('工作区专属设置');
  result.phase = 'frozen-workspace-logs';
  await showDetails(fixture.gatewayA, registered.workspace_id);
  const diagnosticsResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/diagnostics' && new URL(response.url()).searchParams.get('workspace_id') === registered.workspace_id);
  await details.getByRole('button', { name: '工作区日志', exact: true }).click();
  const diagnostics = await diagnosticsResponse;
  assert.equal(diagnostics.status(), 200, await diagnostics.text());
  assert.equal(diagnostics.request().headers()['x-backyard-target-gateway-id'], fixture.gatewayA);
  const diagnosticPanel = page.locator('.settings-editor:visible');
  await expect(diagnosticPanel.locator('.settings-category-context .settings-scope-button')).toHaveText(renamedWorkspace);
  await command('workbench.action.closeActiveEditor');

  result.phase = 'open-original-workspace-action';
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await details.getByRole('button', { name: '打开工作区', exact: true }).click();
  await expect(details).toBeHidden();
  assert.deepEqual((await api('/api/gateway/workspaces')).active_workspace, { gateway_id: fixture.gatewayA, workspace_id: registered.workspace_id });
  await command('backyard.workspace.activate', { gatewayId: fixture.gatewayA, workspaceId: fixture.workspaceId });
  await command('workbench.action.closeActiveEditor');
  const row = page.getByTestId('workspace-node-' + key(fixture.gatewayA, registered.workspace_id));
  await row.getByRole('button', { name: '折叠工作区 详情注册工作区', exact: true }).click();
  const session = await api('/api/v1/sessions', { workspaceId: registered.workspace_id, method: 'POST', body: { title: '注销保留的会话' } });
  result.sessionId = session.session_id;
  await copyFromMenu(row, workspaceUri(fixture.gatewayA, registered.workspace_id));
  const toggle = row.locator('.session-resource-expand-toggle');
  if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
  const sessionRow = page.getByTestId(`catalog-node-${key(fixture.gatewayA, registered.workspace_id)}-${session.session_id}`)
    .locator(`button[data-session-id="${session.session_id}"]`);
  await copyFromMenu(sessionRow, workspaceUri(fixture.gatewayA, registered.workspace_id) + '/resources/session/' + session.session_id);
  result.phase = 'folder-uri';
  const workspaceId = registered.workspace_id;
  const snapshot = await api('/api/v1/session-catalog/snapshot', { workspaceId });
  await api('/api/v1/session-catalog/operations:enqueue', { workspaceId, method: 'POST', body: { intents: [{
    client_operation_id: 'op_' + crypto.randomUUID().replaceAll('-', ''), client_sequence: 1,
    base_catalog_revision: snapshot.catalog_revision, kind: 'create_folder', name: '会话分组地址',
  }] } });
  const folderRow = page.locator('.session-resource-row').filter({ hasText: '会话分组地址' });
  await expect(folderRow).toBeVisible();
  const folderId = (await folderRow.getAttribute('data-testid')).slice(('catalog-node-' + key(fixture.gatewayA, workspaceId) + '-').length);
  await copyFromMenu(folderRow.getByText('会话分组地址', { exact: true }), workspaceUri(fixture.gatewayA, workspaceId) + '/resources/folder/' + folderId);
  result.phase = 'remove-registration';
  const confirm = page.locator('dialog.workspace-action-dialog');
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await details.getByRole('button', { name: '移除工作区登记', exact: true }).click();
  await expect(confirm).toContainText(renamedWorkspace);
  await confirm.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(result.requests.filter(item => item.method === 'DELETE').length, 0);
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await details.getByRole('button', { name: '移除工作区登记', exact: true }).click();
  await expect(confirm).toContainText('工作区目录和会话文件会保留');
  const removed = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/workspaces/' + registered.workspace_id && response.request().method() === 'DELETE', { timeout: 150000 });
  await confirm.getByRole('button', { name: '移除', exact: true }).click();
  const removal = await removed;
  await Promise.all(pending);
  assert.equal(result.requests.filter(item => item.method === 'DELETE').length, 1);
  assert(removal.headers()['x-request-id']);
  assert.equal(removal.status(), 200, await removal.text());
  assert.equal(removal.request().postData(), null);
  assert.equal(new URL(removal.url()).searchParams.get('force'), 'false');
  await expect(confirm).toBeHidden();
  await expect(row).toHaveCount(0);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(primaryRow).toBeVisible({ timeout: 30000 });
  await expect(row).toHaveCount(0);
  assert(!(await api('/api/gateway/workspaces')).items.some(item => item.gateway_id === fixture.gatewayA && item.workspace_id === registered.workspace_id));
  result.removedReload = true;

  result.phase = 'explicit-registration-keeps-session';
  binding = await chooseDirectory('当前电脑', fixture.workspaceRoot);
  const restored = await submitRegistration(binding);
  assert.equal(restored.status(), 200, await restored.text());
  await expect(directories).toBeHidden({ timeout: 30000 });
  assert.equal((await api('/api/v1/sessions/' + session.session_id, { workspaceId: registered.workspace_id })).session_id, session.session_id);
  result.sessionPreserved = true;
  assert.deepEqual((await api('/api/gateway/workspaces')).active_workspace, { gateway_id: fixture.gatewayA, workspace_id: fixture.workspaceId });
  await showDetails(fixture.gatewayA, registered.workspace_id);
  await page.screenshot({ path: path.join(artifacts, 'workspace-details.png') });
  await closeDetails();
  assert.deepEqual(result.pageErrors, []);
  assert.deepEqual(result.unexpectedCalls, []);
  result.phase = 'completed';
} catch (error) { failure = error; result.error = error.stack ?? String(error); }
finally {
  await Promise.allSettled([...pending]);
  if (page && failure) { try { await page.screenshot({ path: path.join(artifacts, 'failure.png') }); } catch (error) { cleanupErrors.push(error.stack); } }
  try { await context?.close(); } catch (error) { cleanupErrors.push(error.stack); }
  try { await browser?.close(); } catch (error) { cleanupErrors.push(error.stack); }
  if (cleanupErrors.length) result.cleanupErrors = cleanupErrors;
  await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2) + '\n');
  if (failure || cleanupErrors.length) throw new AggregateError([...(failure ? [failure] : []), ...cleanupErrors], '工作区详情验收失败');
}
