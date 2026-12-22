import { observeRealtime } from "../../../support/workbench/realtime.mjs";
import { randomUUID } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const baseUrl = process.env.BACKYARD_BROWSER_BASE_URL;
const resultPath = process.env.BACKYARD_BROWSER_RESULT_PATH;
if (!baseUrl || !resultPath) throw new Error('目录推送验收缺少参数');
const scope = TestRunContext.fromTestFile('tests/integration/clients/web/test_session_catalog_push.py');
const result = { phase: 'prepare', pageErrors: [], initialization: [], idleNavigationGets: [], retiredUserRequests: [],
  boundary: '真实 Gateway、托管后端和正式 Workbench；目录操作经产品HTTP入队，无响应替身；断线补齐由观察流和runtime定向测试验证' };
let page;
let failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  scope.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext();
  scope.addCleanup('BrowserContext', () => context.close());
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  const catalogGets = [];
  const initiatorReads = [];
  const observerReads = [];
  function collectCatalogReads(browserPage, reads) {
    browserPage.on('request', request => {
      const url = new URL(request.url());
      if (request.method() === 'GET'
        && /\/session-catalog\/(?:navigation-events|snapshot|export|children|breadcrumb\/[^/]+)$/.test(url.pathname)) {
        reads.push(url.pathname + url.search);
      }
    });
  }
  collectCatalogReads(page, initiatorReads);
  const subscriptions = [];
  observeRealtime(page, { subscribe(request) {
    if (new URL(request.url).pathname === '/api/v1/session-catalog/snapshot/events') subscriptions.push(request);
  } });
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/gateway/users')) result.retiredUserRequests.push({ method: request.method(), path });
    if (request.method() === 'GET' && /\/session-catalog\/(navigation-events|snapshot)$/.test(path)) catalogGets.push(path);
  });
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const cookie = (await context.cookies()).find(item => item.name === 'backyard_local_token');
  expect(cookie).toBeDefined();
  expect(cookie.httpOnly).toBe(true);
  expect(cookie.sameSite).toBe('Strict');
  expect(cookie.path).toBe('/api/gateway');
  result.localCredentialCookie = { httpOnly: cookie.httpOnly, sameSite: cookie.sameSite, path: cookie.path };
  const credential = await page.evaluate(async () => {
    const response = await fetch('/api/gateway/auth/local-credential');
    if (!response.ok) throw new Error(`本机凭据读取失败：${response.status}`);
    return response.json();
  });
  const headers = { 'X-Local-Token': credential.data.token };
  async function api(path, options = {}) {
    const response = await context.request.fetch(`${baseUrl}${path}`, { ...options, headers });
    const body = await response.json();
    expect(response.ok(), JSON.stringify(body)).toBe(true);
    expect(body.request_id).toBe(response.headers()['x-request-id']);
    return body;
  }
  const health = await api('/api/gateway/health');
  const workspaces = await api('/api/gateway/workspaces');
  const target = workspaces.data.active_workspace;
  expect(target.gateway_id).toBe(health.data.gateway_id);
  headers['X-Backyard-Target-Gateway-Id'] = target.gateway_id;
  headers['X-Backyard-Workspace-Id'] = target.workspace_id;
  const workspace = await api('/api/v1/workspace');
  expect(workspace.data.workspace_id).toBe(target.workspace_id);
  result.initialization = [health, workspaces, workspace].map(body => body.request_id);
  const workspaceRow = page.getByTestId(`workspace-node-${JSON.stringify([target.gateway_id, target.workspace_id])}`);
  await expect(workspaceRow).toBeVisible();
  const toggle = workspaceRow.locator('.session-resource-expand-toggle');
  if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
  await expect.poll(() => subscriptions.length > 0).toBe(true);
  // 先等待初读完成，再跨越原先每秒轮询的多个周期。
  await page.waitForTimeout(500);
  result.phase = 'idle';
  const idleStart = catalogGets.length;
  await page.waitForTimeout(21_000);
  result.idleNavigationGets = catalogGets.slice(idleStart);
  expect(result.idleNavigationGets).toEqual([]);
  expect(result.retiredUserRequests).toEqual([]);
  result.phase = 'native-image';
  const upload = await context.request.post(`${baseUrl}/api/gateway/ui-assets`, { headers,
    multipart: { file: { name: 'credential-check.png', mimeType: 'image/png',
      buffer: await page.screenshot({ clip: { x: 0, y: 0, width: 2, height: 2 } }) } } });
  expect(upload.status(), await upload.text()).toBe(200);
  const asset = (await upload.json()).data;
  const loaded = await page.evaluate(url => new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image.naturalWidth);
    image.onerror = () => reject(new Error('同源本机凭据未能加载图片'));
    image.src = url;
  }), asset.url);
  expect(loaded).toBe(2);
  const invalid = await context.request.get(`${baseUrl}${asset.url}`, {
    headers: { 'X-Local-Token': 'invalid', 'Sec-Fetch-Site': 'same-origin' } });
  expect(invalid.status()).toBe(401);
  const crossSite = await context.request.get(`${baseUrl}${asset.url}`, { headers: { 'Sec-Fetch-Site': 'cross-site' } });
  expect(crossSite.status()).toBe(403);
  await api(asset.url, { method: 'DELETE' });
  result.nativeImage = { loadedWidth: loaded, invalidCredentialStatus: invalid.status(), crossSiteStatus: crossSite.status() };
  async function enqueueCatalogMutation(intent) {
    const snapshot = (await api('/api/v1/session-catalog/snapshot')).data;
    const accepted = await api('/api/v1/session-catalog/operations:enqueue', { method: 'POST', data: { intents: [{
      client_operation_id: `op_${randomUUID().replaceAll('-', '')}`, client_sequence: 1,
      base_catalog_revision: snapshot.catalog_revision, ...intent,
    }] } });
    expect(accepted.data.accepted_count).toBe(1);
    return accepted.data.receipts[0];
  }
  result.phase = 'online-commit';
  await enqueueCatalogMutation({ kind: 'create_folder', name: '在线推送验收目录' });
  await expect(page.getByText('在线推送验收目录', { exact: true })).toBeVisible();
  result.onlineUpdateVisible = true;
  result.phase = 'create-session-with-open-branch';
  const catalogNodePrefix = `catalog-node-${JSON.stringify([target.gateway_id, target.workspace_id])}-`;
  const folderRow = page.locator('.session-resource-row').filter({ hasText: '在线推送验收目录' });
  const folderId = (await folderRow.getAttribute('data-testid')).slice(catalogNodePrefix.length);
  await api('/api/v1/sessions', { method: 'POST', data: {
    title: '目录内已有会话', folder_id: folderId,
  } });
  await folderRow.locator('.session-resource-expand-toggle').click();
  await expect(page.getByText('目录内已有会话', { exact: true })).toBeVisible();
  const observerContext = await browser.newContext();
  scope.addCleanup('观察端 BrowserContext', () => observerContext.close());
  const observer = await observerContext.newPage();
  observer.on('pageerror', error => result.pageErrors.push(String(error)));
  collectCatalogReads(observer, observerReads);
  let observerReady = false;
  const archiveEvents = [];
  let observerCatalogSubscriptions = 0;
  observeRealtime(observer, { data(_request, frame) {
    if (frame.event === 'session_navigation') {
      observerReady = true;
      archiveEvents.push(frame.data);
    }
  }, subscribe(request) {
    if (new URL(request.url).pathname === '/api/v1/session-catalog/snapshot/events') observerCatalogSubscriptions++;
  } });
  await observer.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  const observedFolder = observer.getByTestId(`${catalogNodePrefix}${folderId}`);
  await expect(observedFolder).toBeVisible({ timeout: 30_000 });
  await observedFolder.locator('.session-resource-expand-toggle').click();
  await expect(observer.getByText('目录内已有会话', { exact: true })).toBeVisible();
  await expect.poll(() => observerReady).toBe(true);
  const initiatorStart = initiatorReads.length;
  const observerStart = observerReads.length;
  await workspaceRow.hover();
  const created = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === '/api/v1/sessions');
  await workspaceRow.locator('.session-resource-create').click();
  const createdResponse = await created;
  expect(createdResponse.ok()).toBe(true);
  const { data: { session_id: sessionId } } = await createdResponse.json();
  const sessionRow = page.getByTestId(`${catalogNodePrefix}${sessionId}`);
  await expect(sessionRow).toHaveClass(/current-session/);
  await expect(observer.getByTestId(`${catalogNodePrefix}${sessionId}`)).toBeVisible();
  // 非根目录同样使用权威插入位置；非 ASCII 名称按服务端排序。
  const nestedSession = await api('/api/v1/sessions', { method: 'POST', data: {
    title: 'Alpha', folder_id: folderId,
  } });
  for (const browserPage of [page, observer]) {
    const inserted = browserPage.getByTestId(`${catalogNodePrefix}${nestedSession.data.session_id}`);
    await expect(inserted).toBeVisible();
    const visible = await browserPage.locator('.session-resource-row').allTextContents();
    expect(visible.findIndex(row => row.includes('Alpha')))
      .toBeLessThan(visible.findIndex(row => row.includes('目录内已有会话')));
  }
  result.creationReads = {
    initiator: initiatorReads.slice(initiatorStart),
    observer: observerReads.slice(observerStart),
  };
  expect(result.creationReads.observer).toEqual([]);
  // 发起端会打开新会话，首次定位允许读取 breadcrumb。
  expect(result.creationReads.initiator.filter(path => !path.includes('/breadcrumb'))).toEqual([]);
  result.phase = 'folder-rename-and-session-move';
  const mutationStart = [initiatorReads.length, observerReads.length];
  const secondFolder = await enqueueCatalogMutation({ kind: 'create_folder', name: '第二个推送验收目录' });
  const secondFolderTestId = `${catalogNodePrefix}${secondFolder.created_node_id}`;
  await expect(page.getByTestId(secondFolderTestId)).toHaveText('第二个推送验收目录');
  await expect(observer.getByTestId(secondFolderTestId)).toHaveText('第二个推送验收目录');
  const folder = (await api(`/api/v1/session-catalog/breadcrumb/${secondFolder.created_node_id}`)).data.items.at(-1);
  await enqueueCatalogMutation({ kind: 'rename_node', target_node_id: folder.node_id, expected_revision: folder.node_revision,
    name: '已改名的推送验收目录' });
  for (const browserPage of [page, observer]) {
    await expect(browserPage.getByTestId(secondFolderTestId)).toHaveText('已改名的推送验收目录');
  }
  const nested = (await api(`/api/v1/session-catalog/breadcrumb/${nestedSession.data.session_id}`)).data.items.at(-1);
  await enqueueCatalogMutation({ kind: 'move_node', target_node_id: nested.node_id, expected_revision: nested.node_revision, parent_node_id: null });
  for (const browserPage of [page, observer]) {
    const moved = browserPage.getByTestId(`${catalogNodePrefix}${nested.node_id}`);
    // 根项在父文件夹及其剩余子项之后。
    await expect.poll(async () => (await browserPage.locator('.session-resource-row').allTextContents()).findIndex(row => row.includes('Alpha'))
      > (await browserPage.locator('.session-resource-row').allTextContents()).findIndex(row => row.includes('已改名的推送验收目录'))).toBe(true);
    await expect(moved).toBeVisible();
  }
  result.mutationReads = { initiator: initiatorReads.slice(mutationStart[0]), observer: observerReads.slice(mutationStart[1]) };
  expect(result.mutationReads).toEqual({ initiator: [], observer: [] });
  await expect(page.locator('.session-resource-issue')).toHaveCount(0);
  result.phase = 'archive-observation';
  const archiveReads = [];
  observer.on('request', request => {
    if (request.method() === 'GET' && new URL(request.url()).pathname === '/api/v1/session-catalog/archived') {
      archiveReads.push(request.url());
    }
  });
  await observer.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.archivedSessions.focus'));
  await expect(observer.getByText('没有归档会话', { exact: true })).toBeVisible();
  const archiveStart = archiveReads.length;
  const activeSession = await api('/api/v1/sessions', { method: 'POST', data: { title: '不会刷新归档的会话' } });
  await expect(page.getByTestId(`${catalogNodePrefix}${activeSession.data.session_id}`)).toBeVisible();
  await expect.poll(() => archiveEvents.some(event => event?.session_insertion?.node?.node_id === activeSession.data.session_id)).toBe(true);
  await expect(observer.getByText('没有归档会话', { exact: true })).toBeVisible();
  result.unrelatedArchiveReads = archiveReads.length - archiveStart;
  expect(result.unrelatedArchiveReads).toBe(0);
  expect(observerCatalogSubscriptions).toBe(1);

  result.phase = 'background-tab-catalog';
  const parentTitle = await sessionRow.locator('.session-resource-label').textContent();
  const parentTab = page.getByRole('tab', { name: parentTitle, exact: true });
  const parentLabel = parentTab.locator('.tab-label');
  await expect(parentLabel).toHaveClass(/\bcodicon-comment\b/);
  await page.getByTestId(`${catalogNodePrefix}${activeSession.data.session_id}`).locator('.session-resource-main-action').dblclick();
  await expect(parentTab).toHaveAttribute('aria-selected', 'false');
  const command = id => page.evaluate(commandId => globalThis.workbench.commands.executeCommand(commandId), id);
  await command('workbench.action.toggleSidebarVisibility');
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeHidden();
  const childBeforeMove = (await api(`/api/v1/session-catalog/breadcrumb/${nested.node_id}`)).data.items.at(-1);
  await enqueueCatalogMutation({ kind: 'move_node', target_node_id: childBeforeMove.node_id,
    expected_revision: childBeforeMove.node_revision, parent_node_id: sessionId });
  await expect(parentLabel).toHaveClass(/\bcodicon-comment-discussion\b/);
  await parentTab.click();
  await expect(page.locator('.native-thread-picker .codicon-comment-discussion')).toBeVisible();
  const childAfterMove = (await api(`/api/v1/session-catalog/breadcrumb/${nested.node_id}`)).data.items.at(-1);
  await enqueueCatalogMutation({ kind: 'move_node', target_node_id: childAfterMove.node_id,
    expected_revision: childAfterMove.node_revision, parent_node_id: null });
  await expect(parentLabel).not.toHaveClass(/\bcodicon-comment-discussion\b/);
  await expect(page.locator('.native-thread-picker .codicon-comment')).toBeVisible();
  result.createdSessionVisible = true;
  result.subscriptions = subscriptions;
  expect(result.retiredUserRequests).toEqual([]);
  result.phase = 'complete';
} catch (error) {
  failure = error;
  result.error = String(error?.stack ?? error);
} finally {
  const errors = [];
  if (failure && page) {
    try { await page.screenshot({ path: resultPath.replace(/\.json$/, '.png'), fullPage: true }); }
    catch (error) { errors.push(error); }
  }
  try { await writeFile(resultPath, JSON.stringify(result, null, 2)); } catch (error) { errors.push(error); }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (failure || errors.length) throw new AggregateError([...(failure ? [failure] : []), ...errors], '目录推送验收失败');
}
