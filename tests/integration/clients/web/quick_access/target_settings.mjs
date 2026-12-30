// Integration：正式 Workbench／真实 Gateway 和来源 writer，通过 Agent 表单保存默认 Agent。
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const required = name => {
  const value = process.env[name];
  if (!value) throw new Error(`目标设置验收缺少 ${name}`);
  return value;
};
const output = required('BACKYARD_BROWSER_RESULT_PATH');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_target_settings.py');
const sourceKey = 'workspace_root_mutable_override', sourcePath = `/api/v1/config/sources/${sourceKey}`;
const result = { classification: 'Integration', phase: 'prepare', pageErrors: [], requests: [], pluginQueries: [], receipts: [], apiReceipts: [], forbiddenWrites: [],
  boundary: '真实 Gateway／Backend、默认 Agent 命令、Agent 表单、来源 CAS writer 与 pending API；模型回放仅供启动且要求零调用' };
const responseReads = [], responseErrors = [];
const checkpoint = async phase => { result.phase = phase; await writeFile(output, JSON.stringify(result, null, 2) + '\n'); };
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('target-settings-browser', () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1800, height: 1100 } });
  run.addCleanup('target-settings-context', () => context.close());
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  context.on('request', request => {
    const url = new URL(request.url()), headers = request.headers();
    const item = { phase: result.phase, path: url.pathname, method: request.method(), params: Object.fromEntries(url.searchParams),
      owner: { gateway_id: headers['x-backyard-target-gateway-id'], workspace_id: headers['x-backyard-workspace-id'] },
      body: request.postData() ? JSON.parse(request.postData()) : undefined };
    if (url.pathname.startsWith('/api/v1/config/')) result.requests.push(item);
    if (url.pathname.endsWith('/configuration-schemas/fields')) result.pluginQueries.push(item);
    if (request.method() !== 'GET' && /\/(messages|jobs)(\/|$)/.test(url.pathname)) result.forbiddenWrites.push(item);
  });
  context.on('requestfinished', request => {
    if (!new URL(request.url()).pathname.startsWith('/api/v1/config/')) return;
    const phase = result.phase;
    responseReads.push((async () => {
      const response = await request.response(), body = await response.json();
      result.receipts.push({ phase, path: new URL(request.url()).pathname, method: request.method(), status: response.status(),
        header: response.headers()['x-request-id'], request_id: body.request_id, data: body.data });
    })().catch(error => responseErrors.push(String(error))));
  });
  await page.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const api = async (path, owner, method = 'GET', data) => {
    const receipt = await page.evaluate(async ({ path, owner, method, data }) => {
      const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
      const response = await fetch(path, { method, body: data === undefined ? undefined : JSON.stringify(data), headers: {
        'X-Local-Token': credential.data.token, 'Content-Type': 'application/json',
        ...(owner ? { 'X-Backyard-Workspace-Id': owner.workspace_id, 'X-Backyard-Target-Gateway-Id': owner.gateway_id } : {}),
      } });
      return { path, method, status: response.status, header: response.headers.get('X-Request-ID'), body: await response.json() };
    }, { path, owner, method, data });
    result.apiReceipts.push({ phase: result.phase, ...receipt });
    expect(receipt.status, JSON.stringify(receipt)).toBe(200);
    expect(receipt.body.request_id).toBeTruthy(); expect(receipt.body.request_id).toBe(receipt.header);
    return receipt.body.data;
  };
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const health = await api('/api/gateway/health'), initial = await api('/api/gateway/workspaces');
  const ownerA = initial.active_workspace, metadata = await api('/api/v1/workspace');
  const ownerAIdentity = { gateway_id: ownerA.gateway_id, workspace_id: ownerA.workspace_id };
  expect(ownerA.gateway_id).toBe(health.gateway_id); expect(metadata.workspace_id).toBe(ownerA.workspace_id);
  await api('/api/gateway/managed-workspaces', undefined, 'POST', { root_path: required('BACKYARD_SETTINGS_OTHER_WORKSPACE'), name: 'Target Settings B' });
  const registered = await api('/api/gateway/workspaces?check_health=false');
  const b = registered.items.find(item => item.name === 'Target Settings B');
  expect(b?.status).toBe('ready');
  const ownerB = { gateway_id: b.gateway_id, workspace_id: b.workspace_id };
  result.owners = { a: ownerA, b: ownerB };
  await api(`/api/gateway/workspaces/${ownerA.workspace_id}/activate`, ownerA, 'POST', {});

  await checkpoint('prepare-source');
  const before = await api(sourcePath, ownerA);
  const preparation = { ...ownerA, source_key: sourceKey, jsonc: `// 原来源注释：经来源 API 保存\n${before.jsonc}`,
    base_file_digest: before.file_digest, base_layer_revision: before.layer_revision, base_layer_digest: before.layer_digest,
    expected_active_revision: before.active_revision, expected_active_digest: before.active_digest, idempotency_key: crypto.randomUUID() };
  await api(`${sourcePath}/preflight`, ownerA, 'POST', preparation);
  result.before = await api(sourcePath, ownerA, 'PUT', preparation);
  expect(result.before.effective.agents.reviewer).toBeTruthy();

  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  let quick = page.locator('.quick-input-widget');
  let form = page.locator('.configuration-entities[data-definition-kind="agents"]');
  const modal = page.locator('.monaco-dialog-box[role="dialog"]');
  const choose = async text => {
    const row = quick.locator('.monaco-list-row').filter({ hasText: text });
    await expect(row).toHaveCount(1); await row.click();
  };
  const startCommand = async () => {
    await command('workbench.action.showCommands');
    await quick.locator('input').first().fill('>编辑目标工作区默认 Agent 来源');
    await choose('编辑目标工作区默认 Agent 来源');
    await expect(quick).toContainText('选择业务配置目标');
  };
  const openAgentSource = async source => {
    await startCommand();
    await choose(ownerA.workspace_id);
    await expect(quick).toContainText('选择默认 Agent 配置来源');
    await choose(source);
    await expect(form).toBeVisible();
    await expect(form).toContainText(source);
  };
  const startStatusCommand = async location => page.evaluate(location => {
    globalThis.targetSettingsStatusRun = { state: 'running' };
    globalThis.workbench.commands.executeCommand('backyard.settings.defaultAgentSource', location).then(
      () => { globalThis.targetSettingsStatusRun.state = 'complete'; },
      error => { globalThis.targetSettingsStatusRun = { state: 'error', error: String(error) }; });
  }, location);
  const closeStatusCommand = async () => {
    await page.keyboard.press('Escape'); await expect(quick).toBeHidden();
    await expect.poll(() => page.evaluate(() => globalThis.targetSettingsStatusRun)).toEqual({ state: 'complete' });
  };
  const phaseWrites = phase => result.requests.filter(item => item.phase === phase && item.method !== 'GET');

  await checkpoint('cancel-target');
  await startCommand();
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  expect(phaseWrites('cancel-target')).toEqual([]);
  result.cancelledTargetWithoutWrite = true;

  await checkpoint('cancel-source');
  await startCommand();
  await choose(ownerA.workspace_id);
  await expect(quick).toContainText('选择默认 Agent 配置来源');
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  expect(phaseWrites('cancel-source')).toEqual([]);
  result.cancelledSourceWithoutWrite = true;

  await checkpoint('open-agent-form');
  await openAgentSource(sourceKey);
  const sourceDefault = () => form.getByRole('button', { name: '配置中的默认 Agent', exact: true });
  await sourceDefault().click();
  await page.locator('.backyard-search-dropdown').getByText('Code Reviewer', { exact: true }).click();
  await expect(sourceDefault()).toHaveText('Code Reviewer');
  await expect(page.locator('.tabs-container .tab.active')).toHaveClass(/\bdirty\b/);
  expect(phaseWrites('open-agent-form')).toEqual([]);
  result.enteredAgentFormAndEditedDraft = true;

  await checkpoint('set');
  let unknownSave, blockedQueries = 0, allowReceiptQuery = false;
  const preflightReady = Promise.withResolvers(), resumeSave = Promise.withResolvers();
  const sourceRoute = async route => {
    const request = route.request(), url = new URL(request.url());
    if (url.pathname === `${sourcePath}/preflight` && request.method() === 'POST') {
      const response = await route.fetch();
      preflightReady.resolve(response.status());
      await resumeSave.promise;
      return route.fulfill({ response });
    }
    if (url.pathname !== sourcePath) return route.continue();
    if (request.method() === 'PUT') {
      const response = await route.fetch(), envelope = await response.json();
      expect(response.status()).toBe(200); expect(envelope.data.edit.source_saved).toBe(true);
      unknownSave = { status: response.status(), request_id: envelope.request_id, edit: envelope.data.edit, state: envelope.data.status };
      return route.abort('failed');
    }
    if (request.method() === 'GET' && url.searchParams.has('idempotency_key') && !allowReceiptQuery) {
      blockedQueries++;
      return route.abort('failed');
    }
    return route.continue();
  };
  await context.route('**/api/v1/config/sources/**', sourceRoute);
  const status = form.locator('.settings-save-status');
  const defaultsTop = () => form.locator('.configuration-agent-defaults').evaluate(node => node.getBoundingClientRect().top);
  const originalTop = await defaultsTop();
  await expect(status).toHaveText('未保存');
  const putRequest = page.waitForRequest(request => request.method() === 'PUT' && new URL(request.url()).pathname === sourcePath);
  await form.getByRole('button', { name: '保存来源', exact: true }).click();
  try {
    expect(await preflightReady.promise).toBe(200);
    await expect(status).toHaveText('保存中');
    await expect(form.getByRole('button', { name: '保存来源', exact: true })).toBeDisabled();
    expect(await defaultsTop()).toBe(originalTop);
    expect(phaseWrites('set').map(item => item.method)).toEqual(['POST']);
    await api(`/api/gateway/workspaces/${ownerB.workspace_id}/activate`, ownerB, 'POST', {});
  } finally { resumeSave.resolve(); }
  await putRequest;
  await expect(modal).toBeHidden();
  await expect.poll(() => blockedQueries).toBeGreaterThan(0);
  await expect(form.getByRole('button', { name: '查询原提交', exact: true })).toBeVisible();
  await expect(status).toHaveText('待确认');
  expect(await defaultsTop()).toBe(originalTop);
  expect(unknownSave?.edit.source_saved).toBe(true);
  expect(unknownSave?.edit.layer_imported).toBe(true);
  const setWrites = phaseWrites('set');
  expect(setWrites.map(item => item.method)).toEqual(['POST', 'PUT']);
  expect(setWrites[0].body).toEqual(setWrites[1].body);
  expect(setWrites.every(item => item.owner.gateway_id === ownerA.gateway_id && item.owner.workspace_id === ownerA.workspace_id)).toBe(true);
  const savedKey = setWrites[1].body.idempotency_key;
  expect(unknownSave.edit.idempotency_key).toBe(savedKey);

  await checkpoint('reopen-unconfirmed-save');
  await page.close();
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  quick = page.locator('.quick-input-widget');
  form = page.locator('.configuration-entities[data-definition-kind="agents"]');
  await page.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  await expect(page.locator('.native-session-navigation').getByText('Target Settings B', { exact: true })).toBeVisible();
  await openAgentSource(sourceKey);
  await expect(form.getByRole('button', { name: '查询原提交', exact: true })).toBeVisible();
  expect(phaseWrites('reopen-unconfirmed-save')).toEqual([]);

  allowReceiptQuery = true;
  const queryResponse = page.waitForResponse(response => response.request().method() === 'GET'
    && new URL(response.url()).pathname === sourcePath
    && new URL(response.url()).searchParams.get('idempotency_key') === savedKey);
  await form.getByRole('button', { name: '查询原提交', exact: true }).click();
  const queried = await queryResponse, queryEnvelope = await queried.json();
  expect(queried.status()).toBe(200);
  expect(queryEnvelope.request_id).toBe(queried.headers()['x-request-id']);
  expect(queryEnvelope.data.edit).toMatchObject({ idempotency_key: savedKey, source_saved: true, layer_imported: true });
  await expect(form.getByRole('button', { name: '查询原提交', exact: true })).toHaveCount(0);
  expect(phaseWrites('set').map(item => item.method)).toEqual(['POST', 'PUT']);
  await context.unroute('**/api/v1/config/sources/**', sourceRoute);
  result.unknownSaveResolvedByOriginalKey = savedKey;

  result.afterSet = await api(`${sourcePath}?${new URLSearchParams({ idempotency_key: savedKey })}`, ownerA);
  expect(result.afterSet.effective.default_agent).toBe('reviewer');
  expect(result.afterSet.source_effective.default_agent).toBe('reviewer');
  expect(result.afterSet.status).toMatchObject({ state: 'active', restart_required: false,
    applied_paths: ['/default_agent'], deferred_paths: [], candidate_ref: null });
  expect(result.afterSet.edit).toMatchObject({ source_saved: true, layer_imported: true, idempotency_key: savedKey });
  expect(result.afterSet.jsonc).toContain('"default_agent": "reviewer"');
  expect((await api('/api/gateway/workspaces?check_health=false')).active_workspace).toEqual(ownerB);
  result.savedToFrozenOwner = true;
  await checkpoint('applied-status');
  await startStatusCommand({ version: 2, ...ownerA, source_key: sourceKey, name: 'Target Settings A' });
  await expect(quick).toContainText(ownerA.workspace_id);
  await expect(quick.locator('.monaco-list-row').filter({ hasText: /重试原 pending 状态|丢弃原 pending 候选/ })).toHaveCount(0);
  await choose('查看默认 Agent 来源与配置状态');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: '运行中 default_agent' })).toContainText('"reviewer"');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: '应用结果' })).toContainText('applied=/default_agent');
  await page.keyboard.press('Escape');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: '刷新原来源' })).toHaveCount(1);
  await closeStatusCommand();
  expect(phaseWrites('applied-status')).toEqual([]);
  result.appliedStatusShown = true;

  await checkpoint('readonly');
  const sources = await api('/api/v1/config/sources', ownerA), inline = sources.sources.find(item => item.layer === 'inline');
  expect(inline?.source_key).toBeTruthy();
  await startCommand();
  await choose(ownerA.workspace_id);
  await expect(quick).toContainText('选择默认 Agent 配置来源');
  const sourceLabel = quick.locator('.monaco-list-row').filter({ hasText: 'workspace_inline.jsonc' });
  await expect(sourceLabel).toContainText(inline.source_key);
  await expect(sourceLabel).toHaveCount(1);
  await sourceLabel.click();
  await expect(form).toBeVisible();
  await expect(form).toContainText(inline.source_key);
  await expect(form.getByRole('button', { name: '保存来源', exact: true })).toBeDisabled();
  await expect(sourceDefault()).toBeDisabled();
  expect(phaseWrites('readonly')).toEqual([]);
  result.readonlyWithoutWrite = true;

  await checkpoint('slow-settings');
  const pluginRoute = '**/service-plugins/configuration-schemas/fields';
  const hold = Promise.withResolvers(), started = Promise.withResolvers(), ended = Promise.withResolvers();
  await page.route(pluginRoute, async route => {
    const body = route.request().postDataJSON();
    if (!body.workspace_id || body.query !== '关闭插件主题') return route.continue();
    const response = await route.fetch();
    started.resolve();
    await hold.promise;
    await route.fulfill({ response });
    ended.resolve();
  });
  const start = performance.now();
  await command('workbench.action.quickOpen', 'settings 关闭插件主题');
  await expect(quick).toContainText('关闭插件主题');
  result.localMatchMs = performance.now() - start;
  await started.promise;
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  hold.resolve();
  await ended.promise;
  await page.unroute(pluginRoute);
  await expect(quick).toBeHidden();
  await expect(form).toBeVisible();
  expect(phaseWrites('slow-settings')).toEqual([]);
  const called = result.pluginQueries.filter(item => item.phase === 'slow-settings');
  expect(called.map(item => item.body.workspace_id ?? 'gateway').sort()).toEqual([ownerA.workspace_id, 'gateway'].sort());
  expect(called.every(item => item.body.gateway_id === ownerA.gateway_id)).toBe(true);

  await checkpoint('partial-settings');
  const broken = [];
  await page.route(pluginRoute, async route => {
    const body = route.request().postDataJSON();
    if (body.query !== '/default_agent') return route.continue();
    broken.push(body.workspace_id ?? 'gateway');
    // 只中断真实响应的交付，字段来源和插件来源各自结算。
    await route.fetch();
    await route.abort('connectionreset');
  });
  await command('workbench.action.quickOpen', 'settings /default_agent');
  await expect(quick).toContainText('default_agent');
  await expect.poll(() => broken.length).toBe(2);
  await expect(quick).toContainText(/Failed to fetch|NetworkError|网络请求失败/);
  expect(broken.sort()).toEqual([ownerA.workspace_id, 'gateway'].sort());
  await page.keyboard.press('Escape');
  await page.unroute(pluginRoute);
  await expect(form).toBeVisible();
  expect(phaseWrites('partial-settings')).toEqual([]);

  await checkpoint('find-settings');
  await command('backyard.quickAccess.settings');
  const search = quick.locator('input').first();
  await expect(search).toHaveValue('settings ');
  const fullStart = performance.now();
  await search.fill('settings 模型看图');
  await expect(quick).toContainText('supports_vision', { timeout: 15_000 });
  await expect(quick).toContainText('模型看图');
  await expect.poll(() => result.pluginQueries.filter(item => item.phase === 'find-settings' && item.body.query === '模型看图').length).toBe(2);
  await expect(quick.locator('.monaco-progress-container.active')).toHaveCount(0);
  result.fullMatchMs = performance.now() - fullStart;
  await page.keyboard.press('Escape');
  await expect(form).toBeVisible();
  await command('workbench.action.quickOpen', '?');
  await choose('查找设置');
  await expect(search).toHaveValue('settings ');
  await search.fill('settings /default_agent');
  const row = quick.locator('.monaco-list-row').filter({ hasText: 'default_agent' }).filter({ hasText: '工作区专属设置' });
  await expect(row.first()).toBeVisible({ timeout: 15_000 });
  await row.first().click();
  await expect(quick).toBeHidden();
  await expect(page.locator('.editor-instance .monaco-editor.focused .view-lines')).toContainText('default_agent');
  const queries = result.requests.filter(item => item.phase === 'find-settings' && item.path.endsWith('/fields'));
  expect(queries.length).toBeGreaterThan(1);
  expect(queries.every(item => item.path === sourcePath + '/fields' && item.owner.workspace_id === ownerA.workspace_id)).toBe(true);
  expect(phaseWrites('find-settings')).toEqual([]);
  await Promise.all(responseReads);
  expect(responseErrors).toEqual([]);
  for (const receipt of result.receipts) {
    expect(receipt.status).toBe(200); expect(receipt.request_id).toBeTruthy(); expect(receipt.request_id).toBe(receipt.header);
    if (receipt.method === 'PUT' && receipt.phase === 'prepare-source') {
      expect(receipt.data.edit.source_saved).toBe(true); expect(receipt.data.edit.layer_imported).toBe(true);
    }
  }
  expect(result.forbiddenWrites).toEqual([]); expect(result.pageErrors).toEqual([]);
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
