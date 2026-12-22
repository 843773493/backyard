import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { fileSearchRequests, searchReceipt } from '../../../../support/workbench/search-observation.mjs';
import { writeUserSettings } from '../../../../support/workbench/settings.mjs';

const baseUrl = process.env.BACKYARD_BROWSER_BASE_URL;
const resultPath = process.env.BACKYARD_BROWSER_RESULT_PATH;
const screenshotPath = process.env.BACKYARD_BROWSER_SCREENSHOT_PATH;
const other = process.env.BACKYARD_COVERAGE_OTHER, stopped = process.env.BACKYARD_COVERAGE_STOPPED;
if (!baseUrl || !resultPath || !screenshotPath || !other || !stopped) throw new Error('模型覆盖验收缺少隔离目标或产物路径');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_file_model_coverage.py');
const result = { classification: 'Integration', phase: 'initialization', pageErrors: [], requests: [], responses: [] };
const wireOwner = target => ({ gateway_id: target.gatewayId, workspace_id: target.workspaceId });
const sameOwner = (left, right) => left.gateway_id === right.gateway_id && left.workspace_id === right.workspace_id;
const ownerHeaders = owner => ({ 'X-Backyard-Workspace-Id': owner.workspace_id, 'X-Backyard-Target-Gateway-Id': owner.gateway_id });
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  page = await browser.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  const observe = request => result.requests.push(...fileSearchRequests(request));
  page.on('request', observe);
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => { await globalThis.workbench.commands.executeCommand(id, ...args); }, { id, args });
  const api = (path, init = {}) => page.evaluate(async ({ path, init }) => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, { ...init, headers: { 'X-Local-Token': credential, 'Content-Type': 'application/json', ...init.headers } });
    const body = await response.json();
    if (body.request_id !== response.headers.get('X-Request-ID')) throw new Error('初始化或文件请求丢失 request_id');
    return { status: response.status, body };
  }, { path, init });
  await page.goto(new URL('/api/gateway/health', baseUrl).href);
  const initial = await api('/api/gateway/workspaces');
  expect(initial.status).toBe(200);
  const ownerA = initial.body.data.active_workspace;
  const registered = await api('/api/gateway/managed-workspaces', { method: 'POST', body: JSON.stringify({ root_path: other, name: 'Coverage B' }) });
  const stoppedTarget = await api('/api/gateway/managed-workspaces', { method: 'POST', body: JSON.stringify({ root_path: stopped, name: 'Coverage C' }) });
  expect(registered.status).toBe(200); expect(stoppedTarget.status).toBe(200);
  const targetB = registered.body.data.items.find(item => item.name === 'Coverage B');
  const targetC = stoppedTarget.body.data.items.find(item => item.name === 'Coverage C');
  const stop = await api(`/api/gateway/workspaces/${targetC.workspace_id}/runtime/stop`, { method: 'POST', headers: ownerHeaders(targetC) });
  expect(stop.status).toBe(200); expect(stop.body.data.status).toBe('stopped');
  const active = await api(`/api/gateway/workspaces/${ownerA.workspace_id}/activate`, { method: 'POST', headers: ownerHeaders(ownerA) });
  expect(active.status).toBe(200);
  expect(active.body.data.active_workspace).toEqual(ownerA);
  await page.goto(baseUrl);
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const health = await api('/api/gateway/health');
  const listing = await api('/api/gateway/workspaces');
  expect(health.status).toBe(200); expect(listing.status).toBe(200);
  const targetA = listing.body.data.items.find(target => sameOwner(target, ownerA));
  if (!targetA) throw new Error('没有找到独立的 A 目标');
  const targets = [];
  for (const [owner, label] of [[targetA, 'Coverage A'], [targetB, 'Coverage B']]) {
    const headers = ownerHeaders(owner);
    const workspace = await api('/api/v1/workspace', { headers });
    const roots = await api('/api/v1/workspace/files/roots', { headers });
    expect(workspace.status).toBe(200); expect(roots.status).toBe(200);
    expect(workspace.body.data.workspace_id).toBe(owner.workspace_id);
    targets.push({ gatewayId: owner.gateway_id, workspaceId: owner.workspace_id,
      rootUri: roots.body.data.workspace_uri, label });
  }
  const owners = targets.map(wireOwner);
  expect(targets[0].workspaceId).not.toBe(targets[1].workspaceId);
  result.targets = targets;
  await writeUserSettings({ page, command }, { 'files.autoSave': 'off', 'search.maxResults': 2, 'search.useIgnoreFiles': false,
    'search.exclude': { '**/node_modules': false } });
  const resource = owner => page.evaluate(owner => globalThis.workbench.URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
    path: `/${owner.workspaceId}/${encodeURIComponent(owner.rootUri)}/a.coverage.txt` }).toString(), owner);
  result.phase = 'edit-through-real-text-editor';
  await command('_workbench.open', await resource(targets[0]), [undefined, { pinned: true }]);
  const editor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
  await expect(editor.locator('.view-lines')).toContainText('coverageword');
  await editor.locator('.view-lines').click();
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.insertText('only in A draft, with no search match');
  await expect(editor.locator('.view-lines')).toContainText('only in A draft');
  result.phase = 'model-change-cancels-pending-generation';
  const held = Promise.withResolvers(), resume = Promise.withResolvers(), forwarded = Promise.withResolvers();
  let delayEntered = false;
  const pattern = '**/api/gateway/search';
  const delay = async route => {
    if (!route.request().postDataJSON().queries.some(query => query.query === 'generation-cancel')) return route.continue();
    delayEntered = true; held.resolve();
    await resume.promise;
    try { await route.continue(); forwarded.resolve({}); }
    catch (error) { forwarded.resolve({ error: String(error), failure: route.request().failure() }); }
  };
  await page.route(pattern, delay);
  try {
    // 仅暂停真实 HTTP 发出；修改真实模型必须由产品取消请求，不以测试 abort 代替。
    let modelWasEdited = false;
    const failed = page.waitForEvent('requestfailed', { predicate: request => new URL(request.url()).pathname === '/api/gateway/search'
      && request.postDataJSON().queries.some(query => query.query === 'generation-cancel') }).then(request => ({ request, afterEdit: modelWasEdited }));
    const opening = command('search.action.openEditor', { query: 'generation-cancel', location: 'new', triggerSearch: true,
      scope: { version: 1, kind: 'workspace', workspaces: [targets[0]] }, useExcludeSettingsAndIgnoreFiles: false });
    await held.promise;
    await expect(page.locator('.search-editor').filter({ visible: true })).toHaveCount(1);
    await command('_workbench.open', await resource(targets[0]), [1, { pinned: true }]);
    await expect(editor.locator('.view-lines')).toContainText('only in A draft');
    await editor.locator('.view-lines').click();
    await page.keyboard.press('ControlOrMeta+A');
    modelWasEdited = true;
    await page.keyboard.insertText('new generation of A draft without a match');
    resume.resolve();
    const transport = await forwarded.promise;
    const cancelled = await failed;
    expect(cancelled.afterEdit).toBe(true);
    expect(cancelled.request.failure().errorText).toContain('ERR_ABORTED');
    if (transport.error) expect(transport.failure?.errorText).toBe('net::ERR_ABORTED');
    await opening;
    result.modelChangeCancelled = { query: 'generation-cancel', reason: cancelled.request.failure().errorText,
      transport, boundary: 'only HTTP dispatch delayed; product model event aborted the request' };
  } finally { resume.resolve(); if (delayEntered) result.suspendedTransport = await forwarded.promise; await page.unroute(pattern, delay); }
  result.phase = 'original-search-editor-only-a';
  const waitOnlyA = page.waitForRequest(request => new URL(request.url()).pathname === '/api/gateway/search'
    && request.method() === 'POST' && request.postDataJSON().queries.some(query => query.category === 'file' && query.query === 'coverageword'));
  await command('search.action.openEditor', { query: 'coverageword', location: 'new', triggerSearch: true,
    scope: { version: 1, kind: 'workspace', workspaces: [targets[0]] }, onlyOpenEditors: false, contextLines: 0,
    useExcludeSettingsAndIgnoreFiles: false, filesToInclude: '*.coverage.txt' });
  const onlyAReceipt = await searchReceipt(await waitOnlyA);
  expect(onlyAReceipt.status).toBe(200);
  expect(onlyAReceipt.scope.owners).toEqual([owners[0]]);
  expect(onlyAReceipt.pages.flatMap(event => event.page.files.matches.map(hit => hit.uri))).toEqual([targets[0].rootUri + '/b.coverage.txt']);
  expect(result.requests.filter(item => item.query === 'coverageword').every(item => sameOwner(wireOwner(item), owners[0]))).toBe(true);
  result.onlyAUnqueriedB = true;
  result.phase = 'original-search-editor-explicit-a-b';
  const waitA = page.waitForRequest(request => new URL(request.url()).pathname === '/api/gateway/search'
    && request.method() === 'POST' && request.postDataJSON().queries.some(query => query.category === 'file' && query.query === 'coverageword'));
  await command('search.action.openEditor', { query: 'coverageword', location: 'new', triggerSearch: true,
    scope: { version: 1, kind: 'workspace', workspaces: targets }, onlyOpenEditors: false, contextLines: 0,
    useExcludeSettingsAndIgnoreFiles: false, filesToInclude: '*.coverage.txt' });
  const request = await waitA, receipt = await searchReceipt(request);
  expect(receipt.status).toBe(200);
  expect(receipt.scope.owners).toEqual(owners);
  const initialTargets = request.postDataJSON().queries[0].file_targets;
  expect(initialTargets).toHaveLength(2);
  expect(initialTargets.map(item => item.owner)).toEqual(owners);
  const targetAQuery = initialTargets.find(item => sameOwner(item.owner, owners[0])).target;
  const targetBQuery = initialTargets.find(item => sameOwner(item.owner, owners[1])).target;
  expect(targetAQuery.search_options.excluded_resource_uris).toEqual([targets[0].rootUri + '/a.coverage.txt']);
  expect(targetBQuery.search_options.excluded_resource_uris).toEqual([]);
  const pageA = receipt.pages.find(event => sameOwner(event.branch.branch.owner, owners[0])).page.files;
  expect(pageA.matches.map(hit => hit.uri)).toEqual([targets[0].rootUri + '/b.coverage.txt']);
  expect(pageA.next_cursor).toBeNull();
  const pageB = receipt.pages.find(event => sameOwner(event.branch.branch.owner, owners[1])).page.files;
  expect(pageB.matches[0].uri).toBe(targets[1].rootUri + '/a.coverage.txt');
  expect(pageB.next_cursor).toBeTruthy();
  const search = page.locator('.search-editor').filter({ visible: true }).last();
  await expect(search.locator('.view-lines')).toContainText('A remaining coverageword');
  await expect(search.locator('.view-lines')).toContainText('a.coverage.txt');
  await expect(search.locator('.view-lines')).not.toContainText('only in A draft');
  await expect.poll(() => result.requests.some(item => sameOwner(wireOwner(item), owners[1]) && item.query === 'coverageword')).toBe(true);
  const requests = result.requests.filter(item => item.query === 'coverageword');
  expect(requests.filter(item => sameOwner(wireOwner(item), owners[1])).every(item => item.search_options.excluded_resource_uris.length === 0)).toBe(true);
  expect(requests.every(item => targets.some(target => target.workspaceId === item.workspaceId && target.gatewayId === item.gatewayId))).toBe(true);
  expect(receipt.pages.every(event => event.branch.allocated_results === 1)).toBe(true);
  expect(result.requests.every(item => !sameOwner(wireOwner(item), targetC))).toBe(true);
  result.modelCoverage = true; result.samePathDifferentOwner = true; result.stoppedUnqueried = true;
  page.off('request', observe);
  const requestA = { uri: targetAQuery.uri, operation: 'search', query: 'coverageword', search_mode: 'content',
    search_options: targetAQuery.search_options, max_bytes: targetAQuery.max_bytes };
  // 复用真实浏览器请求取得的覆盖集合，验证原文件 owner 的一条配额页，不补造模型 metadata。
  const read = payload => api('/api/v1/resources/navigation', { method: 'POST', headers: ownerHeaders(owners[0]), body: JSON.stringify(payload) });
  const small = await read({ ...requestA, limit: 1 });
  expect(small.status).toBe(200);
  expect(small.body.data.matches.map(hit => hit.uri)).toEqual([targets[0].rootUri + '/b.coverage.txt']);
  expect(small.body.data.next_cursor).toBeNull();
  result.smallPage = true;
  const beforeCoverage = await read({ ...requestA, limit: 1, search_options: { ...requestA.search_options, excluded_resource_uris: [] } });
  expect(beforeCoverage.status).toBe(200);
  expect(beforeCoverage.body.data.next_cursor).toBeTruthy();
  const changed = await read({ ...requestA, limit: 1, cursor: beforeCoverage.body.data.next_cursor });
  expect(changed.status).toBe(400);
  expect(changed.body.detail.reason).toBe('invalid_cursor');
  result.staleCoverageCursor = true;
  expect(result.requests.filter(item => item.query === 'coverageword').every(item => targets.some(target => target.workspaceId === item.workspaceId && target.gatewayId === item.gatewayId))).toBe(true);
  const finalRegistry = await api('/api/gateway/workspaces?check_health=false');
  const stillStopped = finalRegistry.body.data.items.find(target => sameOwner(target, targetC));
  expect(stillStopped.status).toBe('offline');
  expect(stillStopped.runtime_action).toBe('start_managed_backend');
  result.phase = 'preview-crops-without-changing-source-position';
  const extraReads = [];
  const observeReads = request => {
    const url = new URL(request.url());
    if (['/api/v1/workspace/files/raw', '/api/v1/workspace/files/content'].includes(url.pathname)
      && url.searchParams.get('path') === targets[0].rootUri + '/preview.txt') extraReads.push({ path: url.pathname });
    if (url.pathname === '/api/v1/resources/navigation' && request.method() === 'POST') {
      const body = request.postDataJSON();
      if (body.operation === 'read' && body.uri === targets[0].rootUri + '/preview.txt') extraReads.push(body);
    }
  };
  page.on('request', observeReads);
  await command('search.action.openEditor', { query: 'preview-target', location: 'new', triggerSearch: true,
    scope: { version: 1, kind: 'workspace', workspaces: [targets[0]] }, contextLines: 0,
    useExcludeSettingsAndIgnoreFiles: false, filesToInclude: 'preview.txt' });
  const previewEditor = page.locator('.search-editor').filter({ visible: true }).last();
  await expect(previewEditor.locator('.view-lines')).toContainText('preview-target');
  const previewText = await previewEditor.locator('.view-lines').innerText();
  expect(previewText).not.toContain('q'.repeat(1200));
  expect(previewText).not.toContain('preview-tail-sentinel');
  expect(extraReads).toEqual([]);
  page.off('request', observeReads);
  await command('workbench.action.quickOpen', '%preview-target');
  const quick = page.locator('.quick-input-widget');
  await expect(quick).toBeVisible();
  const previewPick = quick.getByRole('option').filter({ hasText: 'preview-target' });
  await expect(previewPick).toContainText('preview-target');
  await expect(previewPick).toHaveAttribute('aria-label', /Match at location 2:1204/);
  expect(await previewPick.innerText()).not.toContain('q'.repeat(1000));
  await previewPick.click();
  await expect(quick).not.toBeVisible();
  const selection = page.locator('[id="status.editor.selection"]');
  await expect(selection).toContainText('Ln 2, Col 1217 (14 selected)');
  await page.keyboard.press('ControlOrMeta+C');
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('preview-target');
  await page.keyboard.press('ArrowLeft');
  // 原版状态栏按码点显示列号；搜索 source range 按 UTF-16，前面的 emoji 占两个码元。
  await expect(selection).toHaveText('Ln 2, Col 1203');
  result.preview = { sourceColumn: 1204, statusbarColumn: 1203, selectedText: 'preview-target',
    extraReads: extraReads.length, searchEditorTextLength: previewText.length,
    boundary: 'real Search Editor and original % picker; no response replacement or per-hit text read' };
  result.phase = 'local-overflow-avoids-remote-search';
  const localQuery = 'local-limit-only', localRequests = [];
  page.on('request', request => localRequests.push(...fileSearchRequests(request).filter(item => item.query === localQuery)));
  const editDraft = async text => {
    await command('_workbench.open', await resource(targets[0]), [undefined, { pinned: true }]);
    const draftEditor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
    await draftEditor.locator('.view-lines').click();
    await page.keyboard.press('ControlOrMeta+A'); await page.keyboard.insertText(text);
    await expect(draftEditor.locator('.view-lines')).toContainText(text.split('\n')[0]);
  };
  const searchLocal = () => command('search.action.openEditor', { query: localQuery, location: 'new', triggerSearch: true,
    scope: { version: 1, kind: 'workspace', workspaces: targets }, contextLines: 0,
    useExcludeSettingsAndIgnoreFiles: false, filesToInclude: '*.coverage.txt' });
  await editDraft(`${localQuery} FIRST\n${localQuery} SECOND\n${localQuery} THIRD`);
  await searchLocal();
  const limited = page.locator('.search-editor').filter({ visible: true }).last().locator('.view-lines');
  await expect(limited).toContainText('SECOND');
  await expect(limited).not.toContainText('THIRD');
  await expect(limited).toContainText('The result set only contains a subset of all matches');
  expect(localRequests).toEqual([]);
  result.localOverflow = { requests: localRequests.length, text: await limited.innerText() };
  // 恰好两条尚不能断言全域完整；真实远端探测必须继续，且不重读草稿文件。
  await editDraft(`${localQuery} FIRST\n${localQuery} SECOND`);
  const probeRequest = page.waitForRequest(request => new URL(request.url()).pathname === '/api/gateway/search'
    && request.method() === 'POST' && request.postDataJSON().queries.some(query => query.query === localQuery));
  await searchLocal();
  const probe = await searchReceipt(await probeRequest);
  expect(probe.status).toBe(200); expect(probe.summary.state).toBe('complete');
  expect(probe.scope.owners).toEqual(owners);
  expect(probe.pages.flatMap(event => event.page.files.matches)).toEqual([]);
  const complete = page.locator('.search-editor').filter({ visible: true }).last().locator('.view-lines');
  await expect(complete).toContainText('SECOND');
  await expect(complete).not.toContainText('The result set only contains a subset of all matches');
  expect(localRequests).toHaveLength(2);
  expect(localRequests.find(item => sameOwner(wireOwner(item), owners[0])).search_options.excluded_resource_uris)
    .toEqual([targets[0].rootUri + '/a.coverage.txt']);
  result.exactLocalLimit = { probe, requests: localRequests, text: await complete.innerText() };
  result.phase = 'opened-model-in-ignored-directory';
  // 单独验证磁盘ignore；原默认search.exclude的显式glob仍应排除打开模型。
  const dependency = await page.evaluate(owner => globalThis.workbench.URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
    path: `/${owner.workspaceId}/${encodeURIComponent(owner.rootUri)}/node_modules/open-dependency.txt` }).toString(), targets[0]);
  await command('_workbench.open', dependency, [undefined, { pinned: true }]);
  const dependencyEditor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
  await expect(dependencyEditor.locator('.view-lines')).toContainText('disk dependency value');
  await dependencyEditor.locator('.view-lines').click();
  await page.keyboard.press('ControlOrMeta+A'); await page.keyboard.insertText('draft-dependency-marker');
  await expect(dependencyEditor.locator('.view-lines')).toContainText('draft-dependency-marker');
  const dependencyQuery = async query => {
    const incoming = page.waitForRequest(request => new URL(request.url()).pathname === '/api/gateway/search'
      && request.method() === 'POST' && request.postDataJSON().queries.some(item => item.query === query));
    await command('search.action.openEditor', { query, location: 'new', triggerSearch: true,
      scope: { version: 1, kind: 'workspace', workspaces: [targets[0]] }, contextLines: 0,
      useExcludeSettingsAndIgnoreFiles: true });
    const request = await incoming, receipt = await searchReceipt(request);
    expect(receipt.status).toBe(200); expect(receipt.scope.owners).toEqual([owners[0]]);
    const payload = request.postDataJSON();
    expect(payload.queries[0].file_targets.every(item => sameOwner(item.owner, owners[0]))).toBe(true);
    expect(payload.queries[0].file_targets.flatMap(item => item.target.search_options.excluded_resource_uris))
      .toContain(targets[0].rootUri + '/node_modules/open-dependency.txt');
    // 查询词正常传到目标；文件参数只传定位和排除身份，不上传打开模型正文。
    expect(JSON.stringify(payload.queries[0].file_targets)).not.toContain('disk dependency value');
    expect(JSON.stringify(payload.queries[0].file_targets)).not.toContain('draft-dependency-marker');
    expect(receipt.pages.flatMap(event => event.page.files.matches)).toEqual([]);
    return { receipt, text: await page.locator('.search-editor').filter({ visible: true }).last().locator('.view-lines').innerText() };
  };
  const dependencyDraft = await dependencyQuery('draft-dependency-marker');
  expect(dependencyDraft.text).toContain('open-dependency.txt'); expect(dependencyDraft.text).toContain('draft-dependency-marker');
  const dependencyDisk = await dependencyQuery('disk dependency value');
  expect(dependencyDisk.text).not.toContain('open-dependency.txt');
  result.ignoredOpenModel = { foundDraft: true, diskOnlyUnmatched: true, draft: dependencyDraft, disk: dependencyDisk,
    boundary: '原文件编辑器修改未保存模型，真实Search Editor开启ignore；磁盘正文未上传或保存' };
  result.responses = { onlyAReceipt, receipt, pageA, pageB, small, beforeCoverage, changed };
  result.phase = 'passed';
} catch (error) {
  failure = error; result.error = String(error?.stack ?? error);
  if (page) await page.screenshot({ path: screenshotPath }).catch(screenshotError => { result.screenshotError = String(screenshotError); });
} finally {
  await writeFile(resultPath, JSON.stringify(result, null, 2) + '\n');
  await run.close();
}
if (failure) throw failure;
