import { copyFile, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const baseUrl = process.env.BACKYARD_BROWSER_BASE_URL;
const resultPath = process.env.BACKYARD_BROWSER_RESULT_PATH;
const screenshotPath = process.env.BACKYARD_BROWSER_SCREENSHOT_PATH;
const seededOwner = JSON.parse(process.env.BACKYARD_BROWSER_SEEDED_OWNER);
if (!baseUrl || !resultPath || !screenshotPath) throw new Error('Thread 身份验收缺少运行参数');
const scope = TestRunContext.fromTestFile('tests/integration/clients/web/test_thread_editor_identity.py');
const result = { classification: 'Integration', phase: 'prepare', pageErrors: [], initialization: [],
  boundary: '真实 Gateway、完整工作台与托管后端；在产品保存的展示状态加入三条损坏记录，歧义场景将登记列表复制一条；会话、草稿和其余响应保持真实' };
let page;
let failure;

async function api(path, init = {}) {
  return page.evaluate(async ({ path, init }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...init, headers: { 'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json', ...init.headers } });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify({ status: response.status, body }));
    return body;
  }, { path, init });
}
async function waitForWorkspaceReady() {
  await expect.poll(async () => {
    const envelope = await page.evaluate(async () => {
      const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
      const response = await fetch('/api/v1/workspace', { headers: { 'X-Local-Token': credential.data.token } });
      return { status: response.status, body: await response.json() };
    });
    return envelope.status === 503 && envelope.body.detail?.code === 'workspace_starting' ? false : envelope.status;
  }, { timeout: 60_000 }).toBe(200);
}
async function command(id, ...args) {
  return page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
}
async function open(uri) { await command('_workbench.open', uri, [undefined, { pinned: true }]); }
async function makeComposerUsable(composer, draft) {
  await expect(composer).toBeVisible();
  await expect(composer).toBeEnabled();
  await composer.fill(draft);
  await expect(composer).toHaveValue(draft);
  await composer.fill('');
}
async function measureBootstrapWarmReads(owner) {
  const samples = await page.evaluate(async ({ sessionId, threadId, workspaceId, gatewayId }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const rows = [];
    for (let index = 0; index < 21; index++) {
      const started = performance.now();
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(sessionId)}/bootstrap?thread_id=${encodeURIComponent(threadId)}`, {
        headers: { 'X-Local-Token': credential.data.token, 'X-Backyard-Workspace-Id': workspaceId,
          'X-Backyard-Target-Gateway-Id': gatewayId },
      });
      const text = await response.text();
      const elapsedMs = performance.now() - started;
      const envelope = JSON.parse(text);
      if (!response.ok || envelope.request_id !== response.headers.get('X-Request-ID')) {
        throw new Error(`bootstrap ${index + 1} HTTP ${response.status}: ${text}`);
      }
      rows.push({ index, elapsedMs, bytes: new TextEncoder().encode(text).length,
        requestId: envelope.request_id, status: response.status });
    }
    return rows;
  }, owner);
  const warm = samples.slice(1).map(sample => sample.elapsedMs).sort((a, b) => a - b);
  const summary = { first: samples[0], warmCount: warm.length,
    warmP50Ms: warm[Math.floor((warm.length - 1) * 0.5)],
    warmP95Ms: warm[Math.ceil(warm.length * 0.95) - 1], warmMaxMs: warm.at(-1), samples };
  expect(samples[0].elapsedMs).toBeLessThanOrEqual(3000);
  expect(warm.length).toBe(20);
  expect(new Set(samples.map(sample => sample.requestId)).size).toBe(samples.length);
  expect(samples.every(sample => sample.status === 200 && sample.bytes <= 512 * 1024)).toBe(true);
  expect(summary.warmP95Ms).toBeLessThanOrEqual(500);
  expect(summary.warmMaxMs).toBeLessThanOrEqual(1500);
  return summary;
}

/** 仅损坏产品已保存的展示记录；会话、草稿和组布局先经真实入口生成。 */
async function verifyUnavailableRecovery(context, baseUrl, owner, threadSelector) {
  const future = { version: 3, title: '未知版本恢复记录', target: { ...owner, sessionId: 'future-must-not-be-requested' } };
  const missing = { version: 2, title: '缺失归属恢复记录', target: { sessionId: 'missing-must-not-be-requested' } };
  const malformed = '{"version":2,';
  const faults = [JSON.stringify(future), JSON.stringify(missing), malformed];
  const helper = await context.newPage();
  await helper.goto(`${baseUrl}/api/gateway/health`, { waitUntil: 'domcontentloaded' });
  const storage = async insert => helper.evaluate(async ({ insert, faults }) => {
    const read = request => new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
    });
    const rows = [];
    for (const { name } of await indexedDB.databases()) {
      if (!name?.startsWith('vscode-web-state-db-')) continue;
      const db = await read(indexedDB.open(name));
      try {
        const store = db.transaction('ItemTable').objectStore('ItemTable');
        const [keys, values] = await Promise.all([read(store.getAllKeys()), read(store.getAll())]);
        keys.forEach((key, index) => {
          if (key === 'memento/workbench.parts.editor') rows.push({ database: name, key, value: values[index] });
        });
      } finally { db.close(); }
    }
    if (rows.length !== 1) throw new Error(`恢复测试必须取得唯一原编辑器状态，实际 ${rows.length}`);
    const row = rows[0], state = JSON.parse(row.value), groups = [];
    const visit = node => {
      if (!node || typeof node !== 'object') return;
      if (Array.isArray(node.editors) && node.editors.some(editor => editor.id === 'backyard.editor.thread')) groups.push(node);
      for (const value of Object.values(node)) if (value && typeof value === 'object') visit(value);
    };
    visit(state);
    if (groups.length !== 2) throw new Error(`原产品分屏状态未保存，实际 ${groups.length}`);
    if (insert) {
      const group = groups[0];
      for (const value of faults) {
        group.mru.push(group.editors.length);
        group.editors.push({ id: 'backyard.editor.thread', value });
      }
      const db = await read(indexedDB.open(row.database));
      try {
        await new Promise((resolve, reject) => {
          const tx = db.transaction('ItemTable', 'readwrite');
          tx.objectStore('ItemTable').put(JSON.stringify(state), row.key);
          tx.oncomplete = () => resolve(); tx.onerror = () => reject(tx.error); tx.onabort = () => reject(tx.error);
        });
      } finally { db.close(); }
    }
    return { database: row.database, key: row.key,
      records: groups.flatMap(group => group.editors.filter(editor => editor.id === 'backyard.editor.thread').map(editor => editor.value)) };
  }, { insert, faults });
  const attach = current => current.on('pageerror', error => result.pageErrors.push(String(error)));
  const rejectedReads = [];
  const watch = current => current.on('request', request => {
    if (/future-must-not-be-requested|missing-must-not-be-requested/.test(request.url())) rejectedReads.push(request.url());
  });
  const baselineTabs = await page.locator('.tabs-container .tab').count();
  result.recoveryBaselineTabs = baselineTabs;
  const select = async label => {
    await command('workbench.action.quickOpen', `edt ${label}`);
    const quick = page.locator('.quick-input-widget');
    await quick.getByRole('option', { name: new RegExp(label) }).click();
    await expect(quick).toBeHidden();
  };
  await command('backyard.flushViewState');
  await page.close();
  result.injectedRecoveryState = await storage(true);
  for (let round = 0; round < 2; round++) {
    page = await context.newPage(); attach(page); watch(page);
    await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
    await expect(page.locator('.tabs-container .tab')).toHaveCount(baselineTabs + faults.length);
    await expect(page.locator(threadSelector).getByTestId('composer-input').first()).toHaveValue('刷新后保留的草稿');
    for (const [label, reason] of [
      ['未知版本恢复记录', '不支持的 Thread 编辑器恢复版本：3'],
      ['缺失归属恢复记录', 'Thread 编辑器恢复数据缺少来源标识'],
      ['无法恢复的 Thread', 'Thread 编辑器恢复 JSON 损坏'],
    ]) {
      await select(label);
      await expect(page.getByText(reason, { exact: false }).first()).toBeVisible();
    }
    await command('backyard.flushViewState');
    if (round === 0) {
      await page.close();
      const saved = await storage(false);
      const unavailable = saved.records.map(value => JSON.parse(value)).filter(value => Object.hasOwn(value, 'unavailable'));
      expect(unavailable.map(value => value.unavailable)).toEqual([future, missing, malformed]);
      result.preservedRecoveryState = saved;
    }
  }
  // 原生关闭只移除展示记录，不能删除原会话或其它组的草稿。
  for (const label of ['未知版本恢复记录', '缺失归属恢复记录', '无法恢复的 Thread']) {
    await select(label);
    await command('workbench.action.closeActiveEditor');
  }
  await expect(page.locator('.tabs-container .tab')).toHaveCount(baselineTabs);
  await expect(page.locator(threadSelector).getByTestId('composer-input').first()).toHaveValue('刷新后保留的草稿');
  expect((await api(`/api/v1/sessions/${owner.sessionId}`, { headers: {
    'X-Backyard-Workspace-Id': owner.workspaceId, 'X-Backyard-Target-Gateway-Id': owner.gatewayId,
  } })).data.session_id).toBe(owner.sessionId);
  expect(rejectedReads).toEqual([]);
  result.unavailableRecordsPreserved = true; result.removalPreservedSessionAndDraft = true;
  await helper.close();
}

try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  scope.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext();
  scope.addCleanup('BrowserContext', () => context.close());
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible();
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  result.phase = 'create-through-product-api';
  const health = await api('/api/gateway/health');
  const workspaces = await api('/api/gateway/workspaces');
  await waitForWorkspaceReady();
  const active = workspaces.data.active_workspace;
  expect(active.gateway_id).toBe(health.data.gateway_id);
  const headers = { 'X-Backyard-Workspace-Id': active.workspace_id, 'X-Backyard-Target-Gateway-Id': active.gateway_id };
  const workspace = await api('/api/v1/workspace', { headers });
  expect(workspace.data.workspace_id).toBe(seededOwner.workspaceId);
  expect(active.workspace_id).toBe(seededOwner.workspaceId);
  expect(active.gateway_id).toBe(seededOwner.gatewayId);
  result.initialization = [health, workspaces, workspace].map(body => ({ requestId: body.request_id }));
  const owner = { gatewayId: seededOwner.gatewayId, workspaceId: seededOwner.workspaceId,
    sessionId: seededOwner.sessionId, threadId: seededOwner.threadId };
  result.owner = owner;
  const uri = `backyard-thread://${owner.gatewayId}/${owner.workspaceId}/${owner.sessionId}/${owner.threadId}`;
  const threadSelector = `section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`;
  const tabs = page.locator(`.tabs-container .tab[data-resource-name="${owner.threadId}"]`);
  const thread = page.locator(threadSelector);
  result.phase = 'open-and-deduplicate';
  const recoveryRetries = [];
  const recoveryFailures = [];
  page.on('request', request => {
    if (request.method() === 'POST' && request.url().includes(`/threads/${owner.threadId}/recovery/retry`)) {
      recoveryRetries.push(request.url());
    }
  });
  page.on('response', async response => {
    if (response.url().includes(`/api/v1/sessions/${owner.sessionId}/bootstrap`) && response.status() === 503) {
      recoveryFailures.push({ status: response.status(), requestId: response.headers()['x-request-id'],
        body: await response.json() });
    }
  });
  const openStarted = performance.now();
  await open(uri);
  await thread.getByRole('button', { name: '会话状态', exact: true }).click();
  await expect(thread.getByText('Rollout', { exact: false }).last()).toBeVisible();
  await expect.poll(() => recoveryFailures.length).toBeGreaterThan(0);
  const realFailure = recoveryFailures.at(-1);
  expect(realFailure.body.detail.owner).toBe('thread_recovery');
  expect(realFailure.body.detail.code).toBe('thread_recovery_failed');
  expect(realFailure.body.detail.stage).toBe('prepare');
  expect(realFailure.body.request_id).toBe(realFailure.requestId);
  const primaryThreadPage = page;
  const peerContext = await browser.newContext();
  scope.addCleanup('第二独立 Workbench 上下文', () => peerContext.close());
  const peerPage = await peerContext.newPage();
  peerPage.on('pageerror', error => result.pageErrors.push(String(error)));
  const peerRecoveryFailures = [];
  peerPage.on('response', async response => {
    if (response.url().includes(`/api/v1/sessions/${owner.sessionId}/bootstrap`) && response.status() === 503) {
      peerRecoveryFailures.push({ status: response.status(), requestId: response.headers()['x-request-id'],
        body: await response.json() });
    }
  });
  const secondClientOpenStarted = performance.now();
  await peerPage.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(peerPage.locator('#workbench .monaco-workbench')).toBeVisible();
  await expect(peerPage.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  page = peerPage;
  await open(uri);
  await expect.poll(() => peerRecoveryFailures.length).toBeGreaterThan(0);
  expect(peerRecoveryFailures.at(-1).body.detail.code).toBe('thread_recovery_failed');
  expect(peerRecoveryFailures.at(-1).body.request_id).toBe(peerRecoveryFailures.at(-1).requestId);
  result.secondWorkbenchObservedSameRealFailure = true;
  page = primaryThreadPage;
  await copyFile(seededOwner.rolloutBackup.index, seededOwner.rolloutIndexPath);
  const retryStarted = performance.now();
  await thread.getByRole('button', { name: '重试同步', exact: true }).click();
  const composer = thread.getByTestId('composer-input');
  await makeComposerUsable(composer, '真实恢复后 Composer 可操作');
  await makeComposerUsable(peerPage.locator(threadSelector).getByTestId('composer-input'), '第二客户端恢复后 Composer 可操作');
  await expect.poll(() => recoveryRetries.length).toBe(1);
  await expect(thread.getByText(/恢复失败|对账未完成/, { exact: false })).toHaveCount(0);
  result.realBackendRecoveryFailure = { status: realFailure.status, requestId: realFailure.requestId,
    stage: realFailure.body.detail.stage, message: realFailure.body.detail.message, retryRequests: recoveryRetries.length };
  result.realRecoveryComposerAvailableMs = performance.now() - retryStarted;
  expect(result.realRecoveryComposerAvailableMs).toBeLessThanOrEqual(2000);
  result.secondClientComposerAvailableMs = performance.now() - retryStarted;
  expect(result.secondClientComposerAvailableMs).toBeLessThanOrEqual(2000);
  result.secondClientThreadAvailable = true;
  result.availableMs = performance.now() - openStarted;
  const peerSession = (await api('/api/v1/sessions', { method: 'POST', headers,
    body: JSON.stringify({ title: '同后端健康 Thread 暖读', agent_id: 'default' }) })).data;
  const peerThread = (await api(`/api/v1/sessions/${peerSession.session_id}/main-thread`, { headers })).data;
  const healthyOwner = { sessionId: peerSession.session_id, threadId: peerThread.thread_id,
    workspaceId: owner.workspaceId, gatewayId: owner.gatewayId };
  result.realRecoveryWarmReads = await measureBootstrapWarmReads(healthyOwner);
  const healthyUri = `backyard-thread://${owner.gatewayId}/${owner.workspaceId}/${healthyOwner.sessionId}/${healthyOwner.threadId}`;
  const healthyOpenStarted = performance.now();
  await open(healthyUri);
  const healthySelector = `section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${healthyOwner.sessionId}"][data-thread-id="${healthyOwner.threadId}"]`;
  await makeComposerUsable(page.locator(healthySelector).getByTestId('composer-input'), '健康 Thread Composer 可操作');
  result.healthyPeerAvailableMs = performance.now() - healthyOpenStarted;
  expect(result.healthyPeerAvailableMs).toBeLessThanOrEqual(2000);
  result.healthyPeerActualWorkbenchAvailable = true;
  const contrast = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--same-origin'],
    { cwd: scope.projectRoot, encoding: 'utf8', timeout: 60_000 });
  result.themeContrast = { exitCode: contrast.status, stdout: contrast.stdout, stderr: contrast.stderr, theme: 'Workbench 当前主题' };
  if (contrast.status !== 0) throw new Error(`Thread 工作台主题对比度检查失败: ${contrast.stderr || contrast.stdout}`);
  await open(uri);
  await expect(tabs).toHaveCount(1);
  // 同一资源再由真实导航打开，不能因入口或标题不同创建另一标签。
  await page.locator('.pane-header').filter({ has: page.locator('h3.title').filter({ hasText: /^会话$/ }) }).click({ button: 'right' });
  await page.getByRole('menuitem', { name: '刷新资源树', exact: true }).click();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('menuitem', { name: '刷新资源树', exact: true })).toBeHidden();
  await page.locator(`button[data-session-id="${owner.sessionId}"]`).dblclick();
  await expect(tabs).toHaveCount(1);
  result.stableOpenDeduplicated = true;

  result.phase = 'split-close-reopen-reload';
  await thread.getByTestId('composer-input').fill('刷新后保留的草稿');
  await thread.getByRole('button', { name: '切换会话资源', exact: true }).click();
  await command('workbench.action.splitEditorRight');
  await expect(tabs).toHaveCount(2);
  const groups = page.locator('.editor-group-container');
  await groups.nth(1).locator(threadSelector).getByRole('button', { name: '切换会话资源', exact: true }).click();
  await expect(groups.nth(0).locator(threadSelector).getByRole('button', { name: '切换会话资源', exact: true })).toHaveAttribute('aria-expanded', 'true');
  await command('workbench.action.closeActiveEditor');
  await command('workbench.action.reopenClosedEditor');
  // 原版移除空组；当前组已有同一资源时，重开历史不会制造重复标签。
  await expect(tabs).toHaveCount(1);
  await command('workbench.action.splitEditorRight');
  await expect(tabs).toHaveCount(2);
  await groups.nth(1).locator(threadSelector).getByRole('button', { name: '切换会话资源', exact: true }).click();
  await command('backyard.flushViewState');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(tabs).toHaveCount(2);
  for (const group of [groups.nth(0), groups.nth(1)]) {
    await expect(group.locator(threadSelector).getByTestId('composer-input')).toHaveValue('刷新后保留的草稿');
  }
  await expect(groups.nth(0).locator(threadSelector).getByRole('button', { name: '切换会话资源', exact: true })).toHaveAttribute('aria-expanded', 'true');
  await expect(groups.nth(1).locator(threadSelector).getByRole('button', { name: '切换会话资源', exact: true })).toHaveAttribute('aria-expanded', 'false');
  result.splitAndReloadPreserved = true;

  result.phase = 'preserve-unavailable-records-with-valid-group';
  await verifyUnavailableRecovery(context, baseUrl, owner, threadSelector);

  result.phase = 'reject-unknown-gateway';
  const rejectedSession = 'ses_00000000000070008000000000000001';
  const reads = [];
  const observe = request => {
    if (new URL(request.url()).pathname.startsWith(`/api/v1/sessions/${rejectedSession}`)) reads.push(request.url());
  };
  page.on('request', observe);
  await open(`backyard-thread://gateway-unknown/${owner.workspaceId}/${rejectedSession}/${owner.threadId}`);
  await expect(page.getByText('目标 Gateway／UUID 缺少唯一已登记工作区', { exact: true }).first()).toBeVisible();
  expect(reads).toEqual([]);
  result.unknownGatewayRejected = true;
  await command('workbench.action.closeActiveEditor');

  result.phase = 'reject-ambiguous-registry';
  const primaryAfterUnknown = page;
  const ambiguityContext = await browser.newContext();
  scope.addCleanup('歧义工作区的独立 Workbench 上下文', () => ambiguityContext.close());
  page = await ambiguityContext.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  page.on('request', observe);
  const duplicate = async route => {
    const response = await route.fetch();
    const body = await response.json();
    const source = body.data.items.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    expect(source).toBeDefined();
    body.data.items.push({ ...source });
    await route.fulfill({ response, json: body });
  };
  const registryUrl = url => url.pathname === '/api/gateway/workspaces';
  await page.route(registryUrl, duplicate);
  try {
    await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
    await expect(page.getByText('目标 Gateway／UUID 缺少唯一已登记工作区', { exact: true }).first()).toBeVisible({ timeout: 30_000 });
    expect(reads).toEqual([]);
    result.ambiguousRouteRejected = true;
  } finally {
    await page.unrouteAll({ behavior: 'wait' });
    page.off('request', observe);
    await page.close();
    page = primaryAfterUnknown;
  }
  const restoredComposer = page.locator(threadSelector).getByTestId('composer-input').filter({ visible: true });
  await expect(restoredComposer).toHaveCount(1);
  await expect(restoredComposer).toHaveValue('刷新后保留的草稿');
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) { failure = error; result.failure = String(error.stack ?? error); }
finally {
  const errors = failure ? [failure] : [];
  if (failure && page) { try { await page.screenshot({ path: screenshotPath, fullPage: true }); } catch (error) { errors.push(error); } }
  try { await writeFile(resultPath, JSON.stringify(result, null, 2) + '\n'); } catch (error) { errors.push(error); }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, 'Thread 稳定身份验收失败');
}
